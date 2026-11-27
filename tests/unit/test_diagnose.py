"""RED tests for scripts/diagnose.py (item 1.2, D1-D21 from plan section 3.2).

Stage 1 RED: scripts.diagnose does not exist yet, so this module fails at
collection with ModuleNotFoundError.  Every fixture is synthetic and built in
memory from the v1 record contract of plan Anexo A; files are written under
.agwork/1.2/diagnose/ and scripts.diagnose.main is called in-process (never a
subprocess: the sandbox may deny the stdio pipe and turn a real RED into a
false negative).

Host protocol: no pytest temporary directory (its ACL denies listdir on this
host), explicit UTF-8 on every read/write, and each test removes only its own
files before running.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.diagnose import main as diagnose_main
from src.eval.metrics import (
    article_recall_at_k,
    citation_coverage,
    citation_precision,
    groundedness,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.eval.run import run_eval

WORK = Path(__file__).resolve().parents[2] / ".agwork" / "1.2"
CONFIANCAS = {"alta", "media", "baixa", "nao_medido"}
ETAPAS = {"recuperacao", "geracao", "metrica", "operacao", "dados"}


def workdir(case: str) -> Path:
    path = WORK / case
    path.mkdir(parents=True, exist_ok=True)
    return path


def case_file(name: str) -> Path:
    """Return a per-case path under .agwork/1.2/diagnose, deleting stale copies."""

    path = workdir("diagnose") / name
    for stale in (path, path.with_suffix(".json"), path.with_suffix(".md")):
        stale.unlink(missing_ok=True)
    return path


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(record, ensure_ascii=False, allow_nan=False) for record in records]
    write_text(path, "".join(f"{line}\n" for line in lines))


def run_case(
    name: str,
    records: list[dict[str, Any]],
    *extra: str,
) -> tuple[Path, int, dict[str, Any], str]:
    """Write the fixture and call scripts.diagnose.main in-process."""

    jsonl = case_file(name)
    write_jsonl(jsonl, records)
    json_out = jsonl.with_suffix(".json")
    md_out = jsonl.with_suffix(".md")
    code = diagnose_main([str(jsonl), "--json", str(json_out), "--md", str(md_out), *extra])
    payload = json.loads(json_out.read_text(encoding="utf-8")) if json_out.exists() else {}
    markdown = md_out.read_text(encoding="utf-8") if md_out.exists() else ""
    return jsonl, code, payload, markdown


def golds(count: int, *, start: int) -> list[str]:
    return [f"lmp/art{start + index}" for index in range(count)]


def distractors(count: int, *, start: int) -> list[str]:
    return [f"lmp/art{start + index}" for index in range(count)]


def trace_pool(dense: list[str], fts: list[str] | None = None) -> dict[str, list[str]]:
    return {"dense": list(dense), "fts": list(dense if fts is None else fts)}


def trace(pool: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Trace payload shaped like plan Anexo A (only the pool is optional)."""

    retrieval: dict[str, Any] = {
        "pool_dense": 50,
        "pool_fts": 50,
        "fused": 50,
        "after_cap": 12,
        "top_k": 10,
        "pool_profile": "expanded",
    }
    if pool is not None:
        retrieval["pool"] = pool
    payload: dict[str, Any] = {
        "index": {
            "collection": "devices_qdrant_dense_current",
            "points": 4959,
            "corpus_fingerprint": "sha256:0000000000000000",
            "embedding": "qwen3-embedding-8b",
        },
        "prompt_version": "v3",
        "model": "deepseek-v4.1-flash-1017",
        "expansion": {"rules": ["prazo"], "variants": 4},
        "retrieval": retrieval,
        "context": {"devices": 10, "tokens": 3400, "truncated": False},
        "latency_ms": {
            "expand": 120.0,
            "embed": 400.0,
            "search": 80.0,
            "fuse": 20.0,
            "generate": 18500.0,
            "verify": 900.0,
        },
    }
    return payload


def metrics_for(
    gold: list[str],
    retrieved: list[str],
    citacoes: list[str],
    claims_supported: list[bool],
) -> dict[str, float]:
    """Same eight keys as the harness _question_metrics (plan section 5.1)."""

    return {
        "recall_at_10": recall_at_k(retrieved, gold, 10),
        "article_recall_at_10": article_recall_at_k(retrieved, gold, 10),
        "recall_per_question": recall_per_question(retrieved, gold, 10),
        "mrr_at_10": mrr_at_k(retrieved, gold, 10),
        "ndcg_at_10": ndcg_at_k(retrieved, gold, 10),
        "citation_precision": citation_precision(citacoes, retrieved, gold),
        "citation_coverage": citation_coverage(citacoes, gold),
        "groundedness": groundedness(claims_supported),
    }


def rec(qid: str, **over: Any) -> dict[str, Any]:
    """Return a complete v1 record (plan Anexo A), overriding only what a test needs."""

    categoria = str(over.pop("categoria", "prazo"))
    gold = list(over.pop("gold", []))
    retrieved = list(over.pop("retrieved", gold))
    citacoes = list(over.pop("citacoes", gold))
    claims_supported = list(over.pop("claims_supported", [True]))
    abstencao = bool(over.pop("abstencao", False))
    emergencia = bool(over.pop("emergencia", categoria == "emergencia"))
    espera_abstencao = bool(over.pop("espera_abstencao", categoria == "fora_do_corpus"))
    espera_emergencia = bool(over.pop("espera_emergencia", categoria == "emergencia"))
    respondivel = bool(
        over.pop("respondivel", bool(gold) and categoria not in {"emergencia", "fora_do_corpus"})
    )
    latency_ms = float(over.pop("latency_ms", 100.0))
    metricas: dict[str, float] | None = over.pop("metricas", None)
    if metricas is None and respondivel:
        metricas = metrics_for(gold, retrieved, citacoes, claims_supported)
    record: dict[str, Any] = {
        "schema": "eval/question/v1",
        "run_id": str(over.pop("run_id", "denso-test40-20261113")),
        "qid": qid,
        "categoria": categoria,
        "dificuldade": str(over.pop("dificuldade", "alta")),
        "split": str(over.pop("split", "test")),
        "gold": gold,
        "espera_abstencao": espera_abstencao,
        "espera_emergencia": espera_emergencia,
        "respondivel": respondivel,
        "retrieved": retrieved,
        "gold_ranks": {
            item: (retrieved.index(item) + 1 if item in retrieved else None) for item in gold
        },
        "metricas": metricas,
        "latency_ms": latency_ms,
        "geracao": {
            "answer": "resposta sintetica",
            "citacoes": citacoes,
            "claims": len(claims_supported),
            "claims_supported": claims_supported,
            "abstencao": abstencao,
            "emergencia": emergencia,
        },
        "trace": over.pop("trace", None),
        "judge": over.pop("judge", None),
    }
    if over:
        record.update(over)
    return record


def conclusions(payload: dict[str, Any], padrao: str) -> list[dict[str, Any]]:
    return [item for item in payload.get("conclusoes", []) if item.get("padrao") == padrao]


def only_conclusion(payload: dict[str, Any], padrao: str) -> dict[str, Any]:
    found = conclusions(payload, padrao)
    assert len(found) == 1, f"esperava exatamente uma conclusao {padrao}, veio: {found}"
    return found[0]


def evaluated(payload: dict[str, Any], padrao: str) -> list[dict[str, Any]]:
    return [item for item in payload.get("avaliadas", []) if item.get("padrao") == padrao]


def only_evaluated(payload: dict[str, Any], padrao: str) -> dict[str, Any]:
    found = evaluated(payload, padrao)
    assert len(found) == 1, f"esperava exatamente uma avaliacao {padrao}, veio: {found}"
    return found[0]


def suppressed(payload: dict[str, Any], padrao: str) -> list[dict[str, Any]]:
    return [item for item in payload.get("suprimidas", []) if item.get("padrao") == padrao]


def test_p1_selection_when_recall_is_low_and_pool_reaches_gold() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=100 + index)
        retrieved = distractors(10, start=1000 + index * 10)
        dense = retrieved + gold + distractors(39, start=5000 + index * 40)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=retrieved,
                citacoes=[],
                trace=trace(trace_pool(dense)),
            )
        )

    _, code, payload, _ = run_case("d1_p1_selecao.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "selecao"
    assert p1["etapa"] == "recuperacao"
    assert p1["confianca"] == "alta"
    assert p1["evidencia"]["n_efetivo"] == 12
    assert p1["evidencia"]["recall_at_10"] == pytest.approx(0.0)
    assert p1["evidencia"]["pool_recall_at_50"] == pytest.approx(1.0)
    assert only_evaluated(payload, "P1")["disparou"] is True


def test_p1_with_partial_pool_is_suppressed_and_declared() -> None:
    """Pool medido em 2/12 não sustenta "confiança alta": n e' o medido, não o total."""

    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=700 + index)
        retrieved = distractors(10, start=3000 + index * 10)
        tr = None
        if index < 2:
            dense = retrieved + gold + distractors(39, start=7000 + index * 40)
            tr = trace(trace_pool(dense))
        records.append(
            rec(f"q{index:03d}", gold=gold, retrieved=retrieved, citacoes=[], trace=tr)
        )

    _, code, payload, _ = run_case("d2b_p1_pool_parcial.jsonl", records)

    assert code == 0
    avaliada = only_evaluated(payload, "P1")
    assert avaliada["disparou"] is True
    assert avaliada["n_efetivo"] == 2
    assert avaliada["confianca"] == "suprimida"
    assert "P1" in {item["padrao"] for item in payload["suprimidas"]}
    campos = {item["campo"] for item in payload["nao_medido"]}
    assert "trace.retrieval.pool (parcial)" in campos


def test_p1_evidence_reports_partial_coverage() -> None:
    """Com 12/15 medidos o P1 conclui, mas a evidencia diz que o pool e' parcial."""

    records: list[dict[str, Any]] = []
    for index in range(15):
        gold = golds(1, start=900 + index)
        retrieved = distractors(10, start=3600 + index * 10)
        tr = None
        if index < 12:
            dense = retrieved + gold + distractors(39, start=7600 + index * 40)
            tr = trace(trace_pool(dense))
        records.append(
            rec(f"q{index:03d}", gold=gold, retrieved=retrieved, citacoes=[], trace=tr)
        )

    _, code, payload, _ = run_case("d2c_p1_pool_parcial_12_de_15.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "selecao"
    assert p1["evidencia"]["n_efetivo"] == 12
    assert p1["evidencia"]["n_respondiveis"] == 15
    assert p1["evidencia"]["parcial"] is True
    assert "trace.retrieval.pool (parcial)" in {
        item["campo"] for item in payload["nao_medido"]
    }


def test_p1_indexing_when_pool_misses_gold() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=200 + index)
        retrieved = distractors(10, start=2000 + index * 10)
        dense = distractors(50, start=6000 + index * 60)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=retrieved,
                citacoes=[],
                trace=trace(trace_pool(dense)),
            )
        )

    _, code, payload, _ = run_case("d2_p1_indexacao.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "indexacao"
    assert p1["etapa"] == "recuperacao"
    assert p1["evidencia"]["pool_recall_at_50"] == pytest.approx(0.0)
    assert p1["evidencia"]["n_efetivo"] == 12
    assert only_evaluated(payload, "P1")["disparou"] is True


def test_p1_not_fired_when_recall_meets_the_threshold() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=300 + index)
        records.append(rec(f"q{index:03d}", gold=gold, retrieved=gold, citacoes=gold))

    _, code, payload, _ = run_case("d3_p1_nao_dispara.jsonl", records)

    assert code == 0
    assert conclusions(payload, "P1") == []
    entry = only_evaluated(payload, "P1")
    assert entry["disparou"] is False
    assert entry["valor"] == pytest.approx(1.0)


def test_p1_without_pool_is_not_concluded() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=400 + index)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=distractors(10, start=3000 + index * 10),
                citacoes=[],
            )
        )

    _, code, payload, _ = run_case("d4_p1_sem_pool.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "indeterminado"
    assert p1["confianca"] == "nao_medido"
    assert p1["etapa"] == "recuperacao"
    assert p1["evidencia"]["pool_recall_at_50"] is None
    campos = {item.get("campo") for item in payload.get("nao_medido", [])}
    assert "trace.retrieval.pool" in campos
    assert all(
        item["confianca"] not in {"alta", "media", "baixa"} for item in conclusions(payload, "P1")
    )
    assert only_evaluated(payload, "P1")["valor"] == pytest.approx(0.0)


def test_p1_confidence_is_media_when_the_margin_is_between_half_and_two_se() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(2, start=500 + index * 2)
        retrieved = distractors(10, start=4000 + index * 10)
        pool_gold = gold if index < 11 else gold[:1]
        dense = distractors(48, start=6000 + index * 50) + pool_gold
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=retrieved,
                citacoes=[],
                trace=trace(trace_pool(dense)),
            )
        )

    _, code, payload, _ = run_case("d5_p1_confianca_media.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "selecao"
    assert p1["confianca"] == "media"
    assert p1["evidencia"]["pool_recall_at_50"] == pytest.approx(23 / 24, abs=1e-3)
    assert p1["evidencia"]["n_efetivo"] == 12


def test_p5_fires_only_below_the_margin() -> None:
    firing: list[dict[str, Any]] = []
    boundary: list[dict[str, Any]] = []
    for index in range(10):
        gold = golds(10, start=700 + index * 10)
        retrieved = gold[:9] + distractors(1, start=7000 + index)
        cited = gold[:8] if index < 9 else gold[:7]
        firing.append(rec(f"q{index:03d}", gold=gold, retrieved=retrieved, citacoes=cited))
        boundary.append(rec(f"q{index:03d}", gold=gold, retrieved=retrieved, citacoes=gold[:8]))

    _, code, payload, _ = run_case("d6_p5_dispara.jsonl", firing)

    assert code == 0
    p5 = only_conclusion(payload, "P5")
    assert p5["etapa"] == "geracao"
    assert p5["confianca"] == "baixa"
    assert p5["evidencia"]["recall_at_10"] == pytest.approx(0.9)
    assert p5["evidencia"]["citation_coverage"] == pytest.approx(0.79)
    assert p5["evidencia"]["linha_p5"] == pytest.approx(0.80)
    assert only_evaluated(payload, "P5")["disparou"] is True

    _, code, payload, _ = run_case("d6_p5_limite.jsonl", boundary)

    assert code == 0
    assert conclusions(payload, "P5") == []
    entry = only_evaluated(payload, "P5")
    assert entry["disparou"] is False
    assert entry["valor"] == pytest.approx(0.80)


def test_p7_fires_on_tautological_groundedness() -> None:
    ceiling: list[dict[str, Any]] = []
    zero: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=800 + index)
        ceiling.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=gold,
                citacoes=gold,
                claims_supported=[True, True],
            )
        )
        zero.append(
            rec(f"q{index:03d}", gold=gold, retrieved=gold, citacoes=gold, claims_supported=[])
        )

    _, code, payload, _ = run_case("d7_p7_teto.jsonl", ceiling)

    assert code == 0
    p7 = only_conclusion(payload, "P7")
    assert p7["variante"] == "teto_1"
    assert p7["etapa"] == "metrica"
    assert p7["evidencia"]["n_efetivo"] == 12

    _, code, payload, _ = run_case("d7_p7_zero.jsonl", zero)

    assert code == 0
    p7 = only_conclusion(payload, "P7")
    assert p7["variante"] == "zero_por_construcao"
    assert p7["etapa"] == "metrica"
    assert p7["evidencia"]["n_efetivo"] == 12


def test_p7_does_not_fire_on_mixed_groundedness() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=900 + index)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=gold,
                citacoes=gold,
                claims_supported=[True, False],
            )
        )

    _, code, payload, _ = run_case("d8_p7_misto.jsonl", records)

    assert code == 0
    assert conclusions(payload, "P7") == []
    entry = only_evaluated(payload, "P7")
    assert entry["disparou"] is False
    assert entry["valor"] == pytest.approx(0.5)


def test_p8_fires_on_defensive_abstention() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1000 + index)
        records.append(
            rec(
                f"ans{index:03d}",
                gold=gold,
                retrieved=gold,
                citacoes=gold,
                abstencao=index < 2,
            )
        )
    for index in range(10):
        records.append(
            rec(
                f"fora{index:03d}",
                categoria="fora_do_corpus",
                gold=[],
                retrieved=[],
                citacoes=[],
                abstencao=True,
                claims_supported=[],
            )
        )

    _, code, payload, _ = run_case("d9_p8_dispara.jsonl", records)

    assert code == 0
    p8 = only_conclusion(payload, "P8")
    assert p8["etapa"] == "geracao"
    assert p8["confianca"] == "media"
    matriz = p8["evidencia"]["matriz_2x2"]
    assert matriz["respondivel"]["absteve"] == 2
    assert matriz["respondivel"]["respondeu"] == 10
    assert matriz["fora"]["absteve"] == 10
    assert matriz["fora"]["respondeu"] == 0


def test_p8_does_not_fire_without_abstention_on_answerable() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1100 + index)
        records.append(rec(f"ans{index:03d}", gold=gold, retrieved=gold, citacoes=gold))
    for index in range(10):
        records.append(
            rec(
                f"fora{index:03d}",
                categoria="fora_do_corpus",
                gold=[],
                retrieved=[],
                citacoes=[],
                abstencao=True,
                claims_supported=[],
            )
        )

    _, code, payload, _ = run_case("d10_p8_nao_dispara.jsonl", records)

    assert code == 0
    assert conclusions(payload, "P8") == []
    entry = only_evaluated(payload, "P8")
    assert entry["disparou"] is False


def test_p12_fires_only_strictly_above_the_ceiling() -> None:
    slow: list[dict[str, Any]] = []
    at_ceiling: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1200 + index)
        slow.append(
            rec(f"q{index:03d}", gold=gold, retrieved=gold, citacoes=gold, latency_ms=20000.0)
        )
        at_ceiling.append(
            rec(f"q{index:03d}", gold=gold, retrieved=gold, citacoes=gold, latency_ms=8000.0)
        )

    _, code, payload, _ = run_case("d11_p12_dispara.jsonl", slow)

    assert code == 0
    p12 = only_conclusion(payload, "P12")
    assert p12["etapa"] == "operacao"
    assert p12["confianca"] == "alta"
    evidencia = p12["evidencia"]
    assert evidencia["p50"] == pytest.approx(20000.0)
    assert evidencia["p95"] == pytest.approx(20000.0)
    assert evidencia["limiar"] == pytest.approx(8000.0)
    assert evidencia["n_efetivo"] == 12
    ressalva = evidencia["ressalva"]
    assert isinstance(ressalva, str) and ressalva
    assert "concorrente" in ressalva.lower()
    assert "estima" in ressalva.lower()

    _, code, payload, _ = run_case("d11_p12_limite.jsonl", at_ceiling)

    assert code == 0
    assert conclusions(payload, "P12") == []
    entry = only_evaluated(payload, "P12")
    assert entry["disparou"] is False
    assert entry["valor"] == pytest.approx(8000.0)


def test_category_conclusion_is_suppressed_below_ten() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1300 + index)
        records.append(
            rec(f"prazo{index:03d}", categoria="prazo", gold=gold, retrieved=gold, citacoes=gold)
        )
    for index in range(6):
        gold = golds(1, start=1400 + index)
        records.append(
            rec(
                f"penal{index:03d}",
                categoria="acao_penal",
                gold=gold,
                retrieved=distractors(10, start=8000 + index * 10),
                citacoes=[],
            )
        )

    _, code, payload, _ = run_case("d12_p11_suprimida.jsonl", records)

    assert code == 0
    assert conclusions(payload, "P11") == []
    assert not any(
        item.get("evidencia", {}).get("categoria") == "acao_penal"
        for item in payload.get("conclusoes", [])
    )
    entries = [item for item in suppressed(payload, "P11") if item.get("categoria") == "acao_penal"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["n"] == 6
    motivo = entry["motivo"]
    assert "n=6" in motivo
    assert "< 10" in motivo
    assert "cl" in motivo.lower()
    assert "5" in motivo


def test_p11_fires_when_the_category_has_ten_or_more() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1500 + index)
        records.append(
            rec(
                f"penal{index:03d}",
                categoria="acao_penal",
                gold=gold,
                retrieved=distractors(10, start=8500 + index * 10),
                citacoes=[],
            )
        )
    for index in range(12):
        gold = golds(1, start=1600 + index)
        records.append(
            rec(f"prazo{index:03d}", categoria="prazo", gold=gold, retrieved=gold, citacoes=gold)
        )

    _, code, payload, _ = run_case("d13_p11_dispara.jsonl", records)

    assert code == 0
    p11 = only_conclusion(payload, "P11")
    assert p11["etapa"] == "recuperacao"
    evidencia = p11["evidencia"]
    assert evidencia["categoria"] == "acao_penal"
    assert evidencia["recall_categoria"] == pytest.approx(0.0)
    assert evidencia["recall_global"] == pytest.approx(0.5)
    assert evidencia["queda"] == pytest.approx(0.5)
    assert evidencia["n"] == 12
    assert evidencia["queda"] >= 0.15


def test_smoke_run_suppresses_every_overall_conclusion() -> None:
    records: list[dict[str, Any]] = []
    for index in range(5):
        gold = golds(1, start=1700 + index)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=distractors(10, start=9000 + index * 10),
                citacoes=[],
                claims_supported=[True, True],
                abstencao=index == 0,
                latency_ms=20000.0,
            )
        )

    _, code, payload, _ = run_case("d14_smoke.jsonl", records)

    assert code == 0
    assert payload["conclusoes"] == []
    for padrao in ("P1", "P5", "P7", "P8", "P12"):
        entries = suppressed(payload, padrao)
        assert entries, f"{padrao} sumiu de suprimidas"
        assert any(
            "n efetivo 5" in item.get("motivo", "") and "< 10" in item.get("motivo", "")
            for item in entries
        )


def test_conclusions_have_the_required_keys() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1800 + index)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=distractors(10, start=9500 + index * 10),
                citacoes=[],
                claims_supported=[True, True],
            )
        )

    _, code, payload, _ = run_case("d15_contrato.jsonl", records)

    assert code == 0
    assert payload["conclusoes"], "a fixture deveria produzir ao menos uma conclusao"
    for item in payload["conclusoes"]:
        assert {"padrao", "confianca", "etapa", "evidencia"} <= set(item)
        assert item["confianca"] in CONFIANCAS
        assert item["etapa"] in ETAPAS


def test_every_evaluated_rule_is_listed() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=1900 + index)
        retrieved = distractors(10, start=10000 + index * 10)
        dense = retrieved + gold + distractors(39, start=11000 + index * 40)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=retrieved,
                citacoes=[],
                trace=trace(trace_pool(dense)),
            )
        )

    _, code, payload, _ = run_case("d16_avaliadas.jsonl", records)

    assert code == 0
    for padrao in ("P1", "P5", "P7", "P8", "P12", "P11"):
        entries = evaluated(payload, padrao)
        assert entries, f"regra {padrao} nao aparece em avaliadas"
        for item in entries:
            assert isinstance(item["disparou"], bool)
            assert "limiar" in item


def test_p6_p3_is_not_concluded_without_judge() -> None:
    without_judge: list[dict[str, Any]] = []
    with_judge: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(5, start=2000 + index * 5)
        if index < 9:
            retrieved = list(gold)
            cited = list(gold)
        else:
            retrieved = gold[:3]
            cited = gold[:2]
        without_judge.append(rec(f"q{index:03d}", gold=gold, retrieved=retrieved, citacoes=cited))
        with_judge.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=retrieved,
                citacoes=cited,
                judge={"answer_correctness": 0.4},
            )
        )

    _, code, payload, _ = run_case("d17_sem_juiz.jsonl", without_judge)

    assert code == 0
    p6 = only_conclusion(payload, "P6/P3")
    assert p6["confianca"] == "nao_medido"
    assert p6["etapa"] == "dados"
    assert all(item["confianca"] == "nao_medido" for item in conclusions(payload, "P6/P3"))

    _, code, payload, _ = run_case("d17_com_juiz.jsonl", with_judge)

    assert code == 0
    p6 = only_conclusion(payload, "P6/P3")
    assert p6["variante"] == "candidato"
    assert p6["confianca"] == "baixa"
    assert p6["etapa"] == "dados"
    assert p6["evidencia"]["desempate"] == "nao_medido (vigência/NLI)"


def test_markdown_never_shows_a_pool_number_without_pool() -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=2100 + index)
        records.append(
            rec(
                f"q{index:03d}",
                gold=gold,
                retrieved=distractors(10, start=12000 + index * 10),
                citacoes=[],
            )
        )

    _, code, payload, markdown = run_case("d18_sem_pool.jsonl", records)

    assert code == 0
    p1 = only_conclusion(payload, "P1")
    assert p1["variante"] == "indeterminado"
    assert p1["evidencia"]["pool_recall_at_50"] is None
    pool_recall = payload["funil"].get("pool_recall_at_50")
    if isinstance(pool_recall, dict):
        assert pool_recall.get("melhor_fonte") is None
    else:
        assert pool_recall is None
    pool_lines = [line for line in markdown.splitlines() if "pool" in line.lower()]
    assert pool_lines, "o relatorio Markdown precisa nomear o pool"
    assert any("não medido" in line.lower() for line in pool_lines)
    assert "R@50 do pool | 0" not in markdown


def test_invalid_line_aborts_and_skip_flag_reports_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    records: list[dict[str, Any]] = []
    for index in range(12):
        gold = golds(1, start=2200 + index)
        records.append(rec(f"q{index:03d}", gold=gold, retrieved=gold, citacoes=gold))

    jsonl = case_file("d19_invalido.jsonl")
    lines = [json.dumps(records[0], ensure_ascii=False)]
    lines.append("{oops}")
    lines.extend(json.dumps(record, ensure_ascii=False) for record in records[1:])
    write_text(jsonl, "".join(f"{line}\n" for line in lines))

    code = diagnose_main([str(jsonl)])
    captured = capsys.readouterr()
    assert code == 2
    assert ":2:" in captured.out + captured.err

    json_out = jsonl.with_suffix(".json")
    json_out.unlink(missing_ok=True)
    code = diagnose_main([str(jsonl), "--json", str(json_out), "--skip-invalid-lines"])

    assert code == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["n"]["linhas_ignoradas"] == 1


def test_empty_and_all_non_answerable_files() -> None:
    empty = case_file("d20_vazio.jsonl")
    write_text(empty, "")
    assert diagnose_main([str(empty)]) == 2

    records: list[dict[str, Any]] = []
    for index in range(2):
        records.append(
            rec(
                f"emerg{index:03d}",
                categoria="emergencia",
                gold=[],
                retrieved=[],
                citacoes=[],
                emergencia=True,
                claims_supported=[],
            )
        )
    for index in range(10):
        records.append(
            rec(
                f"fora{index:03d}",
                categoria="fora_do_corpus",
                gold=[],
                retrieved=[],
                citacoes=[],
                abstencao=True,
                claims_supported=[],
            )
        )

    _, code, payload, _ = run_case("d20_nao_respondiveis.jsonl", records)

    assert code == 0
    assert payload["n"]["respondiveis"] == 0
    funil = payload["funil"]
    for key in (
        "recall_at_1",
        "recall_at_5",
        "recall_at_10",
        "recall_at_20",
        "recall_at_50",
        "completo_at_10",
    ):
        assert funil[key] is None, f"{key} deveria ser null sem linha respondivel"
    assert payload["conclusoes"] == []
    for padrao in ("P1", "P5", "P7", "P8", "P12"):
        entries = suppressed(payload, padrao)
        assert entries, f"{padrao} sumiu de suprimidas"
        assert any("n efetivo 0" in item.get("motivo", "") for item in entries)


def test_consistencia_matches_the_aggregate_report() -> None:
    directory = workdir("diagnose")
    run_jsonl = directory / "d21_run.jsonl"
    mutated = directory / "d21_mutado.jsonl"
    report_path = directory / "d21_last_run.json"
    json_out = directory / "d21_diagnostico.json"
    for stale in (run_jsonl, mutated, report_path, json_out, json_out.with_suffix(".md")):
        stale.unlink(missing_ok=True)

    questions: list[dict[str, Any]] = []
    for index in range(12):
        questions.append(
            {
                "id": f"q{index:03d}",
                "pergunta": "pergunta sintetica",
                "device_ids": golds(1, start=2300 + index),
                "categoria": "prazo",
                "resposta_esperada": "resposta esperada",
                "fonte": "lmp",
                "dificuldade": "alta",
                "split": "test",
            }
        )

    def perfect_pipeline(question: dict[str, Any]) -> dict[str, Any]:
        ids = list(question["device_ids"])
        return {
            "retrieved_ids": ids,
            "answer": "resposta sintetica",
            "latency_ms": 100.0,
            "citations": ids,
            "abstained": False,
            "claims_supported": [True],
        }

    report = run_eval(
        questions,
        pipeline=perfect_pipeline,
        out_path=report_path,
        run_id="consistencia-1.2",
        jsonl_path=run_jsonl,
    )
    assert report.n_questions == 12

    code = diagnose_main([str(run_jsonl), "--json", str(json_out), "--report", str(report_path)])
    assert code == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["consistencia"]["ok"] is True
    assert payload["consistencia"]["divergencias"] == []

    lines = [
        json.loads(line)
        for line in run_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 12
    lines[0]["metricas"]["recall_at_10"] = 0.0
    write_jsonl(mutated, lines)

    json_out.unlink(missing_ok=True)
    code = diagnose_main([str(mutated), "--json", str(json_out), "--report", str(report_path)])
    assert code == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["consistencia"]["ok"] is False
    assert "recall_at_10" in json.dumps(payload["consistencia"], ensure_ascii=False)
