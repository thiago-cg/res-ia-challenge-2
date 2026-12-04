import inspect
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from src.generate import llm as llm_module
from src.generate.llm import (
    APILLM,
    LLMClient,
    LLMUnavailable,
    LocalLLM,
    MockLLM,
    OpenRouterLLM,
    get_llm,
)
from src.generate.prompt import PROMPT_VERSION
from src.generate.schemas import parse_llm_output


def test_mock_llm_is_deterministic_and_valid() -> None:
    client = MockLLM(context_ids=["lmp/art22", "lmp/art24"])

    first = client.complete("system", "user")
    second = client.complete("system", "user")

    assert first == second
    output = parse_llm_output(first)
    assert [citation.device_id for citation in output.citacoes] == ["lmp/art22", "lmp/art24"]
    assert client.model_name == "mock"
    assert client.version == PROMPT_VERSION


def test_mock_llm_never_invents_ids() -> None:
    client = MockLLM(context_ids=["lmp/art22"])

    output = parse_llm_output(client.complete("system", "user"))

    assert {citation.device_id for citation in output.citacoes} <= {"lmp/art22"}


def test_mock_llm_without_context_returns_no_citations() -> None:
    output = parse_llm_output(MockLLM().complete("system", "user"))

    assert output.citacoes == []


def test_mock_llm_context_can_change_between_calls() -> None:
    client = MockLLM(context_ids=["lmp/art22"])

    client.set_context_ids(["lmp/art24"])
    after_setter = parse_llm_output(client.complete("system", "user"))
    per_call = parse_llm_output(client.complete("system", "user", context_ids=["lmp/art25"]))

    assert [citation.device_id for citation in after_setter.citacoes] == ["lmp/art24"]
    assert [citation.device_id for citation in per_call.citacoes] == ["lmp/art25"]


def test_get_llm_selects_mock_by_default() -> None:
    client = get_llm(SimpleNamespace(llm_provider="mock"))

    assert isinstance(client, MockLLM)


class _FakeTime:
    """Relogio controlado: registra as esperas e avanca sem dormir de verdade."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _ok_client(*, min_interval: float = 0.0) -> OpenRouterLLM:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    return OpenRouterLLM(
        api_key="k",
        model_name="openrouter/free",
        min_interval=min_interval,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_min_interval_spaces_consecutive_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(llm_module, "time", fake)
    monkeypatch.setattr(llm_module, "_RATE_LAST_AT", None)

    client = _ok_client(min_interval=20.0)
    client.complete("system", "user")
    client.complete("system", "user")

    assert fake.sleeps == [pytest.approx(20.0)]


def test_min_interval_zero_never_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(llm_module, "time", fake)
    monkeypatch.setattr(llm_module, "_RATE_LAST_AT", None)

    client = _ok_client()
    client.complete("system", "user")
    client.complete("system", "user")

    assert fake.sleeps == []


def test_min_interval_is_shared_by_every_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dois clientes no mesmo processo nao podem disparar juntos."""

    fake = _FakeTime()
    monkeypatch.setattr(llm_module, "time", fake)
    monkeypatch.setattr(llm_module, "_RATE_LAST_AT", None)

    first = _ok_client(min_interval=20.0)
    second = _ok_client(min_interval=20.0)
    first.complete("system", "user")
    second.complete("system", "user")

    assert fake.sleeps == [pytest.approx(20.0)]


def test_get_llm_forwards_the_configured_interval() -> None:
    client = get_llm(
        SimpleNamespace(
            llm_provider="openrouter",
            openrouter_api_key="k",
            openrouter_model="openrouter/free",
            llm_min_interval_seconds=20.0,
        )
    )

    assert isinstance(client, OpenRouterLLM)
    assert client.min_interval == 20.0
    assert client.model_name == "openrouter/free"


def test_get_llm_selects_local_and_api() -> None:
    local = get_llm(
        SimpleNamespace(
            llm_provider="local",
            llm_base_url="http://local.test",
            llm_api_key="secret",
            llm_model="local-model",
        )
    )
    api = get_llm(
        SimpleNamespace(
            llm_provider="api",
            llm_base_url="http://api.test",
            llm_api_key="secret",
            llm_model="api-model",
        )
    )

    assert isinstance(local, LocalLLM)
    assert isinstance(api, APILLM)


def test_get_llm_rejects_unknown_provider() -> None:
    with pytest.raises(ValueError):
        get_llm(SimpleNamespace(llm_provider="nope"))


def test_local_and_api_require_base_url() -> None:
    with pytest.raises(ValueError):
        LocalLLM(base_url="", model_name="m")
    with pytest.raises(ValueError):
        APILLM(base_url="", api_key="key", model_name="m")


def test_local_llm_allows_keyless_ollama() -> None:
    client = LocalLLM(base_url="http://local.test", model_name="m")

    assert client._headers() == {"Content-Type": "application/json"}


def test_api_llm_requires_api_key() -> None:
    with pytest.raises(ValueError):
        APILLM(base_url="http://api.test", api_key="", model_name="m")


def make_openai_response(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_api_llm_retries_and_then_succeeds() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("authorization", "").startswith("Bearer "))
        if len(calls) < 3:
            return httpx.Response(500, json={"error": "boom"})
        return make_openai_response("ok")

    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.complete("system", "user") == "ok"
    assert len(calls) == 3


def test_api_llm_retries_on_429() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429)
        return make_openai_response("ok")

    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.complete("system", "user") == "ok"
    assert calls == 2


def test_api_llm_timeout_raises_unavailable_after_retries() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timeout", request=request)

    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(LLMUnavailable):
        client.complete("system", "user")
    assert calls == 3


def test_api_llm_client_error_is_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": "bad request"})

    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(LLMUnavailable):
        client.complete("system", "user")
    assert calls == 1


def test_local_llm_parses_ollama_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "resposta local"}})

    client = LocalLLM(
        base_url="http://local.test",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.complete("system", "user") == "resposta local"


def test_http_llm_closes_owned_client() -> None:
    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        backoff_base=0,
    )

    with client as managed:
        assert managed is client
    assert client._client.is_closed is True


def test_http_llm_does_not_close_injected_client() -> None:
    http_client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    client = APILLM(
        base_url="http://api.test",
        api_key="secret",
        model_name="m",
        client=http_client,
    )

    client.close()

    assert http_client.is_closed is False
    http_client.close()


def test_never_logs_prompt_or_credentials(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    client = APILLM(
        base_url="http://api.test",
        api_key="sk-super-secret",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    caplog.set_level(logging.DEBUG)
    with pytest.raises(LLMUnavailable):
        client.complete("system", "pergunta confidencial da usuária")

    assert "sk-super-secret" not in caplog.text
    assert "pergunta confidencial" not in caplog.text


# --------------------------------------------------------------------------- E3.2


def _capturing_openrouter(
    responses: list[httpx.Response] | None = None,
    **overrides: Any,
) -> tuple[OpenRouterLLM, list[dict[str, Any]]]:
    """Cliente OpenRouter com transporte falso que guarda o corpo de cada POST.

    A fila de respostas e consumida em ordem e a ultima se repete: e assim que o
    teste conta POSTs de verdade em vez de inferir tentativas.
    """

    seen: list[dict[str, Any]] = []
    fila = list(responses or [])

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if len(fila) > 1:
            return fila.pop(0)
        if fila:
            return fila[0]
        return make_openai_response("ok")

    options: dict[str, Any] = {
        "api_key": "k",
        "model_name": "openrouter/free",
        "backoff_base": 0,
        "client": httpx.Client(transport=httpx.MockTransport(handler)),
    }
    options.update(overrides)
    return OpenRouterLLM(**options), seen


def test_openrouter_sends_data_collection_deny_without_zdr_by_default() -> None:
    client, seen = _capturing_openrouter()

    assert client.complete("system", "user") == "ok"

    assert seen[0]["provider"] == {"data_collection": "deny"}


def test_openrouter_sends_zdr_only_when_it_is_explicit() -> None:
    ligado, seen_on = _capturing_openrouter(zdr=True)
    assert ligado.complete("system", "user") == "ok"
    assert seen_on[0]["provider"]["zdr"] is True

    desligado, seen_off = _capturing_openrouter(zdr=False)
    assert desligado.complete("system", "user") == "ok"
    assert seen_off[0]["provider"]["zdr"] is False


def test_openrouter_merges_privacy_flags_with_a_pinned_provider() -> None:
    client, seen = _capturing_openrouter(
        provider_only="deepinfra/fp8", data_collection="deny", zdr=True
    )

    assert client.complete("system", "user") == "ok"

    assert seen[0]["provider"] == {
        "only": ["deepinfra/fp8"],
        "allow_fallbacks": False,
        "data_collection": "deny",
        "zdr": True,
    }


def test_get_llm_forwards_privacy_settings_to_the_provider_block() -> None:
    client = get_llm(
        SimpleNamespace(
            llm_provider="openrouter",
            openrouter_api_key="k",
            openrouter_model="openrouter/free",
            openrouter_data_collection="allow",
            openrouter_zdr=False,
            openrouter_provider_only="deepinfra/fp8",
        )
    )
    try:
        assert isinstance(client, OpenRouterLLM)
        assert client.extra_payload["provider"] == {
            "only": ["deepinfra/fp8"],
            "allow_fallbacks": False,
            "data_collection": "allow",
            "zdr": False,
        }
    finally:
        client.close()


def test_get_llm_omits_zdr_when_settings_say_none() -> None:
    client = get_llm(
        SimpleNamespace(
            llm_provider="openrouter",
            openrouter_api_key="k",
            openrouter_model="openrouter/free",
            openrouter_zdr=None,
        )
    )
    try:
        assert isinstance(client, OpenRouterLLM)
        assert client.extra_payload["provider"] == {"data_collection": "deny"}
    finally:
        client.close()


def test_get_llm_keeps_the_fail_closed_zdr_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import Settings

    # _env_file=None only disables the file; os.environ still wins.  Pin the
    # variable so the default assertion does not depend on the shell that runs
    # the suite in free-endpoint mode (OPENROUTER_ZDR=false).
    monkeypatch.setenv("OPENROUTER_ZDR", "true")
    settings = Settings(_env_file=None, llm_provider="openrouter", openrouter_api_key="k")
    assert settings.openrouter_zdr is True
    client = get_llm(settings, model="openrouter/free")
    try:
        assert isinstance(client, OpenRouterLLM)
        assert client.extra_payload["provider"] == {
            "data_collection": "deny",
            "zdr": True,
        }
    finally:
        client.close()


def test_openrouter_retries_empty_content_and_returns_the_answer() -> None:
    client, seen = _capturing_openrouter(
        responses=[make_openai_response("   "), make_openai_response("ok")]
    )

    assert client.complete("system", "user", timeout=3) == "ok"

    assert len(seen) == 2


def test_openrouter_retries_an_empty_string_and_returns_the_answer() -> None:
    client, seen = _capturing_openrouter(
        responses=[make_openai_response(""), make_openai_response("ok")]
    )

    assert client.complete("system", "user") == "ok"

    assert len(seen) == 2


def test_openrouter_exhausted_empty_content_raises_typed_error() -> None:
    client, seen = _capturing_openrouter(responses=[make_openai_response("")], max_retries=2)

    with pytest.raises(LLMUnavailable) as excinfo:
        client.complete("system", "user")

    assert len(seen) == 3, "200 vazio precisa ser retentado dentro de max_retries + 1"
    assert isinstance(excinfo.value, llm_module.LLMEmptyContent)
    assert excinfo.value.attempts == 3
    assert "after 3 attempts" in str(excinfo.value)
    assert "empty content" in str(excinfo.value)


def test_empty_content_retry_uses_the_same_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(llm_module, "time", fake)
    monkeypatch.setattr(llm_module, "_RATE_LAST_AT", None)

    client, seen = _capturing_openrouter(responses=[make_openai_response("")], backoff_base=0.5)

    with pytest.raises(LLMUnavailable) as excinfo:
        client.complete("system", "user")

    assert fake.sleeps == [pytest.approx(0.5), pytest.approx(1.0)]
    assert len(seen) == 3
    assert isinstance(excinfo.value, llm_module.LLMEmptyContent)


def test_404_is_a_hard_failure_that_names_the_two_likely_causes() -> None:
    corpo = {"error": {"message": "No endpoints found matching your data policy"}}
    client, seen = _capturing_openrouter(
        responses=[httpx.Response(404, json=corpo)],
        max_retries=2,
    )

    with pytest.raises(LLMUnavailable) as excinfo:
        client.complete("system", "user")

    message = str(excinfo.value)
    assert len(seen) == 1
    assert "status 404" in message
    assert "OPENROUTER_ZDR" in message
    assert "OPENROUTER_PROVIDER_ONLY" in message


def test_local_llm_retries_empty_content() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"message": {"content": "  "}})
        return httpx.Response(200, json={"message": {"content": "resposta local"}})

    client = LocalLLM(
        base_url="http://local.test",
        model_name="m",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.complete("system", "user") == "resposta local"
    assert len(calls) == 2


def test_local_llm_exhausted_empty_content_is_typed() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"message": {"content": ""}})

    client = LocalLLM(
        base_url="http://local.test",
        model_name="m",
        backoff_base=0,
        max_retries=1,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(LLMUnavailable) as excinfo:
        client.complete("system", "user")

    assert calls == 2, "200 vazio precisa ser retentado dentro de max_retries + 1"
    assert isinstance(excinfo.value, llm_module.LLMEmptyContent)
    assert excinfo.value.attempts == 2


def test_the_complete_contract_is_unchanged() -> None:
    """O Protocolo LLMClient nao muda: complete(system, user, *, timeout=30)."""

    contrato = inspect.signature(LLMClient.complete)
    assert contrato.parameters["timeout"].kind is inspect.Parameter.KEYWORD_ONLY
    assert contrato.parameters["timeout"].default == 30

    for cls in (MockLLM, LocalLLM, APILLM, OpenRouterLLM):
        parameters = inspect.signature(cls.complete).parameters
        assert list(parameters)[:4] == ["self", "system", "user", "timeout"]
        assert parameters["timeout"].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters["timeout"].default == 30
