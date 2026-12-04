"""Tests for the G3.1 ceiling audit (scripts/ceiling_audit.py).

Host protocol: no tmp_path (ACL denies listdir); every case writes under
.agwork/e31/ceiling/<case>/ with mkdir(parents=True, exist_ok=True).
The audit is read-only and offline: versioned questions + oracle, optional
replay sidecar.  No network, LLM, Postgres or Qdrant.

RED at the previous HEAD: scripts.ceiling_audit does not exist, so this
module fails at collection.  After G3.1 it proves three things:

1. the arithmetic ceiling comes from the gold geometry (precision@5 with gold
   1/2/3 is the textbook case, even though it is not a gate);
2. citation_precision is a diagnostic whose ceiling is the measured oracle
   arm (0.900), so the 0.95 key is inalcancavel without failing the CLI;
3. mutation: if the metric goes back into the gate set,
   --fail-on-unsatisfiable exits 1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import ceiling_audit
from src.eval import run as eval_run

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / ".agwork" / "e31" / "ceiling"
QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
ORACLE = ROOT / "data" / "eval" / "benchmark_production.json"
SIDECAR = ROOT / "data" / "eval" / "runs" / "e20-real-40.jsonl"

REPLAY_CITATION_PRECISION = 0.2704081632653061
REPLAY_P95_MS = 123264.7685999982


def case_dir(name: str) -> Path:
    path = WORK / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def build(**overrides: Any) -> ceiling_audit.Audit:
    params: dict[str, Any] = {"questions_path": QUESTIONS}
    params.update(overrides)
    return ceiling_audit.build_audit(**params)


def test_precision_at_5_ceiling_matches_the_150_gold_geometry() -> None:
    """O teto de precision@5 e aritmetico; nao e gate, mas o calculo e testado."""

    assert ceiling_audit.precision_at_k_ceiling([1, 2, 3], 5) == pytest.approx(0.4)

    audit = build()

    assert audit.n_questions == 150
    assert audit.n_answerable == 110
    assert audit.gold_sizes == {1: 33, 2: 55, 3: 22}
    assert audit.precision_at_5_ceiling == pytest.approx(0.38)
    assert "precision_at_5" not in eval_run.DEFAULT_THRESHOLDS


def test_citation_precision_verdict_comes_from_the_versioned_oracle() -> None:
    """O teto de citation_precision e o medido no oraculo versionado, nao 1,0."""

    assert ORACLE.is_file(), "o oraculo versionado sumiu: a auditoria perdeu a prova"

    audit = build(sidecar_path=SIDECAR)
    row = audit.row("citation_precision")

    assert audit.oracle_present is True
    assert audit.oracle_questions == 20
    assert row.gate is False
    assert row.role == "diagnostico"
    assert row.threshold == pytest.approx(0.95)
    assert row.ceiling == pytest.approx(0.9)
    assert row.ceiling_kind == "medido"
    assert row.verdict == "inalcancavel"
    assert "diagnostico" in row.note
    assert "exit code" in row.note
    assert audit.unsatisfiable_gates == []

    oracle = build().row("citation_precision")
    assert oracle.reference_oracle == pytest.approx(0.9)
    if SIDECAR.is_file():
        assert oracle.reference_replay == pytest.approx(REPLAY_CITATION_PRECISION)


def test_default_audit_has_no_unsatisfiable_gate_and_latency_is_typed() -> None:
    audit = build(sidecar_path=SIDECAR)
    gates = [row for row in audit.rows if row.gate]

    assert [row.metric for row in gates] == [
        "recall_at_10",
        "recall_per_question",
        "mrr_at_10",
        "ndcg_at_10",
        "gold_citation_share",
        "groundedness",
        "citation_groundedness",
        "abstention_accuracy",
        "emergency_routing",
        "latency_p95_ms",
    ]
    assert all(row.verdict != "inalcancavel" for row in gates)
    assert audit.unsatisfiable_gates == []
    assert audit.ok is True

    latency = audit.row("latency_p95_ms")
    assert latency.ceiling is None
    assert latency.ceiling_kind == "indisponivel"
    assert latency.verdict == "nao_mensuravel"
    assert latency.reason == "latencia_depende_do_ambiente"


def test_text_says_when_a_gate_could_not_be_checked() -> None:
    """O "OK" nao pode ser lido como "todo gate foi verificado".

    A latencia p95 e um gate sem teto calculavel pelo dataset: a linha de OK tem
    de dizer quantos gates ficaram de fora da verificacao, senao um dataset vazio
    (9/10 nao mensuravel) imprime OK e parece aprovado.
    """

    texto = ceiling_audit.render_text(build(sidecar_path=SIDECAR))

    assert "OK: nenhum gate com teto calculavel abaixo do limiar" in texto
    assert "1 gate(s) sem teto calculavel nao entram nesta verificacao" in texto
    assert "latency_p95_ms" in texto


def test_missing_oracle_is_nao_mensuravel_with_a_typed_reason() -> None:
    audit = build(oracle_path=case_dir("oracle-missing") / "absent.json")
    row = audit.row("citation_precision")

    assert row.ceiling is None
    assert row.ceiling_kind == "indisponivel"
    assert row.verdict == "nao_mensuravel"
    assert row.reason == "oraculo_ausente"
    assert audit.unsatisfiable_gates == []


def test_cli_writes_json_and_markdown_and_exits_zero() -> None:
    case = case_dir("cli-default")
    json_path = case / "audit.json"
    markdown_path = case / "audit.md"

    code = ceiling_audit.main(
        [
            "--questions",
            str(QUESTIONS),
            "--sidecar",
            str(SIDECAR),
            "--json",
            str(json_path),
            "--markdown",
            str(markdown_path),
            "--fail-on-unsatisfiable",
        ]
    )

    assert code == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["schema"] == "eval/ceiling-audit/v1"
    assert payload["ok"] is True
    assert payload["unsatisfiable_gates"] == []
    rows = {row["metric"]: row for row in payload["rows"]}
    assert rows["citation_precision"]["verdict"] == "inalcancavel"
    assert rows["citation_precision"]["gate"] is False

    markdown = markdown_path.read_text(encoding="utf-8")
    assert "citation_precision" in markdown
    assert "diagnostico" in markdown
    assert "inalcancavel" in markdown


def test_reintroducing_citation_precision_as_gate_fails_the_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutacao: sem DIAGNOSTIC_ONLY_METRICS, cp volta a ser gate e derruba o CLI."""

    monkeypatch.setattr(eval_run, "DIAGNOSTIC_ONLY_METRICS", frozenset())

    report_only = ceiling_audit.main(["--questions", str(QUESTIONS), "--sidecar", str(SIDECAR)])
    assert report_only == 0

    code = ceiling_audit.main(
        [
            "--questions",
            str(QUESTIONS),
            "--sidecar",
            str(SIDECAR),
            "--fail-on-unsatisfiable",
        ]
    )
    assert code == 1

    audit = build(sidecar_path=SIDECAR)
    row = audit.row("citation_precision")
    assert row.gate is True
    assert row.role == "gate"
    assert row.verdict == "inalcancavel"
    assert audit.unsatisfiable_gates == ["citation_precision"]


@pytest.mark.skipif(not SIDECAR.is_file(), reason="sidecar do replay nao versionado")
def test_replay_reference_matches_the_published_replay_report() -> None:
    """O agregado do sidecar tem de reproduzir os numeros publicados (35/40)."""

    audit = build(sidecar_path=SIDECAR)

    assert audit.sidecar_present is True
    assert audit.sidecar_records == 40
    assert audit.row("citation_precision").reference_replay == pytest.approx(
        REPLAY_CITATION_PRECISION
    )
    assert audit.row("recall_at_10").reference_replay == pytest.approx(0.7904761904761906)
    assert audit.row("gold_citation_share").reference_replay == pytest.approx(0.6619047619047619)
    assert audit.row("groundedness").reference_replay == pytest.approx(0.8571428571428571)
    assert audit.row("citation_groundedness").reference_replay == pytest.approx(1.0)
    assert audit.row("abstention_accuracy").reference_replay == pytest.approx(0.868421052631579)
    assert audit.row("emergency_routing").reference_replay == pytest.approx(1.0)
    assert audit.row("latency_p95_ms").reference_replay == pytest.approx(REPLAY_P95_MS)
