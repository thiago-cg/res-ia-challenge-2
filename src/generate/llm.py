import logging
import threading
import time
from collections.abc import Sequence
from typing import Any, Protocol

import httpx

from src.generate.prompt import PROMPT_VERSION
from src.generate.schemas import LLMCitation, LLMOutput

logger = logging.getLogger(__name__)


class LLMUnavailable(Exception):
    """Raised when the LLM cannot produce a response after retries."""


class LLMEmptyContent(LLMUnavailable):
    """Every attempt answered HTTP 200 with no usable text.

    The gateway does this under load without failing the request, so it has to
    be retried like a 429 and not like a bad prompt.  It stays a distinct type
    because the attempt count and the last reason are what tell an operator
    whether the run hit a flaky free endpoint or a model that answers nothing.
    """

    def __init__(self, attempts: int, last_reason: str) -> None:
        self.attempts = attempts
        self.last_reason = last_reason
        super().__init__(
            f"LLM returned empty content after {attempts} attempts (last reason: {last_reason})"
        )


class _EmptyContent(ValueError):
    """Internal: a 200 whose payload carries no usable content string."""


_RATE_LOCK = threading.Lock()
_RATE_LAST_AT: float | None = None


def _wait_for_slot(min_interval: float) -> None:
    """Espaca as chamadas de chat do processo inteiro.

    A cota do provedor e global, nao por cliente: o benchmark monta um cliente para o
    preflight e outro dentro do pipeline, e um limite por instancia deixaria os dois
    dispararem juntos. O relogio e compartilhado para que "3 RPM" signifique 3 por
    minuto no processo, que e o que o provedor conta.
    """

    global _RATE_LAST_AT

    if min_interval <= 0:
        return
    with _RATE_LOCK:
        if _RATE_LAST_AT is not None:
            remaining = min_interval - (time.monotonic() - _RATE_LAST_AT)
            if remaining > 0:
                time.sleep(remaining)
        _RATE_LAST_AT = time.monotonic()


class LLMClient(Protocol):
    model_name: str
    version: str

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str: ...


class MockLLM:
    """Deterministic client used by tests and demos.

    It only echoes device IDs explicitly supplied via ``context_ids`` so it can
    never invent a citation.
    """

    def __init__(
        self,
        context_ids: Sequence[str] | None = None,
        *,
        model_name: str = "mock",
        version: str = PROMPT_VERSION,
    ) -> None:
        self.context_ids = list(context_ids or [])
        self.model_name = model_name
        self.version = version

    def set_context_ids(self, context_ids: Sequence[str]) -> None:
        self.context_ids = list(context_ids)

    def complete(
        self,
        system: str,
        user: str,
        *,
        timeout: float = 30,
        context_ids: Sequence[str] | None = None,
    ) -> str:
        active_ids = list(context_ids) if context_ids is not None else self.context_ids

        if not active_ids:
            output = LLMOutput(
                resposta=(
                    "Não encontrei base suficiente na minha base para responder com segurança."
                ),
                abstencao=True,
                motivo_abstencao="nenhum dispositivo recuperado",
                nivel_confianca="baixo",
            )
            return output.model_dump_json()

        output = LLMOutput(
            resposta="Resposta simulada com base apenas nos dispositivos recuperados.",
            citacoes=[
                LLMCitation(
                    device_id=device_id,
                    afirmacao="O dispositivo foi recuperado do contexto fornecido.",
                )
                for device_id in active_ids
            ],
            proximos_passos=["Procurar a Defensoria Pública."],
            encaminhamentos=[
                {
                    "tipo": "defensoria",
                    "descricao": "A Defensoria Pública pode orientar o caso.",
                }
            ],
            nivel_confianca="medio",
        )
        return output.model_dump_json()


class _HTTPLLM:
    requires_api_key = True

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        model_name: str,
        version: str = PROMPT_VERSION,
        max_retries: int = 2,
        backoff_base: float = 0.5,
        max_tokens: int = 1024,
        client: httpx.Client | None = None,
        extra_payload: dict[str, Any] | None = None,
        min_interval: float = 0.0,
    ) -> None:
        if not base_url:
            raise ValueError("LLM base_url is required")
        if self.requires_api_key and not api_key:
            raise ValueError("LLM api_key is required")
        if not model_name:
            raise ValueError("LLM model_name is required")

        self.base_url = base_url.rstrip("/")
        self._api_key = api_key or ""
        self.model_name = model_name
        self.version = version
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.max_tokens = max_tokens
        self.extra_payload: dict[str, Any] = dict(extra_payload or {})
        self.min_interval = max(0.0, float(min_interval))
        self._owns_client = client is None
        self._client = client or httpx.Client()

    @property
    def endpoint(self) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "_HTTPLLM":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _payload(self, system: str, user: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
        }
        # Without a bound the provider can generate an unbounded answer, and a
        # long generation is what turns a 2 s call into a timeout.
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        for key, value in self.extra_payload.items():
            payload.setdefault(key, value)
        return payload

    def _extract(self, response: httpx.Response) -> str:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise _EmptyContent("empty LLM content")
        return content

    def _client_error_message(self, status_code: int) -> str:
        return f"LLM request failed with status {status_code}"

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        attempts = self.max_retries + 1
        last_error = "unknown"

        for attempt in range(attempts):
            _wait_for_slot(self.min_interval)
            try:
                response = self._client.post(
                    self.endpoint,
                    json=self._payload(system, user),
                    headers=self._headers(),
                    timeout=timeout,
                )
            except httpx.TimeoutException:
                last_error = "timeout"
                logger.warning("LLM request timed out attempt=%s", attempt + 1)
            except httpx.HTTPError:
                last_error = "network error"
                logger.warning("LLM request failed attempt=%s", attempt + 1)
            else:
                if response.status_code == 429 or 500 <= response.status_code < 600:
                    last_error = f"status {response.status_code}"
                    logger.warning(
                        "LLM request failed with status=%s attempt=%s",
                        response.status_code,
                        attempt + 1,
                    )
                elif response.status_code >= 400:
                    # 4xx is a client/policy problem, not a transient one: retrying
                    # only spends quota, so fail now with the actionable message.
                    raise LLMUnavailable(self._client_error_message(response.status_code))
                else:
                    try:
                        return self._extract(response)
                    except _EmptyContent:
                        # A 200 without text is transient (free models do it under
                        # load) and must use the same budget/backoff as a 429.
                        last_error = "empty content"
                        logger.warning(
                            "LLM returned empty content attempt=%s",
                            attempt + 1,
                        )
                    except (KeyError, IndexError, TypeError, ValueError) as exc:
                        raise LLMUnavailable("LLM returned an unexpected response") from exc

            if attempt < attempts - 1 and self.backoff_base > 0:
                time.sleep(self.backoff_base * (2**attempt))

        if last_error == "empty content":
            raise LLMEmptyContent(attempts, last_error)
        raise LLMUnavailable(f"LLM unavailable after {attempts} attempts: {last_error}")


class LocalLLM(_HTTPLLM):
    """Client for local OpenAI-compatible or Ollama servers."""

    requires_api_key = False

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/api/chat"

    def _extract(self, response: httpx.Response) -> str:
        data = response.json()
        if "choices" in data:
            return super()._extract(response)

        content = data["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise _EmptyContent("empty LLM content")
        return content


class APILLM(_HTTPLLM):
    """Client for OpenAI-compatible APIs."""

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/v1/chat/completions"


class OpenRouterLLM(_HTTPLLM):
    """OpenRouter chat client (OpenAI-compatible endpoint)."""

    def __init__(
        self,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        api_key: str | None = None,
        model_name: str = "openai/gpt-4o-mini",
        version: str = PROMPT_VERSION,
        max_retries: int = 2,
        backoff_base: float = 0.5,
        max_tokens: int = 1024,
        min_interval: float = 0.0,
        site_url: str = "",
        app_name: str = "",
        provider_only: str = "",
        data_collection: str = "deny",
        zdr: bool | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError(
                "OPENROUTER_API_KEY is required for LLM_PROVIDER=openrouter; "
                "set it in the environment or in .env."
            )
        self.site_url = site_url
        self.app_name = app_name
        self.data_collection = data_collection
        self.zdr = zdr
        self.provider_only = [item.strip() for item in provider_only.split(",") if item.strip()]
        # D6: the question text has to leave with the privacy preference attached,
        # and the preference has to coexist with the pin instead of replacing it.
        # One "provider" key, filled in parts: only/allow_fallbacks when pinned,
        # data_collection always configured (default deny), zdr only when explicit.
        provider: dict[str, Any] = {}
        if self.provider_only:
            provider["only"] = self.provider_only
            provider["allow_fallbacks"] = False
        if data_collection:
            provider["data_collection"] = data_collection
        if zdr is not None:
            provider["zdr"] = bool(zdr)
        extra: dict[str, Any] = {"provider": provider} if provider else {}
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            version=version,
            max_retries=max_retries,
            backoff_base=backoff_base,
            max_tokens=max_tokens,
            client=client,
            extra_payload=extra,
            min_interval=min_interval,
        )

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        if self.site_url:
            headers["HTTP-Referer"] = self.site_url
        if self.app_name:
            headers["X-Title"] = self.app_name
        return headers

    def _client_error_message(self, status_code: int) -> str:
        if status_code == 404:
            # The measured 404 is "No endpoints found matching your data policy":
            # either the ZDR flag has no provider behind it or the pin names one
            # that does not serve this model.  Name both so the operator does not
            # debug the prompt instead of the policy.
            return (
                "LLM request failed with status 404: no endpoint matched the request. "
                "The two probable causes are OPENROUTER_ZDR (the free endpoint has no "
                "zero-data-retention provider, so zdr=true answers 404) and "
                "OPENROUTER_PROVIDER_ONLY (the pinned provider does not serve this "
                "model). Remove the one you do not need from .env and retry."
            )
        return super()._client_error_message(status_code)


def _min_interval(settings: object) -> float:
    return float(getattr(settings, "llm_min_interval_seconds", 0.0) or 0.0)


def get_llm(settings: object, *, model: str | None = None) -> LLMClient:
    provider = str(getattr(settings, "llm_provider", "mock"))

    if provider == "mock":
        context_ids = getattr(settings, "mock_context_ids", None) or []
        return MockLLM(context_ids=context_ids, model_name="mock")

    if provider == "openrouter":
        api_key = str(getattr(settings, "openrouter_api_key", "") or "")
        if not api_key:
            raise ValueError(
                "OPENROUTER_API_KEY is required for LLM_PROVIDER=openrouter; "
                "set it in the environment or in .env."
            )
        model_name = model or str(
            getattr(settings, "openrouter_model", "")
            or getattr(settings, "llm_model", "")
            or "openai/gpt-4o-mini"
        )
        zdr = getattr(settings, "openrouter_zdr", None)
        return OpenRouterLLM(
            base_url=str(
                getattr(settings, "openrouter_base_url", "") or "https://openrouter.ai/api/v1"
            ),
            api_key=api_key,
            model_name=model_name,
            max_retries=int(getattr(settings, "openrouter_max_retries", 2)),
            max_tokens=int(getattr(settings, "llm_max_tokens", 0)),
            site_url=str(getattr(settings, "openrouter_site_url", "") or ""),
            app_name=str(getattr(settings, "openrouter_app_name", "") or ""),
            provider_only=str(getattr(settings, "openrouter_provider_only", "") or ""),
            data_collection=str(
                getattr(settings, "openrouter_data_collection", "deny") or "deny"
            ),
            zdr=None if zdr is None else bool(zdr),
            min_interval=_min_interval(settings),
        )

    model_name = str(getattr(settings, "llm_model", "") or "default")
    base_url = str(getattr(settings, "llm_base_url", "") or "")
    api_key = str(getattr(settings, "llm_api_key", "") or "")

    if provider == "local":
        return LocalLLM(
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            min_interval=_min_interval(settings),
        )
    if provider == "api":
        return APILLM(
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            min_interval=_min_interval(settings),
        )

    raise ValueError(f"unknown LLM provider: {provider}")
