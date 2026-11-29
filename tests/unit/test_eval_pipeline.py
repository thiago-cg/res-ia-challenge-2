from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from scripts.diagnose import main as diagnose_main
from src.agents import MultiAgentPipeline, TracedResult, TraceStep
from src.agents import Trace as AgentTrace
from src.api.main import (
    Evidence,
    LegalRAGPipeline,
    build_default_pipeline,
    build_eval_pipeline,
)
from src.api.main import PipelineResult as ApiPipelineResult
from src.config import Settings
from src.contracts import Answer, Citation, QueryFacts, RetrievedDevice
from src.eval.pipeline import facts_from_question, make_eval_pipeline
from src.eval.records import SCHEMA_VERSION, parse_record, read_records, to_json_line
from src.eval.records import Trace as RecordTrace
from src.eval.run import PipelineResult as EvalPipelineResult
from src.eval.run import load_questions, run_eval
from src.generate.prompt import PROMPT_VERSION
from tests.unit.test_api import FakeRepo as ApiFakeRepo
from tests.unit.test_api import llm_json, make_row


def _citation(device_id: str = "lmp/art1") -> Citation:
    return Citation(
        device_id=device_id,
        norm_version_id=1,
        citacao="Lei nº 11.340/2006, art. 1º",
        texto="Texto literal.",
        contexto="Contexto.",
        vigencia="vigente",
        fonte_url="https://example.test/lmp.htm",
        afirmacao="O dispositivo sustenta a afirmação.",
    )


def _answer(citations: Sequence[Citation] = (), *, abstencao: bool = False) -> Answer:
    return Answer(
        resposta="Resposta de teste." if not abstencao else "Não encontrei base suficiente.",
        citacoes=list(citations),
        proximos_passos=[],
        encaminhamentos=[],
        premissas=[],
        nivel_confianca="medio" if not abstencao else "baixo",
        abstencao=abstencao,
        motivo_abstencao=None if not abstencao else "verificacao_falhou",
    )


class FakeChatPipeline:
    def __init__(self, result: ApiPipelineResult) -> None:
        self.result = result
        self.calls: list[tuple[str, QueryFacts | None]] = []

    def answer(self, message: str, facts: QueryFacts | None = None) -> ApiPipelineResult:
        self.calls.append((message, facts))
        return self.result


class FakeRepo:
    def health_snapshot(self) -> tuple[str, str | None, str | None]:
        return "ok", None, None


class FakeEncoder:
    model_name = "fake"
    dimension = 3

    def __init__(self, *, revision: str = "abc123", fail: bool = False) -> None:
        self.revision = revision
        self.fail = fail
        self.probes: list[str] = []

    def encode_query(self, text: str) -> list[float]:
        self.probes.append(text)
        if self.fail:
            raise RuntimeError("model files missing")
        return [0.1, 0.2, 0.3]


class FakeDefaultPipeline:
    def __init__(self, encoder: FakeEncoder | None = None) -> None:
        self.repo = FakeRepo()
        self.encoder = encoder or FakeEncoder()

    def answer(self, message: str, facts: QueryFacts | None = None) -> ApiPipelineResult:
        return ApiPipelineResult(
            answer=_answer([_citation()]),
            emergencia=False,
            data_atualizacao_base=None,
            retrieved_ids=("lmp/art1",),
            claims_supported=(True,),
        )


# ---------------------------------------------------------------------------
# E2.2 (DEP-2): o adaptador de avaliacao transporta o trace de execucao.
#
# Bloco acrescentado ao arquivo existente; nenhum teste anterior foi alterado.
# Protocolo do host: nada de tmp_path (a ACL do diretorio temporario nega
# listdir nesta maquina), tudo em .agwork/2.2, encoding UTF-8 explicito e
# nenhuma chamada de rede (fixture autouse _sem_rede).
# ---------------------------------------------------------------------------

WORK = Path(__file__).resolve().parents[2] / ".agwork" / "2.2"
MODEL_NAME = "openrouter/free"
GOLD_START = 100
POOL_DISTRACTORS = 10


def workdir(case: str) -> Path:
    path = WORK / case
    path.mkdir(parents=True, exist_ok=True)
    return path


def case_file(name: str) -> Path:
    """Caminho por caso em .agwork/2.2/pipeline, apagando copias velhas."""

    path = workdir("pipeline") / name
    for stale in (path, path.with_suffix(".json"), path.with_suffix(".md")):
        stale.unlink(missing_ok=True)
    return path


@pytest.fixture(autouse=True)
def _sem_rede(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nenhum teste deste modulo pode falar com a rede (A8)."""

    def raiser(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rede proibida: httpx.Client.post foi chamado")

    monkeypatch.setattr(httpx.Client, "post", raiser)


@dataclass(frozen=True)
class ResultWithTrace:
    """Resultado de pipeline que ja expoe o proprio trace (caminho do produtor)."""

    answer: Answer
    emergencia: bool = False
    data_atualizacao_base: str | None = None
    retrieved_ids: tuple[str, ...] = ()
    claims_supported: tuple[bool, ...] = ()
    trace: Mapping[str, Any] | None = None


def _step(agent: str, to: str, kind: str, decision: str, elapsed_ms: float) -> TraceStep:
    return TraceStep(agent=agent, to=to, kind=kind, decision=decision, elapsed_ms=elapsed_ms)


def _trail(steps: Sequence[TraceStep], *, trace_id: str = "t1") -> AgentTrace:
    trace = AgentTrace(trace_id=trace_id)
    trace.steps = list(steps)
    return trace


def _fixed_answer(result: Any) -> Callable[..., Any]:
    def answer(message: str, facts: QueryFacts | None = None) -> Any:
        return result

    return answer


def _production_like(result: Any) -> Any:
    """Instancia real de LegalRAGPipeline, sem banco, encoder nem rede.

    repo=object() faz _catalog_from devolver None; answer e sombreado no instance
    dict e _llm e um cliente ja existente (a property llm nunca e tocada).
    """

    pipeline = LegalRAGPipeline(repo=object(), settings=Settings(_env_file=None))
    pipeline._llm = SimpleNamespace(model_name=MODEL_NAME)
    pipeline.answer = _fixed_answer(result)  # type: ignore[method-assign]
    # E3.3: desde o DEP-2b o pipeline single-agent real expoe answer_traced, e o
    # adaptador o prefere.  Este fixture cobre o contrato LEGADO (so answer());
    # desligar answer_traced aqui evita o I/O real e mantem o teste provando o
    # mesmo: um pipeline sem pool no trace chega ao adaptador com origem
    # "adaptador" e o motivo nomeado.
    pipeline.answer_traced = None  # type: ignore[method-assign]
    return pipeline


class FakeTracedPipeline:
    """Pipeline com os dois contratos: o adaptador so pode chamar answer_traced."""

    def __init__(self, result: Any, trace: Any) -> None:
        self.result = result
        self.trace = trace
        self.answer_calls = 0
        self.traced_calls = 0
        self.answer_args: list[tuple[str, QueryFacts | None]] = []
        self.traced_args: list[tuple[str, QueryFacts | None]] = []

    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        self.answer_calls += 1
        self.answer_args.append((message, facts))
        return self.result

    def answer_traced(self, message: str, facts: QueryFacts | None = None) -> TracedResult:
        self.traced_calls += 1
        self.traced_args.append((message, facts))
        return TracedResult(result=self.result, trace=self.trace)


class FakeTracefulChatPipeline:
    """Pipeline legado cujo resultado carrega o trace (produtor/replay)."""

    def __init__(self, result: Any) -> None:
        self.result = result

    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        return self.result


class FakePropertyLlmPipeline:
    """Pipeline cuja property llm constroi cliente; o adaptador nao pode toca-la."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.settings = Settings(_env_file=None)
        self._llm: Any = SimpleNamespace(model_name=MODEL_NAME)

    @property
    def llm(self) -> Any:
        raise AssertionError("construiu cliente")

    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        return self.result


def _gold(index: int) -> str:
    return f"lmp/art{GOLD_START + index}"


def _distractors(index: int) -> list[str]:
    return [f"lmp/art{900 + 10 * index + offset}" for offset in range(POOL_DISTRACTORS)]


def _one_question(qid: str = "q007") -> dict[str, Any]:
    return {
        "id": qid,
        "pergunta": f"Pergunta {qid}: qual o prazo da medida protetiva?",
        "device_ids": ["lmp/art100"],
        "categoria": "prazo",
        "resposta_esperada": "prazo da medida protetiva",
        "fonte": "lmp/art22",
        "dificuldade": "alta",
        "split": "test",
    }


def _pool_questions(count: int = 12) -> list[dict[str, Any]]:
    return [
        {
            "id": f"q{index:03d}",
            "pergunta": f"Pergunta q{index:03d}: qual o prazo da medida protetiva?",
            "device_ids": [_gold(index)],
            "categoria": "prazo",
            "resposta_esperada": "prazo da medida protetiva",
            "fonte": "lmp/art22",
            "dificuldade": "alta",
            "split": "test",
        }
        for index in range(count)
    ]


def _question_file(name: str, questions: Sequence[Mapping[str, Any]]) -> Path:
    path = case_file(name)
    lines = [
        json.dumps(dict(question), ensure_ascii=False, allow_nan=False) for question in questions
    ]
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _index_of(message: str) -> int:
    match = re.search(r"q(\d{3})", message)
    assert match is not None, f"pergunta sem qid: {message!r}"
    return int(match.group(1))


class FakePoolTracedPipeline:
    """answer_traced que devolve o pool da pergunta com o gold dentro (A2)."""

    def __init__(self) -> None:
        self.calls = 0
        self.pools: list[list[str]] = []

    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        return self._result(_index_of(message))

    def answer_traced(self, message: str, facts: QueryFacts | None = None) -> TracedResult:
        index = _index_of(message)
        pool = [*_distractors(index), _gold(index)]
        self.calls += 1
        self.pools.append(pool)
        trace: dict[str, Any] = {
            "retrieval": {"pool": {"dense": pool}},
            "prompt_version": PROMPT_VERSION,
            "model": "fake",
        }
        return TracedResult(result=self._result(index), trace=trace)

    def _result(self, index: int) -> ApiPipelineResult:
        return ApiPipelineResult(
            answer=_answer([_citation(_distractors(index)[0])]),
            retrieved_ids=tuple(_distractors(index)),
            claims_supported=(True,),
        )


def _diagnose(jsonl: Path) -> dict[str, Any]:
    json_out = jsonl.with_suffix(".json")
    code = diagnose_main([str(jsonl), "--json", str(json_out)])
    assert code == 0, f"diagnose saiu com codigo {code}"
    return json.loads(json_out.read_text(encoding="utf-8"))


def _conclusion(payload: Mapping[str, Any], padrao: str) -> dict[str, Any]:
    for item in payload["conclusoes"]:
        if item["padrao"] == padrao:
            return dict(item)
    raise AssertionError(f"padrao {padrao} nao concluiu: {payload['conclusoes']}")


def _nao_medido_fields(payload: Mapping[str, Any]) -> set[str]:
    return {str(item["campo"]) for item in payload["nao_medido"]}


def _run_one(jsonl: Path, *, trace: Mapping[str, Any] | None) -> None:
    def pipeline(question: Mapping[str, Any]) -> EvalPipelineResult:
        return EvalPipelineResult(
            retrieved_ids=("lmp/art1",),
            answer="Resposta de teste.",
            latency_ms=1.0,
            citations=("lmp/art1",),
            claims_supported=(True,),
            trace=trace,
        )

    run_eval(
        [_one_question("q017")],
        pipeline=pipeline,
        out_path=None,
        jsonl_path=jsonl,
        run_id="e22",
    )


class _MultiAgentInner:
    """Contrato minimo que MultiAgentPipeline consome, sem banco nem LLM."""

    def __init__(self) -> None:
        self.settings = Settings(_env_file=None)
        self.repo = None
        self.judge = None
        self.data_atualizacao_base = None
        self._devices = (
            RetrievedDevice(
                device_id="lmp/art1",
                norm_version_id=1,
                score=1.0,
                source="dense",
                texto_literal="Texto literal.",
                citacao="Lei n 11.340/2006, art. 1o",
            ),
        )

    def retrieve(self, message: str, facts: QueryFacts | None = None) -> Evidence:
        return Evidence(devices=self._devices, retrieved_ids=("lmp/art1",))

    def _complete(self, prompt: str, devices: Sequence[Any]) -> str:
        return json.dumps(
            {
                "resposta": "Resposta de teste.",
                "citacoes": [{"device_id": "lmp/art1", "afirmacao": "Sustenta."}],
            },
            ensure_ascii=False,
        )

    def _render_answer(self, output: Any, devices: Sequence[Any]) -> Answer:
        return _answer([_multi_citation()])

    def _result(
        self,
        answer: Answer,
        emergencia: bool = False,
        retrieved_ids: Sequence[str] = (),
        claims_supported: Sequence[bool] = (),
    ) -> ApiPipelineResult:
        return ApiPipelineResult(
            answer, emergencia, None, tuple(retrieved_ids), tuple(claims_supported)
        )

    def _abstain(self, reason: str, retrieved_ids: Sequence[str] = ()) -> ApiPipelineResult:
        return ApiPipelineResult(_answer(abstencao=True), False, None, tuple(retrieved_ids), ())

    def _safe_answer(self, devices: Sequence[Any], status: str) -> ApiPipelineResult:
        return ApiPipelineResult(_answer(abstencao=True), False, None, (), ())

    def _feedback_prompt(self, prompt: str, feedback: str) -> str:
        return prompt


def _multi_citation() -> Citation:
    """Citacao com a mesma string do RetrievedDevice acima (o verificador compara)."""

    return Citation(
        device_id="lmp/art1",
        norm_version_id=1,
        citacao="Lei n 11.340/2006, art. 1o",
        texto="Texto literal.",
        contexto="Contexto.",
        vigencia="vigente",
        fonte_url="https://example.test/lmp.htm",
        afirmacao="O dispositivo sustenta a afirmação.",
    )


class _AnswerOnly:
    """O mesmo pipeline exposto apenas pelo contrato legado answer()."""

    def __init__(self, pipeline: Any) -> None:
        self._pipeline = pipeline

    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        return self._pipeline.answer(message, facts)


def test_adapter_maps_question_answer_and_retrieved_ids() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation()]),
            emergencia=False,
            data_atualizacao_base=None,
            retrieved_ids=("lmp/art1",),
            claims_supported=(True,),
        )
    )
    adapter = make_eval_pipeline(chat)

    result = adapter({"pergunta": "Qual o prazo?", "data_fato": "2024-01-02"})

    assert chat.calls[0][0] == "Qual o prazo?"
    facts = chat.calls[0][1]
    assert facts is not None
    assert facts.data_fato == date(2024, 1, 2)
    assert result.retrieved_ids == ("lmp/art1",)
    assert result.citations == ["lmp/art1"]
    assert result.answer == "Resposta de teste."
    assert result.emergency is False
    assert result.abstained is False
    assert result.claims_supported == [True]
    assert result.latency_ms >= 0.0


def test_adapter_accepts_missing_data_fato() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",))
    )
    adapter = make_eval_pipeline(chat)

    adapter({"pergunta": "Qual o prazo?"})

    facts = chat.calls[0][1]
    assert facts is not None
    assert facts.data_fato is None


def test_adapter_maps_per_citation_claim_support() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation(), _citation("lmp/art2")]),
            retrieved_ids=("lmp/art1", "lmp/art2"),
            claims_supported=(True, False),
        )
    )

    result = make_eval_pipeline(chat)({"pergunta": "Pergunta"})

    assert result.claims_supported == [True, False]


def test_adapter_keeps_unknown_claims_empty_instead_of_asserting_support() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation()]),
            retrieved_ids=("lmp/art1",),
            claims_supported=(),
        )
    )

    result = make_eval_pipeline(chat)({"pergunta": "Pergunta"})

    assert result.claims_supported == []


def test_adapter_clears_claims_when_pipeline_abstains() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation()], abstencao=True),
            retrieved_ids=("lmp/art1",),
        )
    )

    result = make_eval_pipeline(chat)({"pergunta": "Pergunta"})

    assert result.abstained is True
    assert result.citations == ["lmp/art1"]
    assert result.claims_supported == []


def test_adapter_clears_claims_for_emergency() -> None:
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation()]),
            emergencia=True,
            retrieved_ids=(),
        )
    )

    result = make_eval_pipeline(chat)({"pergunta": "Ele está me batendo agora."})

    assert result.emergency is True
    assert result.retrieved_ids == ()
    assert result.claims_supported == []


def test_build_eval_pipeline_wraps_the_default_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoder = FakeEncoder()
    monkeypatch.setattr(
        "src.api.main.get_settings",
        lambda: Settings(embedding_model_revision="abc123"),
    )
    monkeypatch.setattr(
        "src.api.main.build_default_pipeline",
        lambda settings, data_atualizacao_base: FakeDefaultPipeline(encoder),
    )

    adapter = build_eval_pipeline()
    result = adapter({"pergunta": "Qual o prazo?", "data_fato": None})

    assert encoder.probes == ["probe"]
    assert result.retrieved_ids == ("lmp/art1",)
    assert result.claims_supported == [True]


def test_build_default_pipeline_wires_encoder_into_eval_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoder = FakeEncoder()
    dense_calls: list[tuple[str, Any]] = []

    class FakeDenseSearcher:
        def __init__(self, url: str, configured: Any) -> None:
            dense_calls.append((url, configured))

        def search(self, query: str, limit: int, data_fato: Any = None) -> list[Any]:
            return []

    class FakeFtsSearcher:
        def __init__(self, url: str) -> None:
            self.url = url

        def search(self, query: str, limit: int, data_fato: Any = None) -> list[Any]:
            return []

    settings = Settings(
        _env_file=None,
        embedding_provider="harrier",
        retrieval_path="fallback",
        dense_backend="pgvector",
        embedding_model_revision="abc123",
    )

    monkeypatch.setattr("src.api.main.get_settings", lambda: settings)
    monkeypatch.setattr("src.api.main.PostgresRepo", lambda url: FakeRepo())
    monkeypatch.setattr("src.api.main.get_encoder", lambda configured: encoder)
    monkeypatch.setattr("src.api.main.PgDenseSearcher", FakeDenseSearcher)
    monkeypatch.setattr("src.api.main.PgFtsSearcher", FakeFtsSearcher)

    pipeline = build_default_pipeline(settings, None)
    adapter = build_eval_pipeline()

    assert pipeline.encoder is encoder
    assert dense_calls[0][1] is encoder
    assert callable(adapter)
    assert encoder.probes == ["probe"]


def test_build_eval_pipeline_fails_clearly_without_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(settings: Any, data_atualizacao_base: Any) -> Any:
        raise RuntimeError("connection refused")

    monkeypatch.setattr("src.api.main.build_default_pipeline", unavailable)

    with pytest.raises(RuntimeError, match="pipeline real de avalia"):
        build_eval_pipeline()


def test_build_eval_pipeline_fails_when_encoder_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.api.main.get_settings",
        lambda: Settings(embedding_model_revision="abc123"),
    )
    monkeypatch.setattr(
        "src.api.main.build_default_pipeline",
        lambda settings, data_atualizacao_base: FakeDefaultPipeline(FakeEncoder(fail=True)),
    )

    with pytest.raises(RuntimeError, match="embedding de teste") as excinfo:
        build_eval_pipeline()

    assert "safetensors" in str(excinfo.value)
    assert "GGUF" in str(excinfo.value)


def test_build_eval_pipeline_fails_when_model_path_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing-model"
    monkeypatch.setattr(
        "src.api.main.get_settings",
        lambda: Settings(
            _env_file=None,
            embedding_provider="harrier",
            retrieval_path="fallback",
            embedding_model_revision="abc123",
            harrier_model_path=str(missing),
        ),
    )
    monkeypatch.setattr(
        "src.api.main.build_default_pipeline",
        lambda settings, data_atualizacao_base: FakeDefaultPipeline(),
    )

    with pytest.raises(RuntimeError, match="caminho do modelo"):
        build_eval_pipeline()


def test_build_eval_pipeline_fails_with_unpinned_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.api.main.get_settings",
        lambda: Settings(embedding_model_revision=""),
    )
    monkeypatch.setattr(
        "src.api.main.build_default_pipeline",
        lambda settings, data_atualizacao_base: FakeDefaultPipeline(FakeEncoder(revision="")),
    )

    with pytest.raises(RuntimeError, match="EMBEDDING_MODEL_REVISION"):
        build_eval_pipeline()


# ---------------------------------------------------------------------------
# E2.2 (DEP-2) -- T1-T18: trace do adaptador de avaliacao.
# ---------------------------------------------------------------------------


def test_adapter_propaga_trace_dict_do_pipeline() -> None:
    """T1: o trace que o produtor entrega chega ao PipelineResult do adaptador."""

    producer = {
        "retrieval": {"pool": {"dense": ["lmp/art1"]}},
        "prompt_version": "v3",
        "model": "replay",
    }
    result = ResultWithTrace(
        answer=_answer([_citation()]),
        retrieved_ids=("lmp/art1",),
        claims_supported=(True,),
        trace=producer,
    )
    adapter = make_eval_pipeline(FakeTracefulChatPipeline(result))

    trace = adapter({"id": "q001", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert trace["retrieval"]["pool"]["dense"] == ["lmp/art1"]
    assert trace["trace_origem"] == "pipeline"
    assert trace["prompt_version"] == "v3"
    assert trace["model"] == "replay"
    assert RecordTrace.model_validate(trace).retrieval is not None


def test_adapter_prefere_answer_traced_e_nao_chama_answer() -> None:
    """T2: com os dois contratos, so answer_traced e chamado (F1)."""

    result = ApiPipelineResult(
        answer=_answer([_citation()]), retrieved_ids=("lmp/art1",), claims_supported=(True,)
    )
    pipeline = FakeTracedPipeline(result, _trail([_step("orquestrador", "usuaria", "x", "y", 1.0)]))
    question = {"id": "q002", "pergunta": "Qual o prazo?", "data_fato": "2024-01-02"}

    adapted = make_eval_pipeline(pipeline)(question)

    assert pipeline.traced_calls == 1
    assert pipeline.answer_calls == 0
    message, facts = pipeline.traced_args[0]
    assert message == "Qual o prazo?"
    assert facts == facts_from_question(question)
    assert facts is not None and facts.data_fato == date(2024, 1, 2)
    assert adapted.retrieved_ids == ("lmp/art1",)


def test_adapter_converte_trail_dos_agentes() -> None:
    """T3: trail real (TraceStep) vira latency_ms + agents, com mapeamento explicito."""

    steps = [
        _step("seguranca", "recuperacao", "risco", "sem risco imediato", 2.0),
        _step("recuperacao", "resposta", "evidencia", "3 dispositivo(s) por busca", 30.0),
        _step("resposta", "verificador", "rascunho", "rascunho 1 com 1 citacao", 100.0),
        _step("verificador", "orquestrador", "veredito", "aprovado (1/1)", 5.0),
        _step("resposta", "verificador", "rascunho", "rascunho 2 com 1 citacao", 50.0),
        _step("verificador", "orquestrador", "veredito", "aprovado (1/1)", 4.0),
        _step("orquestrador", "usuaria", "resposta_final", "resposta entregue", 1.0),
    ]
    result = ApiPipelineResult(
        answer=_answer([_citation()]), retrieved_ids=("lmp/art1",), claims_supported=(True,)
    )
    pipeline = FakeTracedPipeline(result, _trail(steps, trace_id="t1"))

    trace = make_eval_pipeline(pipeline)({"id": "q003", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    latency = trace["latency_ms"]
    assert latency["generate"] == 150.0
    assert latency["verify"] == 9.0
    assert latency["search"] is None
    assert latency["expand"] is None
    assert latency["embed"] is None
    assert latency["fuse"] is None
    agents = trace["agents"]
    assert agents["trace_id"] == "t1"
    assert agents["n_steps"] == 7
    assert agents["por_agente_ms"] == {
        "seguranca": 2.0,
        "recuperacao": 30.0,
        "resposta": 150.0,
        "verificador": 9.0,
        "orquestrador": 1.0,
    }
    assert len(agents["steps"]) == 7
    assert set(agents["steps"][0]) == {"agent", "to", "kind", "decision", "elapsed_ms"}
    assert agents["steps"][0]["agent"] == "seguranca"
    assert agents["steps"][0]["elapsed_ms"] == 2.0
    assert trace["retrieval"] is None
    assert trace["context"] is None
    assert trace["trace_origem"] == "answer_traced"
    assert trace["controle"] == "medido"
    assert "retrieval.pool" in trace["nao_disponivel"]
    assert "context" in trace["nao_disponivel"]
    assert "steps" not in trace

    validated = RecordTrace.model_validate(trace)
    assert validated.latency_ms is not None
    assert validated.latency_ms.generate == 150.0
    assert validated.latency_ms.verify == 9.0
    assert validated.latency_ms.search is None
    assert validated.retrieval is None


def test_adapter_aceita_trail_em_dict_e_converte() -> None:
    """T4: trail serializado (mapping) e convertido, nao repassado como extra (F10)."""

    trail = {
        "trace_id": "t2",
        "steps": [
            {
                "agent": "seguranca",
                "to": "recuperacao",
                "kind": "risco",
                "decision": "sem risco imediato",
                "elapsed_ms": 3.0,
            },
            {
                "agent": "resposta",
                "to": "verificador",
                "kind": "rascunho",
                "decision": "rascunho 1 com 1 citacao",
                "elapsed_ms": 21.0,
            },
            {
                "agent": "verificador",
                "to": "orquestrador",
                "kind": "veredito",
                "decision": "aprovado (1/1)",
                "elapsed_ms": 7.0,
            },
        ],
    }
    result = ApiPipelineResult(
        answer=_answer([_citation()]), retrieved_ids=("lmp/art1",), claims_supported=(True,)
    )
    pipeline = FakeTracedPipeline(result, trail)

    trace = make_eval_pipeline(pipeline)({"id": "q004", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert trace["agents"]["trace_id"] == "t2"
    assert trace["agents"]["n_steps"] == 3
    assert trace["agents"]["por_agente_ms"]["seguranca"] == 3.0
    assert trace["latency_ms"]["generate"] == 21.0
    assert trace["latency_ms"]["verify"] == 7.0
    assert trace["retrieval"] is None
    # F10: se o mapping passasse cru, "steps" ficaria no topo como extra.
    assert "steps" not in trace
    assert "trace_id" not in trace


def test_adapter_preenche_identidade_sem_sobrescrever_o_produtor() -> None:
    """T5: prompt_version/model do produtor sao mantidos; so o ausente e acrescentado."""

    producer = {"prompt_version": "v9", "model": "m-x"}
    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)), producer
    )

    trace = make_eval_pipeline(pipeline)({"id": "q005", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert trace["prompt_version"] == "v9"
    assert trace["model"] == "m-x"
    assert trace["controle"] == "medido"
    assert trace["trace_origem"] == "answer_traced"


def test_adapter_minimo_honesto_do_single_agent() -> None:
    """T6: single-agent real declara identidade e o que nao pode medir (com motivo)."""

    result = ApiPipelineResult(
        answer=_answer([_citation()]), retrieved_ids=("lmp/art1",), claims_supported=(True,)
    )
    adapter = make_eval_pipeline(_production_like(result))

    trace = adapter({"id": "q006", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert trace["prompt_version"] == PROMPT_VERSION == "v3"
    assert trace["model"] == MODEL_NAME
    assert trace["controle"] == "medido"
    assert trace["trace_origem"] == "adaptador"
    assert trace["retrieval"] is None
    assert trace["context"] is None
    assert trace["latency_ms"] is None
    motivos = trace["nao_disponivel"]
    assert set(motivos) == {"retrieval.pool", "context", "latency_ms"}
    assert "hybrid_search" in motivos["retrieval.pool"]
    assert "context_ids" in motivos["context"]
    assert "cronometro" in motivos["latency_ms"]
    validated = RecordTrace.model_validate(trace)
    assert validated.retrieval is None
    assert validated.prompt_version == "v3"


def test_adapter_sem_fatos_observaveis_devolve_trace_none() -> None:
    """T7: sem trace, sem settings e sem cliente, o contrato antigo continua (A5)."""

    chat = FakeChatPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",))
    )

    adapted = make_eval_pipeline(chat)({"id": "q007", "pergunta": "Qual o prazo?"})

    assert adapted.trace is None
    assert adapted.retrieved_ids == ("lmp/art1",)


def test_adapter_marca_guardrail_na_emergencia() -> None:
    """T8: emergencia ganha controle=guardrail e nao inventa medicao."""

    result = ApiPipelineResult(
        answer=_answer(), emergencia=True, retrieved_ids=(), claims_supported=(True,)
    )

    adapted = make_eval_pipeline(_production_like(result))(
        {"id": "q008", "pergunta": "Ele esta me batendo agora."}
    )

    assert isinstance(adapted.trace, dict)
    assert adapted.trace["controle"] == "guardrail"
    assert adapted.trace["retrieval"] is None
    assert adapted.trace["latency_ms"] is None
    assert adapted.claims_supported == []


def test_adapter_marca_abstencao() -> None:
    """T9: abstencao ganha controle=abstencao e zera as claims (regra existente)."""

    result = ApiPipelineResult(
        answer=_answer([_citation()], abstencao=True),
        retrieved_ids=("lmp/art1",),
        claims_supported=(True,),
    )

    adapted = make_eval_pipeline(_production_like(result))(
        {"id": "q009", "pergunta": "Qual o prazo?"}
    )

    assert isinstance(adapted.trace, dict)
    assert adapted.trace["controle"] == "abstencao"
    assert adapted.claims_supported == []
    assert adapted.abstained is True


def test_adapter_nao_invoca_a_property_llm() -> None:
    """T10: o adaptador le o cliente existente por vars(), nunca a property llm."""

    result = ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",))
    pipeline = FakePropertyLlmPipeline(result)

    adapted = make_eval_pipeline(pipeline)({"id": "q010", "pergunta": "Qual o prazo?"})

    with pytest.raises(AssertionError, match="construiu cliente"):
        # a armadilha esta armada: toca-la construiu o cliente
        _tocado = pipeline.llm
        assert _tocado is not None
    trace = adapted.trace or {}
    assert trace.get("model", MODEL_NAME) == MODEL_NAME


def test_single_agent_answer_traced_without_pool_names_the_production_reason() -> None:
    """O motivo depende de COMO foi observado, nao do nome do metodo (achado e33-1)."""

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"prompt_version": "v9", "model": "m-x"},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q008", "pergunta": "Qual o prazo?"}).trace

    motivo = trace["nao_disponivel"]["retrieval.pool"]
    assert "hybrid_search" in motivo
    assert "trail" not in motivo


def test_extra_latency_key_does_not_count_as_measured_latency() -> None:
    """A2: chave fora das seis tipadas nao sobrevive ao registro, entao nao mede."""

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"retrieval": {"pool": {"dense": ["lmp/art1"]}}, "latency_ms": {"rerank": 12.0}},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q010", "pergunta": "Qual o prazo?"}).trace

    assert "latency_ms" in trace["nao_disponivel"]


def test_typed_latency_trace_counts_as_measured() -> None:
    """A3: produtor que entrega LatencyTrace (modelo) nao recebe motivo de ausencia."""

    from src.eval.records import LatencyTrace

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {
            "retrieval": {"pool": {"dense": ["lmp/art1"]}},
            "latency_ms": LatencyTrace(generate=1500.0),
        },
    )

    trace = make_eval_pipeline(pipeline)({"id": "q011", "pergunta": "Qual o prazo?"}).trace

    assert "latency_ms" not in trace.get("nao_disponivel", {})


def test_retrieval_without_pool_is_named_as_unmeasured() -> None:
    """retrieval sem pool nao e' medicao: omitir o motivo deixaria passar por medido."""

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"retrieval": {"top_k": 10, "pool_dense": 50, "pool_fts": 50}},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q009", "pergunta": "Qual o prazo?"}).trace

    assert "retrieval.pool" in trace["nao_disponivel"]


def test_trace_incompativel_falha_com_o_qid() -> None:
    """T11: container de trace desconhecido para a rodada nomeando a pergunta."""

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)), object()
    )
    adapter = make_eval_pipeline(pipeline)

    with pytest.raises(ValueError, match="trace incompatível em q007") as excinfo:
        adapter({"id": "q007", "pergunta": "Qual o prazo?"})

    assert "object" in str(excinfo.value)


def test_trace_de_forma_invalida_falha_no_registro_com_o_qid() -> None:
    """T12: o adaptador entrega e o harness valida a forma, com o qid (F3)."""

    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"retrieval": 5},
    )
    jsonl = case_file("trace_invalido.jsonl")
    adapter = make_eval_pipeline(pipeline)

    with pytest.raises(ValueError, match="trace inválido em q007"):
        run_eval([_one_question("q007")], pipeline=adapter, out_path=None, jsonl_path=jsonl)


def test_trace_nao_altera_o_relatorio_agregado() -> None:
    """T13: o trace e evidencia, nunca metrica (R4)."""

    def run(trace: Mapping[str, Any] | None) -> Any:
        def pipeline(question: Mapping[str, Any]) -> EvalPipelineResult:
            return EvalPipelineResult(
                retrieved_ids=("lmp/art100",),
                answer="Resposta.",
                latency_ms=1.0,
                citations=("lmp/art100",),
                claims_supported=(True,),
                trace=trace,
            )

        return run_eval([_one_question()], pipeline=pipeline, out_path=None, run_id="e22")

    com_trace = run({"retrieval": {"pool": {"dense": ["lmp/art100"]}}, "prompt_version": "v3"})
    sem_trace = run(None)

    assert com_trace.model_dump() == sem_trace.model_dump()
    assert "trace" not in com_trace.model_dump()


def test_run_eval_com_pool_produz_sidecar_e_diagnose_sem_indeterminado() -> None:
    """T14 / A2: pool no trace -> sidecar com pool -> P1 selecao/alta (F8)."""

    questions_file = _question_file("perguntas_com_pool.jsonl", _pool_questions())
    jsonl = case_file("com_pool.jsonl")
    pipeline = FakePoolTracedPipeline()

    run_eval(
        load_questions(questions_file),
        pipeline=make_eval_pipeline(pipeline),
        out_path=None,
        jsonl_path=jsonl,
        run_id="e22-com-pool",
    )

    assert pipeline.calls == 12
    records = read_records(jsonl)
    assert len(records) == 12
    trace = records[0].trace
    assert trace is not None
    assert trace.retrieval is not None
    assert trace.retrieval.pool is not None
    assert len(trace.retrieval.pool["dense"]) == 11
    assert _gold(0) in trace.retrieval.pool["dense"]

    payload = _diagnose(jsonl)
    p1 = _conclusion(payload, "P1")
    assert p1["variante"] == "selecao"
    assert p1["confianca"] == "alta"
    assert payload["funil"]["pool_recall_at_50"]["melhor_fonte"] == 1.0
    assert "trace.retrieval.pool" not in _nao_medido_fields(payload)


def test_run_eval_sem_pool_mantem_indeterminado() -> None:
    """T15 / A3: sem pool o diagnostico continua indeterminado (F9, contraprova)."""

    questions_file = _question_file("perguntas_sem_pool.jsonl", _pool_questions())
    jsonl = case_file("sem_pool.jsonl")
    chat = FakeChatPipeline(
        ApiPipelineResult(
            answer=_answer([_citation("lmp/art999")]),
            retrieved_ids=("lmp/art999",),
            claims_supported=(True,),
        )
    )

    run_eval(
        load_questions(questions_file),
        pipeline=make_eval_pipeline(chat),
        out_path=None,
        jsonl_path=jsonl,
        run_id="e22-sem-pool",
    )

    records = read_records(jsonl)
    assert [record.trace for record in records] == [None] * 12

    payload = _diagnose(jsonl)
    p1 = _conclusion(payload, "P1")
    assert p1["variante"] == "indeterminado"
    assert p1["confianca"] == "nao_medido"
    assert "trace.retrieval.pool" in _nao_medido_fields(payload)


def test_trace_nao_carrega_o_texto_da_pergunta() -> None:
    """T16: privacidade por construcao -- nenhum texto da usuaria no trace."""

    pergunta = "meu marido me ameacou com faca"
    steps = [
        _step("seguranca", "recuperacao", "risco", "sem risco imediato", 1.0),
        _step("recuperacao", "resposta", "evidencia", "2 dispositivo(s) por busca", 12.0),
        _step("resposta", "verificador", "rascunho", "rascunho 1 com 1 citacao", 40.0),
        _step("verificador", "orquestrador", "veredito", "aprovado (1/1)", 3.0),
        _step("orquestrador", "usuaria", "resposta_final", "resposta entregue", 1.0),
    ]
    result = ApiPipelineResult(
        answer=_answer([_citation()]), retrieved_ids=("lmp/art1",), claims_supported=(True,)
    )
    pipeline = FakeTracedPipeline(result, _trail(steps, trace_id="t16"))

    trace = make_eval_pipeline(pipeline)({"id": "q016", "pergunta": pergunta}).trace

    assert trace is not None
    serialized = json.dumps(trace, ensure_ascii=False)
    assert pergunta not in serialized
    assert "marido" not in serialized
    assert "faca" not in serialized


def test_sidecar_com_trace_volta_pelo_contrato_v1() -> None:
    """T17 / A10: to_json_line -> read_records -> parse_record preserva o trace."""

    jsonl = case_file("roundtrip.jsonl")
    _run_one(
        jsonl,
        trace={
            "prompt_version": "v3",
            "model": "fake",
            "controle": "medido",
            "retrieval": {"pool": {"dense": ["lmp/art1"]}},
        },
    )

    record = read_records(jsonl)[0]
    assert record.schema == SCHEMA_VERSION == "eval/question/v1"
    assert record.trace is not None
    assert record.trace.prompt_version == "v3"
    assert (record.trace.model_extra or {}).get("controle") == "medido"

    again = parse_record(json.loads(to_json_line(record)), where="roundtrip")
    assert again.trace is not None
    assert again.trace.prompt_version == "v3"
    assert (again.trace.model_extra or {}).get("controle") == "medido"
    assert again.trace.retrieval is not None
    assert again.trace.retrieval.pool == {"dense": ["lmp/art1"]}


def test_answer_traced_preserva_o_resultado_de_answer() -> None:
    """T18 / R1: answer_traced e answer entregam o mesmo resultado avaliado."""

    multiagent = MultiAgentPipeline(_MultiAgentInner())
    question = {"id": "q018", "pergunta": "Qual o prazo da medida protetiva?"}

    traced = make_eval_pipeline(multiagent)(question)
    plain = make_eval_pipeline(_AnswerOnly(multiagent))(question)

    assert traced.retrieved_ids == ("lmp/art1",)
    for field in (
        "retrieved_ids",
        "answer",
        "citations",
        "abstained",
        "emergency",
        "claims_supported",
    ):
        assert getattr(traced, field) == getattr(plain, field), field


# ---------------------------------------------------------------------------
# E3.3 (DEP-2b) -- pool por fonte no trace do caminho de producao.
#
# O caminho exercitado aqui e o de producao: LegalRAGPipeline.answer_traced ->
# make_eval_pipeline -> run_eval -> diagnostico.  O pool tem de sair do proprio
# hybrid_search (dense/fts/fused), nao de data/eval/_pools_150.json: o replay
# usa pool_profile e chaves "dense_<variante>", que nao aparecem aqui.
# ---------------------------------------------------------------------------

E33_WORK = Path(__file__).resolve().parents[2] / ".agwork" / "e3.3"
E33_QUESTIONS = 12


def e33_file(name: str) -> Path:
    """Caminho por caso em .agwork/e3.3, apagando copias velhas."""

    path = E33_WORK / "producao"
    path.mkdir(parents=True, exist_ok=True)
    target = path / name
    for stale in (target, target.with_suffix(".json")):
        stale.unlink(missing_ok=True)
    return target


def _e33_question_file(name: str, questions: Sequence[Mapping[str, Any]]) -> Path:
    path = e33_file(name)
    lines = [
        json.dumps(dict(question), ensure_ascii=False, allow_nan=False) for question in questions
    ]
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _production_settings() -> Settings:
    return Settings(
        _env_file=None,
        retrieval_path="fallback",
        query_expansion=False,
        max_devices=10,
        max_devices_per_article=3,
        hybrid_lexical_weight=0.2,
    )


def _hit(device_id: str) -> dict[str, Any]:
    return {"device_id": device_id, "norm_version_id": 1, "score": 1.0}


class ProductionDenseSpy:
    """Dense falso: 10 distratores da pergunta e o ouro na 11a posicao."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, date | None]] = []

    def search(
        self, query: str, limit: int, data_fato: date | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, limit, data_fato))
        index = _index_of(query)
        return [_hit(device_id) for device_id in [*_distractors(index), _gold(index)]]


class ProductionFtsSpy:
    """FTS falso: os mesmos distratores na ordem inversa; o ouro nunca aparece."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, date | None]] = []

    def search(
        self, query: str, limit: int, data_fato: date | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, limit, data_fato))
        return [_hit(device_id) for device_id in reversed(_distractors(_index_of(query)))]


class ProductionPoolLLM:
    """LLM fake: cita o primeiro distrator da pergunta, sem rede."""

    model_name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, system: str, user: str, *, timeout: float = 30.0) -> str:
        self.calls += 1
        index = _index_of(user)
        return llm_json([_distractors(index)[0]])


def production_pool_pipeline(
    count: int = E33_QUESTIONS,
) -> tuple[LegalRAGPipeline, ProductionDenseSpy, ProductionFtsSpy, Any]:
    """Pipeline single-agent real com Postgres/encoder/LLM fakes (sem rede)."""

    repo = ApiFakeRepo(
        [
            make_row(device_id=device_id, version=1)
            for index in range(count)
            for device_id in [*_distractors(index), _gold(index)]
        ]
    )
    dense = ProductionDenseSpy()
    fts = ProductionFtsSpy()
    pipeline = LegalRAGPipeline(
        repo=repo,
        settings=_production_settings(),
        llm=ProductionPoolLLM(),
        dense=dense,
        fts=fts,
    )
    return pipeline, dense, fts, repo


def _e33_question(index: int = 0) -> str:
    return f"Pergunta q{index:03d}: qual o prazo da medida protetiva?"


def test_answer_traced_do_single_agent_emite_pool_das_fontes() -> None:
    """A4: o pool sai do hybrid_search na ordem da fusao e nao muda o resultado."""

    pipeline, dense, fts, _ = production_pool_pipeline(count=1)
    pergunta = _e33_question()
    facts = facts_from_question({"pergunta": pergunta})

    outcome = pipeline.answer_traced(pergunta, facts)

    assert isinstance(outcome.trace, Mapping)
    pool = outcome.trace["retrieval"]["pool"]
    assert list(pool) == ["dense", "fts", "fused"]
    assert pool["dense"] == [*_distractors(0), _gold(0)]
    assert pool["fts"] == list(reversed(_distractors(0)))
    assert pool["fused"][-1] == _gold(0)
    assert set(pool["fused"]) == {*_distractors(0), _gold(0)}
    assert len(dense.calls) == 1
    assert len(fts.calls) == 1
    # O ouro esta no pool e fora do top-10: e o caso que separa selecao de indexacao.
    assert _gold(0) not in outcome.result.retrieved_ids
    assert set(outcome.result.retrieved_ids) == set(_distractors(0))

    # R1: o trace e evidencia; answer e answer_traced entregam o mesmo avaliado.
    plain = pipeline.answer(pergunta, facts)
    assert plain.retrieved_ids == outcome.result.retrieved_ids
    assert plain.answer.model_dump() == outcome.result.answer.model_dump()

    # Coleta ligada so no caminho com trace.
    assert pipeline.deps_recuperacao().coletar_pools is False
    assert pipeline.deps_recuperacao(coletar_pools=True).coletar_pools is True


def test_adaptador_transporta_o_pool_do_single_agent_sem_reinterpretar() -> None:
    """A5: answer_traced -> adaptador -> Trace v1 preserva o pool palavra por palavra."""

    pipeline, _, _, _ = production_pool_pipeline(count=1)

    trace = make_eval_pipeline(pipeline)({"id": "q000", "pergunta": _e33_question()}).trace

    assert isinstance(trace, Mapping)
    assert trace["trace_origem"] == "answer_traced"
    assert trace["controle"] == "medido"
    assert trace["retrieval"]["pool"]["dense"] == [*_distractors(0), _gold(0)]
    assert trace["retrieval"]["pool"]["fts"] == list(reversed(_distractors(0)))
    assert "retrieval.pool" not in trace.get("nao_disponivel", {})
    validated = RecordTrace.model_validate(trace)
    assert validated.retrieval is not None
    assert validated.retrieval.pool == trace["retrieval"]["pool"]


def test_run_eval_com_o_pool_da_producao_conclui_p1_selecao_alta() -> None:
    """A6 / F8: ponta a ponta producao -> sidecar -> P1 selecao/alta (nao replay)."""

    questions_file = _e33_question_file("perguntas.jsonl", _pool_questions(E33_QUESTIONS))
    jsonl = e33_file("producao.jsonl")
    pipeline, dense, fts, _ = production_pool_pipeline()

    run_eval(
        load_questions(questions_file),
        pipeline=make_eval_pipeline(pipeline),
        out_path=None,
        jsonl_path=jsonl,
        run_id="e33-producao",
    )

    assert len(dense.calls) == E33_QUESTIONS
    assert len(fts.calls) == E33_QUESTIONS
    records = read_records(jsonl)
    assert len(records) == E33_QUESTIONS

    first = records[0]
    assert first.trace is not None
    assert first.trace.retrieval is not None
    pool = first.trace.retrieval.pool
    assert pool is not None
    assert list(pool) == ["dense", "fts", "fused"]
    assert pool["dense"] == [*_distractors(0), _gold(0)]
    assert pool["fts"] == list(reversed(_distractors(0)))
    assert _gold(0) not in first.retrieved
    # Contraprova do "nao e replay": o replay grava pool_profile e chaves
    # dense_<variante>; aqui a chave e dense e a origem e answer_traced.
    extra = first.trace.model_extra or {}
    assert extra.get("pool_profile") is None
    assert extra.get("trace_origem") == "answer_traced"

    payload = _diagnose(jsonl)
    p1 = _conclusion(payload, "P1")
    assert p1["variante"] == "selecao"
    assert p1["confianca"] == "alta"
    assert payload["funil"]["pool_recall_at_50"]["melhor_fonte"] == 1.0
    assert "trace.retrieval.pool" not in _nao_medido_fields(payload)


def test_answer_traced_sem_pool_medido_mantem_o_motivo_nomeado() -> None:
    """A7: sem medicao o campo continua ausente E nomeado (nao vira medido por omissao)."""

    pipeline = LegalRAGPipeline(
        repo=object(),
        settings=Settings(_env_file=None, retrieval_path="fallback"),
    )
    pergunta = _e33_question()

    outcome = pipeline.answer_traced(pergunta, facts_from_question({"pergunta": pergunta}))

    # E4.3: a recuperacao que falhou mediu expand+search; o pool continua ausente
    # (o trace deixou de ser vazio por causa da latencia medida, nao do pool).
    assert outcome.trace.get("retrieval") is None
    assert outcome.trace["latency_ms"]["search"] is not None
    assert outcome.result.answer.abstencao is True

    trace = make_eval_pipeline(pipeline)({"id": "q000", "pergunta": pergunta}).trace
    assert isinstance(trace, Mapping)
    assert trace["retrieval"] is None
    assert "retrieval.pool" in trace["nao_disponivel"]
    validated = RecordTrace.model_validate(trace)
    assert validated.retrieval is None


def test_answer_nao_liga_a_coleta_e_answer_traced_liga(monkeypatch: pytest.MonkeyPatch) -> None:
    """A8: o coletor so e passado quando o trace e pedido (answer nao paga a coleta)."""

    from src.services import retrieval as servico

    vistos: list[Any] = []
    original = servico.hybrid_search

    def spy(*args: Any, **kwargs: Any) -> Any:
        vistos.append(kwargs.get("coleta"))
        return original(*args, **kwargs)

    monkeypatch.setattr(servico, "hybrid_search", spy)
    pipeline, _, _, _ = production_pool_pipeline(count=1)
    pergunta = _e33_question()

    pipeline.answer(pergunta)
    pipeline.answer_traced(pergunta)

    assert vistos[0] is None
    assert vistos[1] is not None


# ---------------------------------------------------------------------------
# E4.3 (latencia por etapa) -- com_identidade: a medicao do produtor vence.
#
# O motivo de "nao medido" so e escrito quando o produtor nao entregou nenhuma
# etapa cronometrada; um mapping com pelo menos uma etapa medida vence, e as
# etapas nulas dentro dele continuam nulas (nunca zero).
# ---------------------------------------------------------------------------

E43_CHAVES = ("expand", "embed", "search", "fuse", "generate", "verify")


def test_trace_com_latency_do_produtor_nao_recebe_o_motivo_de_nao_medido() -> None:
    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"latency_ms": {"search": 321.0}},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q020", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert "latency_ms" not in (trace.get("nao_disponivel") or {})
    validated = RecordTrace.model_validate(trace)
    assert validated.latency_ms is not None
    assert validated.latency_ms.search == 321.0
    assert validated.latency_ms.generate is None


@pytest.mark.parametrize(
    "latency",
    [None, {}, dict.fromkeys(E43_CHAVES)],
    ids=["nulo", "vazio", "tudo-nulo"],
)
def test_trace_sem_medicao_do_produtor_recebe_o_motivo(latency: Any) -> None:
    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"latency_ms": latency},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q021", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    motivo = trace["nao_disponivel"]["latency_ms"]
    assert "cronometro" in motivo


def test_trace_sem_latency_nenhuma_recebe_o_motivo() -> None:
    pipeline = FakeTracedPipeline(
        ApiPipelineResult(answer=_answer([_citation()]), retrieved_ids=("lmp/art1",)),
        {"retrieval": {"pool": {"dense": ["lmp/art1"]}}},
    )

    trace = make_eval_pipeline(pipeline)({"id": "q022", "pergunta": "Qual o prazo?"}).trace

    assert isinstance(trace, dict)
    assert "latency_ms" in trace["nao_disponivel"]
    assert "cronometro" in trace["nao_disponivel"]["latency_ms"]


def test_sidecar_do_single_agent_guarda_a_latencia_por_etapa() -> None:
    """Ponta a ponta: answer_traced -> adaptador -> Trace validado, sem motivo."""

    pipeline, _, _, _ = production_pool_pipeline(count=1)

    trace = make_eval_pipeline(pipeline)(
        {"id": "q000", "pergunta": _e33_question()}
    ).trace

    assert isinstance(trace, Mapping)
    assert "latency_ms" not in (trace.get("nao_disponivel") or {})
    validated = RecordTrace.model_validate(trace)
    assert validated.latency_ms is not None
    assert validated.latency_ms.expand is not None
    assert validated.latency_ms.search is not None
    assert validated.latency_ms.generate is not None
    assert validated.latency_ms.verify is not None
    # Unicas duas que o caminho nao separa: None, com motivo no relatorio.
    assert validated.latency_ms.embed is None
    assert validated.latency_ms.fuse is None


