"""E4.2: runner de avaliacao ao vivo (full e retrieval) sem rede nos testes.

O runner tem dois modos com contratos diferentes:

- full: o harness de avaliacao (run_eval) com o adaptador make_eval_pipeline,
  sidecar v1 (eval/question/v1) e meta de procedencia;
- retrieval: so pipeline.retrieve(..., coletar_pools=True), sem LLM, com JSONL
  proprio (live-retrieval/v1) e agregados.  Nada aqui pode se passar por um
  registro v1, porque nao houve geracao.

Protocolo do host: tmp_path do pytest nao funciona (ACL).  Os testes usam
.agwork/e42/ e nenhum deles toca a rede: o pipeline e injetado por
pipeline_factory.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from scripts.run_live_eval import (
    FALLBACK_PREFIX,
    RETRIEVAL_SCHEMA,
    aggregate_retrieval,
    guard_pipeline,
    is_generation_failure,
    main,
    select_cohort,
)
from src.config import Settings
from src.contracts import Answer
from src.eval.metrics import latency_percentiles
from src.eval.records import read_records
from src.eval.run import EvalQuestion, PipelineResult, load_questions
from src.generate.llm import LLMUnavailable, MockLLM

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / ".agwork" / "e42" / "test_run_live_eval"


@pytest.fixture()
def tmp_path(request: pytest.FixtureRequest) -> Path:
    path = WORK / request.node.name
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_sem_env() -> Settings:
    """Settings deterministicas: nada do .env do host entra na rodada."""

    return Settings(_env_file=None, openrouter_zdr=True)


def answer(text: str, *, abstained: bool = False) -> Answer:
    return Answer(
        resposta=text,
        citacoes=[],
        proximos_passos=[],
        encaminhamentos=[],
        premissas=[],
        nivel_confianca="baixo",
        abstencao=abstained,
        motivo_abstencao="teste" if abstained else None,
    )


@dataclass(frozen=True)
class FakeResult:
    """O que make_eval_pipeline espera do pipeline de chat."""

    answer: Answer
    emergencia: bool = False
    retrieved_ids: tuple[str, ...] = ()
    claims_supported: tuple[bool, ...] = ()


def question_payload(
    qid: str,
    *,
    categoria: str = "prazo",
    gold: list[str] | None = None,
    split: str = "dev",
) -> dict[str, Any]:
    return {
        "id": qid,
        "pergunta": qid,
        "device_ids": list(gold or []),
        "categoria": categoria,
        "data_fato": "2026-10-01",
        "resposta_esperada": "resposta esperada de " + qid,
        "fonte": "teste",
        "dificuldade": "media",
        "split": split,
    }


def write_questions(path: Path, payloads: list[dict[str, Any]]) -> Path:
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in payloads),
        encoding="utf-8",
    )
    return path


def base_args(questions: Path, tmp_path: Path, mode: str) -> list[str]:
    return [
        "--mode",
        mode,
        "--questions",
        str(questions),
        "--split",
        "dev",
        "--limit",
        "0",
        "--out",
        str(tmp_path / "run.json"),
        "--jsonl",
        str(tmp_path / "run.jsonl"),
        "--meta",
        str(tmp_path / "run.meta.json"),
    ]


class FakeChat:
    """Pipeline de chat sem rede; registra cada chamada e o LLM efetivamente usado."""

    def __init__(self, texts: list[str], *, retrieved: list[str] | None = None) -> None:
        self.texts = list(texts)
        self.retrieved = list(retrieved or [])
        self.calls: list[str] = []
        self.llm_types: list[type[Any]] = []
        self._llm: Any = None

    def answer(self, message: str, facts: Any = None) -> FakeResult:
        self.calls.append(message)
        if self._llm is not None:
            self.llm_types.append(type(self._llm))
            self._llm.complete("system", "user")
        text = self.texts[min(len(self.calls) - 1, len(self.texts) - 1)]
        return FakeResult(
            answer=answer(text, abstained=text.startswith(FALLBACK_PREFIX)),
            retrieved_ids=tuple(self.retrieved),
            claims_supported=(True,),
        )


class ExplodingLLM:
    """Qualquer chamada a este cliente prova que o LLM real seria usado."""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        raise AssertionError("LLM real foi chamado no --dry-run")


@dataclass
class FakeEvidence:
    retrieved_ids: tuple[str, ...] = ()
    abstain_reason: str | None = None
    pools: dict[str, tuple[str, ...]] | None = None


class FakeRetrieval:
    """Pipeline que so implementa retrieve; o modo retrieval nao pede mais nada."""

    def __init__(self, evidence: dict[str, FakeEvidence]) -> None:
        self.evidence = evidence
        self.calls: list[tuple[str, bool]] = []

    def retrieve(
        self,
        message: str,
        facts: Any = None,
        *,
        coletar_pools: bool = False,
    ) -> FakeEvidence:
        self.calls.append((message, coletar_pools))
        return self.evidence[message]


# ---------------------------------------------------------------------------
# modo retrieval: schema proprio, agregados e nada de registro v1
# ---------------------------------------------------------------------------


def test_retrieval_aggregates_synthetic_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = [
        question_payload("q1", gold=["lmp/art1", "lmp/art2", "lmp/art3"]),
        question_payload("q2", gold=["cp/art5"]),
        question_payload("q3", categoria="fora_do_corpus"),
        question_payload("q4", categoria="emergencia"),
    ]
    questions = write_questions(tmp_path / "questions.jsonl", payloads)
    evidence = {
        # Ouro de artigo recuperado como paragrafo: recall por dispositivo 0,
        # recall por artigo 1/3.  E o teste que distingue as duas metricas.
        "q1": FakeEvidence(
            retrieved_ids=("lmp/art1/cpt", "cp/art9"),
            pools={
                "dense": ("lmp/art1/cpt", "cp/art9"),
                "fts": ("lmp/art2",),
            },
        ),
        "q2": FakeEvidence(
            retrieved_ids=("cp/art5",),
            pools={"dense": ("cp/art5",)},
        ),
        "q3": FakeEvidence(
            abstain_reason="nenhum_dispositivo_recuperado",
            pools={"dense": ("lmp/art9",)},
        ),
        "q4": FakeEvidence(
            abstain_reason="nenhum_dispositivo_recuperado",
            pools=None,
        ),
    }
    pipeline = FakeRetrieval(evidence)
    llm_builds: list[str] = []
    monkeypatch.setattr(
        "src.generate.llm.get_llm",
        lambda *args, **kwargs: llm_builds.append("get_llm") or ExplodingLLM(),
    )

    code = main(
        base_args(questions, tmp_path, "retrieval"),
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    assert llm_builds == []
    assert pipeline.calls == [("q1", True), ("q2", True), ("q3", True), ("q4", True)]

    rows = [
        json.loads(line)
        for line in (tmp_path / "run.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 4
    expected_keys = {
        "schema",
        "run_id",
        "qid",
        "categoria",
        "gold",
        "retrieved",
        "abstain_reason",
        "pool",
        "latency_ms",
    }
    for row in rows:
        assert set(row) == expected_keys
        assert row["schema"] == RETRIEVAL_SCHEMA
        # Prova negativa: sem geracao, nao pode haver campo de registro v1.
        assert "geracao" not in row
        assert "metricas" not in row

    by_qid = {row["qid"]: row for row in rows}
    assert by_qid["q1"]["categoria"] == "prazo"
    assert by_qid["q1"]["gold"] == ["lmp/art1", "lmp/art2", "lmp/art3"]
    assert by_qid["q1"]["retrieved"] == ["lmp/art1/cpt", "cp/art9"]
    assert by_qid["q1"]["pool"] == {
        "dense": ["lmp/art1/cpt", "cp/art9"],
        "fts": ["lmp/art2"],
    }
    assert by_qid["q3"]["abstain_reason"] == "nenhum_dispositivo_recuperado"
    assert by_qid["q4"]["pool"] == {}
    assert all(row["latency_ms"] >= 0.0 for row in rows)

    aggregates = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert aggregates["schema"] == "live-retrieval-aggregates/v1"
    assert aggregates["n_perguntas"] == 4
    assert aggregates["n_respondiveis"] == 2
    assert aggregates["recall_at_10"] == pytest.approx(0.5)
    assert aggregates["article_recall_at_10"] == pytest.approx(2.0 / 3.0)
    assert aggregates["recall_per_question"] == pytest.approx(0.5)
    assert aggregates["mrr_at_10"] == pytest.approx(0.5)
    assert aggregates["ndcg_at_10"] == pytest.approx(0.5)
    # dense mede q1 (0) e q2 (1); fts so mede q1 (1/3): denominador por fonte.
    assert aggregates["pool_recall_at_50"] == {
        "dense": pytest.approx(0.5),
        "fts": pytest.approx(1.0 / 3.0),
    }
    assert aggregates["gold_ausente_no_pool"] == [
        "q1:lmp/art1",
        "q1:lmp/art3",
    ]

    # Achado A1: nearest-rank do projeto, nao statistics.quantiles (exclusive
    # extrapola e passa do maximo em amostra pequena).
    latencies = [row["latency_ms"] for row in rows]
    percentis = latency_percentiles(latencies)
    assert aggregates["latency_ms_p50"] == pytest.approx(percentis["p50"])
    assert aggregates["latency_ms_p95"] == pytest.approx(percentis["p95"])
    assert aggregates["latency_ms_p95"] <= max(latencies)

    meta = json.loads((tmp_path / "run.meta.json").read_text(encoding="utf-8"))
    assert meta["schema"] == "live-eval/v1"
    assert meta["modo"] == "retrieval"
    assert meta["dry_run"] is False
    assert meta["coorte"]["n"] == 4
    assert meta["relatorio"] is None
    assert meta["overrides"]["dense_backend"] == "pgvector"
    assert meta["settings_efetivos"]["dense_backend"] == "pgvector"
    assert meta["settings_efetivos"]["embedding_dimensions"] == 1024
    assert meta["duracao_s"] >= 0.0
    assert meta["artefatos"]["agregados"] == str(tmp_path / "run.json")
    assert meta["artefatos"]["jsonl"] == str(tmp_path / "run.jsonl")


def test_pool_recall_truncates_at_50() -> None:
    """O pool e cortado em 50 por fonte: ouro na posicao 51 nao conta como achado."""

    first = EvalQuestion(
        id="q1",
        pergunta="q1",
        device_ids=["lmp/art1"],
        categoria="prazo",
        resposta_esperada="x",
        fonte="teste",
        dificuldade="media",
        split="dev",
    )
    second = EvalQuestion(
        id="q2",
        pergunta="q2",
        device_ids=["lmp/art2"],
        categoria="prazo",
        resposta_esperada="x",
        fonte="teste",
        dificuldade="media",
        split="dev",
    )
    filler = ["cp/art" + str(index) for index in range(100, 150)]
    rows = [
        {
            "schema": RETRIEVAL_SCHEMA,
            "run_id": "run",
            "qid": "q1",
            "gold": ["lmp/art1"],
            "retrieved": ["lmp/art1"],
            "abstain_reason": None,
            "pool": {"dense": [*filler, "lmp/art1"]},
            "latency_ms": 12.0,
        },
        {
            "schema": RETRIEVAL_SCHEMA,
            "run_id": "run",
            "qid": "q2",
            "gold": ["lmp/art2"],
            "retrieved": ["lmp/art2"],
            "abstain_reason": None,
            "pool": {"dense": ["lmp/art2", *filler]},
            "latency_ms": 14.0,
        },
    ]

    aggregates = aggregate_retrieval([first, second], rows)

    assert aggregates["pool_recall_at_50"]["dense"] == pytest.approx(0.5)
    assert aggregates["gold_ausente_no_pool"] == ["q1:lmp/art1"]
    # nearest-rank: com n=2 o p95 e o proprio maximo (14,0), nunca 13,0.
    assert aggregates["latency_ms_p50"] == pytest.approx(12.0)
    assert aggregates["latency_ms_p95"] == pytest.approx(14.0)


def test_unmeasured_aggregate_is_null_with_reason_not_zero() -> None:
    only_unanswerable = EvalQuestion(
        id="q1",
        pergunta="q1",
        device_ids=[],
        categoria="fora_do_corpus",
        resposta_esperada="x",
        fonte="teste",
        dificuldade="media",
        split="dev",
    )
    rows = [
        {
            "schema": RETRIEVAL_SCHEMA,
            "run_id": "run",
            "qid": "q1",
            "gold": [],
            "retrieved": [],
            "abstain_reason": "nenhum_dispositivo_recuperado",
            "pool": {},
            "latency_ms": 3.0,
        }
    ]

    aggregates = aggregate_retrieval([only_unanswerable], rows)

    assert aggregates["recall_at_10"] is None
    assert aggregates["article_recall_at_10"] is None
    assert aggregates["recall_per_question"] is None
    assert aggregates["mrr_at_10"] is None
    assert aggregates["ndcg_at_10"] is None
    assert aggregates["pool_recall_at_50"] == {}
    assert aggregates["nao_medido"]


# ---------------------------------------------------------------------------
# modo full: sidecar v1, guarda e meta
# ---------------------------------------------------------------------------


def test_full_writes_v1_sidecar_and_meta_records_effective_settings(
    tmp_path: Path,
) -> None:
    questions = write_questions(
        tmp_path / "questions.jsonl",
        [question_payload("q1", gold=["lmp/art1"])],
    )
    pipeline = FakeChat(["resposta sintetica"], retrieved=["lmp/art1"])
    seen: dict[str, Settings] = {}

    def factory(settings: Settings) -> FakeChat:
        seen["settings"] = settings
        return pipeline

    code = main(
        [
            *base_args(questions, tmp_path, "full"),
            "--dense-backend",
            "qdrant",
            "--provider-only",
            "deepinfra/fp8",
            "--no-zdr",
            "--min-interval",
            "0",
        ],
        pipeline_factory=factory,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    assert pipeline.calls == ["q1"]
    assert seen["settings"].dense_backend == "qdrant"
    assert seen["settings"].openrouter_zdr is False
    assert seen["settings"].openrouter_provider_only == "deepinfra/fp8"

    # O sidecar do full e o registro v1 de verdade: read_records le de volta.
    records = read_records(tmp_path / "run.jsonl")
    assert len(records) == 1
    assert records[0].schema == "eval/question/v1"
    assert records[0].qid == "q1"
    assert records[0].run_id == "run"
    assert records[0].retrieved == ["lmp/art1"]

    meta = json.loads((tmp_path / "run.meta.json").read_text(encoding="utf-8"))
    assert meta["modo"] == "full"
    assert meta["relatorio"]["n_questions"] == 1
    assert meta["settings_efetivos"]["dense_backend"] == "qdrant"
    assert meta["settings_efetivos"]["zdr"] is False
    assert meta["settings_efetivos"]["provider_only"] == "deepinfra/fp8"
    assert meta["settings_efetivos"]["llm_model"] == "openrouter/free"
    assert meta["overrides"]["dense_backend"] == "qdrant"
    assert meta["overrides"]["openrouter_zdr"] is False
    assert meta["overrides"]["openrouter_provider_only"] == "deepinfra/fp8"
    assert {"dense_backend", "openrouter_zdr", "openrouter_provider_only"} <= set(
        meta["overrides_explicitos"]
    )
    assert meta["artefatos"]["relatorio"] == str(tmp_path / "run.json")
    assert meta["artefatos"]["sidecar"] == str(tmp_path / "run.jsonl")
    assert any("qdrant" in note for note in meta["nao_medido"])


def test_full_stops_after_consecutive_generation_failures(tmp_path: Path) -> None:
    questions = write_questions(
        tmp_path / "questions.jsonl",
        [
            question_payload("q1", gold=["lmp/art1"]),
            question_payload("q2", gold=["lmp/art2"]),
            question_payload("q3", gold=["lmp/art3"]),
        ],
    )
    fallback = FALLBACK_PREFIX + " agora. Nenhuma resposta foi gerada."
    pipeline = FakeChat([fallback, fallback, fallback])

    code = main(
        [*base_args(questions, tmp_path, "full"), "--max-falhas", "2"],
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code != 0
    # A guarda para na segunda falha consecutiva: q3 nunca roda.
    assert pipeline.calls == ["q1", "q2"]
    assert not (tmp_path / "run.json").exists()
    assert not (tmp_path / "run.jsonl").exists()
    assert not (tmp_path / "run.meta.json").exists()


def test_guard_raises_llm_unavailable_and_resets_on_success() -> None:
    """Falha consecutiva conta; um sucesso no meio zera a contagem."""

    texts = iter(
        [
            FALLBACK_PREFIX + " x",
            "resposta ok",
            FALLBACK_PREFIX + " x",
            FALLBACK_PREFIX + " x",
        ]
    )
    calls: list[str] = []

    def adapter(question: dict[str, Any]) -> PipelineResult:
        calls.append(str(question["id"]))
        return PipelineResult(answer=next(texts))

    guarded = guard_pipeline(adapter, 2)
    guarded({"id": "q1"})
    guarded({"id": "q2"})
    guarded({"id": "q3"})
    with pytest.raises(LLMUnavailable):
        guarded({"id": "q4"})
    assert calls == ["q1", "q2", "q3", "q4"]


def test_guard_uses_the_real_fallback_text_and_ignores_abstention() -> None:
    """A guarda nao pode contar abstencao legitima como falha de geracao."""

    assert FALLBACK_PREFIX == "Não consegui gerar uma resposta com segurança"
    assert is_generation_failure(
        PipelineResult(answer=FALLBACK_PREFIX + " agora. Nenhuma resposta foi gerada.")
    )
    assert not is_generation_failure(
        PipelineResult(answer="Não encontrei base suficiente na minha base.", abstained=True)
    )


def test_dry_run_replaces_the_real_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    questions = write_questions(
        tmp_path / "questions.jsonl",
        [question_payload("q1", gold=["lmp/art1"])],
    )
    pipeline = FakeChat(["resposta de dry-run"], retrieved=["lmp/art1"])
    exploding = ExplodingLLM()
    pipeline._llm = exploding
    built: list[str] = []
    monkeypatch.setattr(
        "src.generate.llm.get_llm",
        lambda *args, **kwargs: built.append("get_llm") or ExplodingLLM(),
    )
    monkeypatch.setattr(
        "src.generate.llm.OpenRouterLLM.__init__",
        lambda *args, **kwargs: built.append("OpenRouterLLM"),
    )

    code = main(
        [*base_args(questions, tmp_path, "full"), "--dry-run"],
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    assert built == []
    assert exploding.calls == 0
    assert isinstance(pipeline._llm, MockLLM)
    assert pipeline.llm_types == [MockLLM]

    meta = json.loads((tmp_path / "run.meta.json").read_text(encoding="utf-8"))
    assert meta["dry_run"] is True


def test_retrieval_mode_never_builds_an_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = write_questions(
        tmp_path / "questions.jsonl",
        [question_payload("q1", gold=["lmp/art1"])],
    )
    pipeline = FakeRetrieval(
        {"q1": FakeEvidence(retrieved_ids=("lmp/art1",), pools={"dense": ("lmp/art1",)})}
    )
    built: list[str] = []
    monkeypatch.setattr(
        "src.generate.llm.get_llm",
        lambda *args, **kwargs: built.append("get_llm") or ExplodingLLM(),
    )

    code = main(
        base_args(questions, tmp_path, "retrieval"),
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    assert built == []
    assert pipeline.calls == [("q1", True)]


# ---------------------------------------------------------------------------
# artefato protegido e coorte
# ---------------------------------------------------------------------------


def test_refuses_to_overwrite_benchmark_artifact(tmp_path: Path) -> None:
    target = ROOT / "data" / "eval" / "benchmark_production.json"
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    questions = write_questions(
        tmp_path / "questions.jsonl",
        [question_payload("q1", gold=["lmp/art1"])],
    )
    built: list[Settings] = []

    code = main(
        [
            "--mode",
            "retrieval",
            "--questions",
            str(questions),
            "--split",
            "dev",
            "--limit",
            "0",
            "--out",
            str(target),
        ],
        pipeline_factory=lambda settings: built.append(settings) or FakeRetrieval({}),
        base_settings=settings_sem_env(),
    )

    assert code == 2
    assert built == []
    after = hashlib.sha256(target.read_bytes()).hexdigest()
    assert after == before


def test_limit_reaches_the_written_artifact(tmp_path: Path) -> None:
    """Achado A3: um main() que ignore --limit nao pode passar despercebido."""

    questions = write_questions(
        tmp_path / "questions.jsonl",
        [
            question_payload("q1", gold=["lmp/art1"]),
            question_payload("q2", gold=["lmp/art2"]),
            question_payload("q3", gold=["lmp/art3"]),
        ],
    )
    pipeline = FakeRetrieval(
        {
            "q1": FakeEvidence(retrieved_ids=("lmp/art1",), pools={"dense": ("lmp/art1",)}),
            "q2": FakeEvidence(retrieved_ids=("lmp/art2",), pools={"dense": ("lmp/art2",)}),
            "q3": FakeEvidence(retrieved_ids=("lmp/art3",), pools={"dense": ("lmp/art3",)}),
        }
    )

    code = main(
        [
            "--mode",
            "retrieval",
            "--questions",
            str(questions),
            "--split",
            "dev",
            "--limit",
            "2",
            "--out",
            str(tmp_path / "run.json"),
            "--jsonl",
            str(tmp_path / "run.jsonl"),
        ],
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    linhas = (tmp_path / "run.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(linha)["qid"] for linha in linhas] == ["q1", "q2"]


def test_retrieval_jsonl_keeps_the_pool_untruncated(tmp_path: Path) -> None:
    """Achado A3: o pool gravado e evidencia; truncar em 50 na escrita e mentira."""

    questions = write_questions(
        tmp_path / "questions.jsonl",
        [question_payload("q1", gold=["lmp/art1"])],
    )
    filler = [f"lmp/art9/par{i}" for i in range(1, 61)]
    evidence = FakeEvidence(retrieved_ids=("lmp/art1",), pools={"dense": ("lmp/art1", *filler)})
    pipeline = FakeRetrieval({"q1": evidence})

    code = main(
        [
            "--mode",
            "retrieval",
            "--questions",
            str(questions),
            "--split",
            "dev",
            "--limit",
            "1",
            "--out",
            str(tmp_path / "run.json"),
            "--jsonl",
            str(tmp_path / "run.jsonl"),
        ],
        pipeline_factory=lambda _settings: pipeline,
        base_settings=settings_sem_env(),
    )

    assert code == 0
    linha = json.loads((tmp_path / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert len(linha["pool"]["dense"]) == 61


def test_select_cohort_filters_split_qids_and_limit(tmp_path: Path) -> None:
    path = write_questions(
        tmp_path / "questions.jsonl",
        [
            question_payload("d1", split="dev"),
            question_payload("d2", split="dev"),
            question_payload("d3", split="dev"),
            question_payload("t1", split="test"),
        ],
    )
    questions = load_questions(path)

    assert [item.id for item in select_cohort(questions, split="dev")] == [
        "d1",
        "d2",
        "d3",
    ]
    assert [item.id for item in select_cohort(questions, split="dev", limit=2)] == [
        "d1",
        "d2",
    ]
    assert [item.id for item in select_cohort(questions, split="dev", qids=["d2"])] == ["d2"]
    assert len(select_cohort(questions, split="all")) == 4


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
