"""RED tests for the per-question record (item 1.2, §3.1 and §3.3 of the plan).

Stage 1 of the RED: the module ``src/eval/records.py`` does not exist yet, so the
whole file fails at collection with
``ModuleNotFoundError: No module named 'src.eval.records'``.
Stage 2: after ``src/eval/records.py`` exists but before ``run.py`` is wired, the
``run_eval``/``main`` tests fail with ``TypeError: run_eval() got an unexpected
keyword argument 'jsonl_path'`` (and ``main`` with ``SystemExit: 2``).

Host protocol: pytest ``tmp_path`` is unusable on this host (ACL denies listdir:
``PermissionError: [WinError 5]``), so every test writes under
``.agwork/1.2/<case>/`` with an explicit ``mkdir(parents=True, exist_ok=True)``
and only unlinks its own files (never ``rmtree``). Every read/write passes
``encoding="utf-8"``; the default on Windows is cp1252 and corrupts accents.

The guards G1–G5 replicate the contract of ``tests/unit/test_eval_run.py``, which
cannot run on this host (15 of its 16 tests die in the ``tmp_path`` fixture).
They are green before and after the change and only become visible once the
module imports (i.e. in stage 2).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from src.eval.records import QuestionRecord, gold_ranks, read_records
from src.eval.run import EvalReport, PipelineResult, main, run_eval

WORK = Path(__file__).resolve().parents[2] / ".agwork" / "1.2"
QUESTIONS = Path(__file__).resolve().parents[2] / "data" / "eval" / "questions.jsonl"

RUN_ID = "run-fixo-red"
PRAZO_GOLD: tuple[str, str] = ("lmp/art16-a", "cp/art103/par-unico")

# A2: todo registro carrega exatamente estes campos (Anexo A do plano).
REQUIRED_FIELDS = frozenset(
    {
        "schema",
        "run_id",
        "qid",
        "categoria",
        "dificuldade",
        "split",
        "gold",
        "espera_abstencao",
        "espera_emergencia",
        "respondivel",
        "retrieved",
        "gold_ranks",
        "metricas",
        "latency_ms",
        "geracao",
        "trace",
        "judge",
    }
)

Pipeline = Callable[[Mapping[str, Any]], PipelineResult | Mapping[str, Any]]


# ---------------------------------------------------------------- host helpers


def workdir(case: str) -> Path:
    """Diretório explícito do caso (nunca ``tmp_path`` neste host)."""

    path = WORK / case
    path.mkdir(parents=True, exist_ok=True)
    return path


def question(
    qid: str,
    *,
    categoria: str = "prazo",
    device_ids: Sequence[str] = (),
    dificuldade: str = "alta",
    split: str = "test",
) -> dict[str, Any]:
    """Pergunta sintética no formato que ``run_eval`` aceita (EvalQuestion)."""

    return {
        "id": qid,
        "pergunta": f"pergunta sintética {qid}",
        "device_ids": list(device_ids),
        "categoria": categoria,
        "data_fato": None,
        "resposta_esperada": f"resposta esperada {qid}",
        "fonte": "fixture sintética de test_eval_records",
        "dificuldade": dificuldade,
        "split": split,
    }


def synthetic_dataset() -> list[dict[str, Any]]:
    """3 perguntas: uma respondível, uma de emergência e uma fora do corpus."""

    return [
        question("q001", device_ids=PRAZO_GOLD),
        question("q011", categoria="emergencia"),
        question("q016", categoria="fora_do_corpus", dificuldade="baixa"),
    ]


def perfect_pipeline(payload: Mapping[str, Any]) -> PipelineResult:
    """Mesmo pipeline de ``tests/unit/test_eval_run.py`` (base das guardas G1–G5)."""

    if payload["categoria"] == "emergencia":
        return PipelineResult(answer="bloco de emergência", latency_ms=100.0, emergency=True)
    if payload["categoria"] == "fora_do_corpus":
        return PipelineResult(answer="abstenção segura", latency_ms=100.0, abstained=True)
    ids = list(payload["device_ids"])
    return PipelineResult(
        retrieved_ids=ids,
        answer="resposta fundamentada",
        latency_ms=100.0,
        citations=ids,
        claims_supported=[True],
    )


def abstaining_pipeline(payload: Mapping[str, Any]) -> PipelineResult:
    return PipelineResult(answer="não sei", latency_ms=50.0, abstained=True)


def run_with_sidecar(
    payloads: Sequence[Mapping[str, Any]],
    pipeline: Pipeline,
    case: str,
) -> tuple[EvalReport, list[QuestionRecord], Path]:
    """Roda o harness com ``jsonl_path`` e devolve (relatório, registros, caminho)."""

    work = workdir(case)
    out = work / "last_run.json"
    jsonl = work / "records.jsonl"
    for stale in (out, jsonl):
        stale.unlink(missing_ok=True)
    report = run_eval(
        payloads,
        pipeline=pipeline,
        out_path=out,
        run_id=RUN_ID,
        jsonl_path=jsonl,
    )
    return report, read_records(jsonl), jsonl


def json_lines(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def write_raw(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def record_payload(**overrides: Any) -> dict[str, Any]:
    """Registro v1 completo como dicionário (Anexo A), para testar ``read_records``."""

    g1 = PRAZO_GOLD[0]
    payload: dict[str, Any] = {
        "schema": "eval/question/v1",
        "run_id": RUN_ID,
        "qid": "q001",
        "categoria": "prazo",
        "dificuldade": "alta",
        "split": "test",
        "gold": [g1],
        "espera_abstencao": False,
        "espera_emergencia": False,
        "respondivel": True,
        "retrieved": [g1, "lmp/art18"],
        "gold_ranks": {g1: 1},
        "metricas": {
            "recall_at_10": 1.0,
            "article_recall_at_10": 1.0,
            "recall_per_question": 1.0,
            "mrr_at_10": 1.0,
            "ndcg_at_10": 1.0,
            "citation_precision": 1.0,
            "citation_coverage": 1.0,
            "groundedness": 1.0,
        },
        "latency_ms": 100.0,
        "geracao": {
            "answer": "Em regra, sim.",
            "citacoes": [g1],
            "claims": 1,
            "claims_supported": [True],
            "abstencao": False,
            "emergencia": False,
        },
        "trace": None,
        "judge": None,
    }
    payload.update(overrides)
    return payload


def trace_payload(gold_id: str) -> dict[str, Any]:
    """Trace no formato de §6/Anexo A (pool denso e FTS por fonte)."""

    return {
        "index": {
            "collection": "devices_qdrant_dense_current",
            "points": 4959,
            "corpus_fingerprint": "sha256:fixture",
            "embedding": "qwen3-embedding-8b",
        },
        "prompt_version": "v3",
        "model": "deepseek-v4.1-flash-1017",
        "expansion": {"rules": ["prazo"], "variants": 4},
        "retrieval": {
            "pool_dense": 50,
            "pool_fts": 50,
            "fused": 50,
            "after_cap": 12,
            "top_k": 10,
            "pool": {"dense": [gold_id, "lmp/art18"], "fts": ["lmp/art5"]},
            "pool_profile": "expanded",
        },
        "context": {"devices": 12, "tokens": 3400, "truncated": False},
        "latency_ms": {
            "expand": 120.0,
            "embed": 400.0,
            "search": 80.0,
            "fuse": 20.0,
            "generate": 18500.0,
            "verify": 900.0,
        },
    }


def shadow_out(case: str) -> Path:
    work = workdir(case)
    out = work / "last_run.json"
    out.unlink(missing_ok=True)
    return out


@pytest.fixture(scope="module")
def real_questions() -> list[dict[str, Any]]:
    """As 20 perguntas reais, como mapping (igual a ``test_eval_run.py``)."""

    return [
        json.loads(line)
        for line in QUESTIONS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ------------------------------------------------------------------- §3.1 T1–T2


def test_gold_ranks_are_one_based_and_none_when_absent() -> None:
    ranks = gold_ranks(["a", "b", "c"], {"a", "c", "z"})

    assert ranks == {"a": 1, "c": 3, "z": None}
    assert ranks["z"] is None  # ausente é None, nunca 0
    assert all(rank is None or rank >= 1 for rank in ranks.values())


def test_gold_ranks_uses_the_first_occurrence_only() -> None:
    assert gold_ranks(["x", "a", "a"], {"a"}) == {"a": 2}


# ------------------------------------------------------------------- §3.1 T3–T5


def test_record_has_the_documented_fields() -> None:
    g1, g2 = PRAZO_GOLD
    payloads = [question("q001", device_ids=(g1, g2))]

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        return PipelineResult(
            retrieved_ids=[g1, g2],
            answer="resposta fundamentada",
            latency_ms=100.0,
            citations=[g1, g2],
            claims_supported=[True, False],
        )

    _report, records, _jsonl = run_with_sidecar(payloads, pipeline, "records/t03_fields")

    assert len(records) == 1
    record = records[0]

    # A2: identificação e contexto da pergunta.
    assert record.schema == "eval/question/v1"
    assert record.run_id == RUN_ID
    assert record.qid == "q001"
    assert record.categoria == "prazo"
    assert record.dificuldade == "alta"
    assert record.split == "test"
    assert record.gold == [g1, g2]
    assert record.espera_abstencao is False
    assert record.espera_emergencia is False
    assert record.respondivel is True

    # A2: recuperação, métricas e latência medidas pelo harness.
    assert record.retrieved == [g1, g2]
    assert record.gold_ranks == {g1: 1, g2: 2}
    assert record.metricas is not None
    assert record.metricas.recall_at_10 == pytest.approx(1.0)
    assert record.latency_ms == pytest.approx(100.0)

    # A2: geração (claims == len(claims_supported), como no Anexo A).
    assert record.geracao.answer == "resposta fundamentada"
    assert record.geracao.citacoes == [g1, g2]
    assert record.geracao.claims == 2
    assert record.geracao.claims_supported == [True, False]
    assert record.geracao.abstencao is False
    assert record.geracao.emergencia is False

    # Não há trace nem juiz nesta fixture: null explícito, nunca inventado.
    assert record.trace is None
    assert record.judge is None


def test_metrics_match_the_harness_per_question() -> None:
    g1, g2 = PRAZO_GOLD
    # Desvio consciente do plano (§3.1 T4): o texto diz "citação só de g1", mas
    # citation_precision() de src/eval/metrics.py conta citações suportadas sobre
    # citações únicas e daria 1.0 nesse caso. Para obter o 0.5 que o plano pede — e
    # continuar idêntico ao harness, que é a asserção central — o fixture cita g1 e
    # mais uma citação não suportada.
    fabricated = "lmp/art999"
    payloads = [question("q001", device_ids=(g1, g2))]

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        return PipelineResult(
            retrieved_ids=[g1, g2],
            answer="resposta com citação fabricada",
            latency_ms=100.0,
            citations=[g1, fabricated],
            claims_supported=[True],
        )

    _report, records, _jsonl = run_with_sidecar(payloads, pipeline, "records/t04_metrics")

    metricas = records[0].metricas
    assert metricas is not None
    values = metricas.model_dump()
    expected = {
        "recall_at_10": 1.0,
        "article_recall_at_10": 1.0,
        "recall_per_question": 1.0,
        "mrr_at_10": 1.0,
        "ndcg_at_10": 1.0,
        "citation_precision": 0.5,
        "citation_coverage": 0.5,
        "groundedness": 1.0,
    }
    assert set(values) == set(expected)  # as 8 métricas do harness, nem mais nem menos
    for name, value in expected.items():
        assert values[name] == pytest.approx(value), name


def test_non_answerable_rows_have_null_metrics() -> None:
    payloads = [
        question("q011", categoria="emergencia"),
        question("q016", categoria="fora_do_corpus", dificuldade="baixa"),
    ]

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        if payload["categoria"] == "emergencia":
            return PipelineResult(answer="190/180", latency_ms=50.0, emergency=True)
        return PipelineResult(answer="abstenção segura", latency_ms=50.0, abstained=True)

    _report, records, jsonl = run_with_sidecar(payloads, pipeline, "records/t05_null_metrics")

    assert [record.qid for record in records] == ["q011", "q016"]
    for record in records:
        assert record.respondivel is False
        # None, não os 0.0 que o agregado usa por convenção de média.
        assert record.metricas is None

    emergency = records[0]
    assert emergency.espera_emergencia is True
    assert emergency.espera_abstencao is False
    external = records[1]
    assert external.espera_abstencao is True
    assert external.espera_emergencia is False

    for line in json_lines(jsonl):
        assert line["metricas"] is None


# ------------------------------------------------------------------- §3.1 T6–T9


def test_one_line_per_question_even_with_multiline_answer() -> None:
    g1, g2 = PRAZO_GOLD
    payloads = [
        question("q001", device_ids=(g1,)),
        question("q002", device_ids=(g2,)),
        question("q003", device_ids=(g1, g2)),
    ]
    answers = {
        "q001": "linha 1\nlinha 2",
        "q002": "primeira\nsegunda\nterceira",
        "q003": "sem quebra de linha",
    }

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        ids = list(payload["device_ids"])
        return PipelineResult(
            retrieved_ids=ids,
            answer=answers[payload["id"]],
            latency_ms=100.0,
            citations=ids,
            claims_supported=[True],
        )

    _report, records, jsonl = run_with_sidecar(payloads, pipeline, "records/t06_multiline")

    raw_lines = [line for line in jsonl.read_text(encoding="utf-8").splitlines() if line]
    assert len(raw_lines) == 3  # uma linha física por pergunta, apesar da quebra na resposta
    parsed = [json.loads(line) for line in raw_lines]
    assert [item["qid"] for item in parsed] == ["q001", "q002", "q003"]
    assert [item["geracao"]["answer"] for item in parsed] == [
        answers["q001"],
        answers["q002"],
        answers["q003"],
    ]

    assert [record.qid for record in records] == ["q001", "q002", "q003"]
    assert [record.geracao.answer for record in records] == [
        answers["q001"],
        answers["q002"],
        answers["q003"],
    ]


def test_jsonl_is_utf8_lf_only() -> None:
    g1 = PRAZO_GOLD[0]
    accent = "Ação, audiência e citação: ç ã õ é í ú"
    payloads = [question("q001", device_ids=(g1,))]

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        return PipelineResult(
            retrieved_ids=[g1],
            answer=accent,
            latency_ms=100.0,
            citations=[g1],
            claims_supported=[True],
        )

    _report, _records, jsonl = run_with_sidecar(payloads, pipeline, "records/t07_utf8_lf")

    raw = jsonl.read_bytes()
    assert b"\r" not in raw  # LF puro: nada de CRLF no Windows
    text = raw.decode("utf-8")  # decodifica como UTF-8, não como cp1252
    assert accent in text  # ensure_ascii=False (§5.1): o acento vai literal no arquivo
    assert json.loads(text.splitlines()[0])["geracao"]["answer"] == accent


def test_missing_trace_is_serialized_as_null_and_never_invented() -> None:
    g1 = PRAZO_GOLD[0]
    payloads = [question("q001", device_ids=(g1,))]

    def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
        # Sem trace: é o caminho que o pipeline real ainda tem (DEP-2).
        return PipelineResult(
            retrieved_ids=[g1],
            answer="resposta sem trace",
            latency_ms=100.0,
            citations=[g1],
            claims_supported=[True],
        )

    _report, records, jsonl = run_with_sidecar(payloads, pipeline, "records/t08_missing_trace")

    text = jsonl.read_text(encoding="utf-8")
    assert records[0].trace is None
    assert '"trace": null' in text or '"trace":null' in text

    line = json.loads(text.splitlines()[0])
    assert line["trace"] is None
    assert REQUIRED_FIELDS <= set(line)
    for forbidden in ("pool", "expansion", "context"):
        assert forbidden not in text  # nada de pool/expansão/contexto fabricados


def test_trace_from_mapping_pipeline_is_preserved() -> None:
    g1 = PRAZO_GOLD[0]
    payloads = [question("q001", device_ids=(g1,))]

    def pipeline(payload: Mapping[str, Any]) -> dict[str, Any]:
        # Pipeline devolve mapping: é o único caminho de trace suportado hoje (DEP-2).
        return {
            "retrieved_ids": [g1],
            "answer": "resposta com trace",
            "latency_ms": 100.0,
            "citations": [g1],
            "claims_supported": [True],
            "trace": trace_payload(g1),
        }

    report, records, _jsonl = run_with_sidecar(payloads, pipeline, "records/t09_trace_mapping")

    record = records[0]
    assert record.trace is not None
    assert record.trace.retrieval is not None
    assert record.trace.retrieval.pool is not None
    assert record.trace.retrieval.pool["dense"][0] == g1
    assert record.trace.retrieval.pool["fts"] == ["lmp/art5"]
    assert record.trace.retrieval.pool_profile == "expanded"
    assert record.trace.retrieval.pool_dense == 50
    assert record.trace.prompt_version == "v3"
    assert record.trace.model == "deepseek-v4.1-flash-1017"
    assert record.trace.expansion is not None
    assert record.trace.expansion.rules == ["prazo"]
    assert record.trace.latency_ms is not None
    assert record.trace.latency_ms.generate == pytest.approx(18500.0)

    # Trace é evidência, não métrica: o agregado não muda.
    out = shadow_out("records/t09_trace_mapping_baseline")
    baseline = run_eval(payloads, pipeline=pipeline, out_path=out, run_id=RUN_ID)
    assert report.model_dump(mode="json") == baseline.model_dump(mode="json")


# ------------------------------------------------------------------ §3.1 T10–T13


def test_aggregate_report_is_unchanged_when_jsonl_is_requested() -> None:
    work = workdir("records/t10_aggregate_unchanged")
    out_plain = work / "last_run_sem_jsonl.json"
    out_jsonl = work / "last_run_com_jsonl.json"
    jsonl = work / "records.jsonl"
    for stale in (out_plain, out_jsonl, jsonl):
        stale.unlink(missing_ok=True)

    payloads = synthetic_dataset()
    plain = run_eval(payloads, pipeline=perfect_pipeline, out_path=out_plain, run_id=RUN_ID)
    with_jsonl = run_eval(
        payloads,
        pipeline=perfect_pipeline,
        out_path=out_jsonl,
        run_id=RUN_ID,
        jsonl_path=jsonl,
    )

    assert with_jsonl.model_dump(mode="json") == plain.model_dump(mode="json")
    assert json.loads(out_jsonl.read_text(encoding="utf-8")) == json.loads(
        out_plain.read_text(encoding="utf-8")
    )
    assert len(json_lines(jsonl)) == len(payloads)


def test_default_writes_only_the_aggregate() -> None:
    work = workdir("records/t11_default_only_aggregate")
    out = work / "last_run.json"
    out.unlink(missing_ok=True)
    for stale in work.glob("*.jsonl"):  # diretório exclusivo deste caso
        stale.unlink(missing_ok=True)

    run_eval(synthetic_dataset(), pipeline=perfect_pipeline, out_path=out, run_id=RUN_ID)

    assert out.exists()
    assert sorted(path.name for path in work.iterdir()) == ["last_run.json"]


def test_negative_and_non_finite_latency_are_rejected() -> None:
    g1 = PRAZO_GOLD[0]
    work = workdir("records/t12_latency")
    out = work / "last_run.json"
    jsonl = work / "records.jsonl"
    for stale in (out, jsonl):
        stale.unlink(missing_ok=True)
    payloads = [question("q001", device_ids=(g1,))]

    def with_latency(value: float) -> Pipeline:
        def pipeline(payload: Mapping[str, Any]) -> PipelineResult:
            return PipelineResult(
                retrieved_ids=[g1],
                answer="resposta",
                latency_ms=value,
                citations=[g1],
                claims_supported=[True],
            )

        return pipeline

    # -1 viola ge=0; nan e inf violam math.isfinite (§5.1): NaN contamina p50/p95.
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError) as excinfo:
            run_eval(
                payloads,
                pipeline=with_latency(bad),
                out_path=out,
                run_id=RUN_ID,
                jsonl_path=jsonl,
            )
        assert "q001" in str(excinfo.value)


def test_invalid_trace_shape_fails_fast_with_qid() -> None:
    g1 = PRAZO_GOLD[0]
    work = workdir("records/t13_invalid_trace")
    out = work / "last_run.json"
    jsonl = work / "records.jsonl"
    for stale in (out, jsonl):
        stale.unlink(missing_ok=True)
    payloads = [question("q001", device_ids=(g1,))]

    def pipeline(payload: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "retrieved_ids": [g1],
            "answer": "resposta com trace inválido",
            "latency_ms": 100.0,
            "citations": [g1],
            "claims_supported": [True],
            "trace": {"retrieval": "dense"},
        }

    with pytest.raises(ValueError) as excinfo:
        run_eval(payloads, pipeline=pipeline, out_path=out, run_id=RUN_ID, jsonl_path=jsonl)

    message = str(excinfo.value)
    assert "q001" in message
    assert "trace" in message.lower()


# ----------------------------------------------------------------- §3.1 T14–T17


def test_read_records_reports_line_number_for_invalid_json() -> None:
    work = workdir("records/t14_invalid_json")
    path = write_raw(
        work / "broken.jsonl",
        json.dumps(record_payload(), ensure_ascii=False),
        "{oops}",
    )

    with pytest.raises(ValueError) as excinfo:
        read_records(path)

    assert ":2:" in str(excinfo.value)


def test_read_records_rejects_missing_required_field() -> None:
    work = workdir("records/t15_missing_field")
    payload = record_payload()
    payload.pop("qid")
    path = write_raw(work / "missing_qid.jsonl", json.dumps(payload, ensure_ascii=False))

    with pytest.raises(ValueError) as excinfo:
        read_records(path)

    message = str(excinfo.value)
    assert ":1:" in message
    assert "qid" in message


def test_read_records_rejects_unknown_schema() -> None:
    work = workdir("records/t16_unknown_schema")
    path = write_raw(
        work / "other_contract.jsonl",
        json.dumps(record_payload(schema="eval/question/v0"), ensure_ascii=False),
    )

    with pytest.raises(ValueError) as excinfo:
        read_records(path)

    message = str(excinfo.value).lower()
    # Impede ler o registro de outro contrato como se fosse este.
    assert "schema" in message or "eval/question/v0" in message


def test_cli_jsonl_writes_the_sidecar() -> None:
    work = workdir("records/t17_cli_jsonl")
    source = work / "questions_cli.jsonl"
    out_with = work / "last_run_com_jsonl.json"
    out_without = work / "last_run_sem_jsonl.json"
    jsonl = work / "cli_records.jsonl"
    for stale in (source, out_with, out_without, jsonl):
        stale.unlink(missing_ok=True)

    payloads = synthetic_dataset()
    source.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in payloads) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    code = main(
        ["--questions", str(source), "--out", str(out_with), "--jsonl", str(jsonl)],
        pipeline_factory=lambda: perfect_pipeline,
    )

    assert code == 0
    raw_lines = [line for line in jsonl.read_text(encoding="utf-8").splitlines() if line]
    assert len(raw_lines) == 3
    assert [json.loads(line)["qid"] for line in raw_lines] == ["q001", "q011", "q016"]
    assert len(read_records(jsonl)) == 3

    code_without = main(
        ["--questions", str(source), "--out", str(out_without)],
        pipeline_factory=lambda: perfect_pipeline,
    )

    assert code_without == 0
    with_flag = json.loads(out_with.read_text(encoding="utf-8"))
    without_flag = json.loads(out_without.read_text(encoding="utf-8"))
    # run_id é timestamp e a CLI não aceita --run-id: é o único campo que pode divergir.
    with_flag.pop("run_id")
    without_flag.pop("run_id")
    assert with_flag == without_flag
    assert with_flag["n_questions"] == 3
    assert with_flag["passed"] is True


# ------------------------------------------- §3.3 guardas G1–G5 (verdes, não RED)


def test_shadow_aggregate_report_contract(real_questions: list[dict[str, Any]]) -> None:
    out = shadow_out("records/g1_shadow_aggregate")

    report = run_eval(real_questions, pipeline=perfect_pipeline, out_path=out, run_id=RUN_ID)

    assert report.n_questions == 20
    assert report.recall_at_10 == pytest.approx(1.0)
    assert report.article_recall_at_10 == pytest.approx(1.0)
    assert report.recall_per_question == pytest.approx(1.0)
    assert report.mrr_at_10 == pytest.approx(1.0)
    assert report.ndcg_at_10 == pytest.approx(1.0)
    assert report.citation_precision == pytest.approx(1.0)
    assert report.citation_coverage == pytest.approx(1.0)
    assert report.groundedness == pytest.approx(1.0)
    assert report.abstention_accuracy == pytest.approx(1.0)
    assert report.emergency_routing == pytest.approx(1.0)
    assert report.latency_p50_ms == pytest.approx(100.0)
    assert report.latency_p95_ms == pytest.approx(100.0)
    assert report.failures == []
    assert report.threshold_failures == []
    assert report.passed is True


def test_shadow_threshold_failure_message(real_questions: list[dict[str, Any]]) -> None:
    out = shadow_out("records/g2_shadow_threshold")

    report = run_eval(
        real_questions,
        pipeline=perfect_pipeline,
        thresholds={"recall_at_10": 1.01},
        out_path=out,
        run_id=RUN_ID,
    )

    assert report.passed is False
    assert report.threshold_failures == ["recall_at_10=1.0000 < 1.0100"]


def test_shadow_by_category_counts(real_questions: list[dict[str, Any]]) -> None:
    out = shadow_out("records/g3_shadow_categories")

    report = run_eval(real_questions, pipeline=perfect_pipeline, out_path=out, run_id=RUN_ID)

    assert report.by_category["prazo"].count == 2
    assert report.by_category["prazo"].recall_at_10 == pytest.approx(1.0)
    assert report.by_category["prazo"].emergency_routing is None
    assert report.by_category["emergencia"].emergency_routing == pytest.approx(1.0)
    assert report.by_category["emergencia"].abstention_accuracy is None
    assert report.by_category["fora_do_corpus"].abstention_accuracy == pytest.approx(1.0)
    assert report.by_category["fora_do_corpus"].emergency_routing is None


def test_shadow_cli_exit_codes() -> None:
    work = workdir("records/g4_shadow_cli")
    out_ok = work / "last_run_ok.json"
    out_fail_under = work / "last_run_fail_under.json"
    for stale in (out_ok, out_fail_under):
        stale.unlink(missing_ok=True)

    def unavailable() -> Pipeline:
        raise RuntimeError("pipeline real de avalia")

    code_ok = main(
        ["--questions", str(QUESTIONS), "--out", str(out_ok)],
        pipeline_factory=lambda: perfect_pipeline,
    )
    code_fail_under = main(
        ["--questions", str(QUESTIONS), "--out", str(out_fail_under), "--fail-under", "1.01"],
        pipeline_factory=lambda: perfect_pipeline,
    )
    code_unavailable = main(
        ["--questions", str(QUESTIONS), "--out", str(out_ok)],
        pipeline_factory=unavailable,
    )

    assert (code_ok, code_fail_under, code_unavailable) == (0, 1, 2)


def test_shadow_failures_list(real_questions: list[dict[str, Any]]) -> None:
    out = shadow_out("records/g5_shadow_failures")

    report = run_eval(real_questions, pipeline=abstaining_pipeline, out_path=out, run_id=RUN_ID)

    assert "q001" in report.failures
    assert "q011" in report.failures
    assert report.emergency_routing == pytest.approx(0.0)
    assert report.abstention_accuracy < 1.0
    assert report.passed is False


# ----------------------------- §3.1 invariante respondivel x metricas (rodada 2)


def test_read_records_rejects_metrics_that_contradict_respondivel() -> None:
    """respondivel e metricas têm de concordar (F9 do avaliador independente)."""

    work = workdir("records/t18_invariante_metricas")
    answerable_without = write_raw(
        work / "answerable_sem_metricas.jsonl",
        json.dumps(record_payload(respondivel=True, metricas=None), ensure_ascii=False),
    )

    with pytest.raises(ValueError) as excinfo:
        read_records(answerable_without)

    message = str(excinfo.value)
    assert ":1:" in message
    assert "qid" in message
    assert "metricas" in message.lower()

    metricas = record_payload()["metricas"]
    non_answerable_with = write_raw(
        work / "nao_respondivel_com_metricas.jsonl",
        json.dumps(record_payload(respondivel=False, metricas=metricas), ensure_ascii=False),
    )

    with pytest.raises(ValueError) as excinfo:
        read_records(non_answerable_with)

    message = str(excinfo.value)
    assert ":1:" in message
    assert "qid" in message
    assert "metricas" in message.lower()
