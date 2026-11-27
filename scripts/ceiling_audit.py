"""Audit whether each evaluation threshold is reachable on the dataset (G3.1).

A threshold that the dataset's own geometry forbids does not fail the system; it
fails the metric.  This offline script reports, for every threshold in
DEFAULT_THRESHOLDS:

- "teto": the arithmetic ceiling given the gold-set geometry, or the best
  measured reference when the dataset does not constrain the metric;
- "oraculo" / "replay": the measured reference values from the versioned oracle
  artifact and from the optional replay sidecar;
- "veredito": alcancavel | inalcancavel | nao_mensuravel, with a typed "motivo"
  whenever the ceiling cannot be computed.

citation_precision is diagnostic since G3.1: it keeps its name, value and
formula in the report, but it is excused from the gate.  Its ceiling is the
measured oracle arm (0.900), below the 0.950 key kept for comparability, so the
audit marks it inalcancavel without changing the exit code.  If the metric is
put back into the gate set (DIAGNOSTIC_ONLY_METRICS empty),
--fail-on-unsatisfiable exits 1.

Sources:

- data/eval/questions_150.jsonl (versioned): answerable questions and gold
  sizes;
- data/eval/benchmark_production.json (versioned): scenarios.gold is the oracle
  arm; the legacy arms container is accepted as a fallback;
- data/eval/runs/e20-real-40.jsonl (gitignored, optional): replay reference.
  When absent the audit reports the reference as not measured.

The verdict is about the dataset, not about the current pipeline: a measured
reference can be below a reachable threshold (that is a regression signal, not
a ceiling).  For citation_precision the ceiling is explicitly the best measured
generation arm, not the arithmetic 1.0: a generator that cited only gold devices
would reach 1.0, but the best available reference does not.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from src.eval import run as eval_run
from src.eval.metrics import latency_percentiles
from src.eval.records import QuestionRecord, RecordFileError, read_records
from src.eval.run import _is_answerable, _is_emergency, load_questions

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
DEFAULT_ORACLE = ROOT / "data" / "eval" / "benchmark_production.json"
DEFAULT_SIDECAR = ROOT / "data" / "eval" / "runs" / "e20-real-40.jsonl"
DEFAULT_ORACLE_SCENARIO = "gold"
K = 10
PRECISION_AT_5 = 5

# Thresholds where lower is better; everything else is "at least".
MAXIMUM_THRESHOLDS: frozenset[str] = frozenset({"latency_p95_ms"})
# Metrics whose ceiling is measured, not arithmetic.
MEASURED_CEILING_METRICS: frozenset[str] = frozenset({"citation_precision"})

Verdict = Literal["alcancavel", "inalcancavel", "nao_mensuravel"]
Direction = Literal["min", "max"]
CeilingKind = Literal["aritmetico", "medido", "indisponivel"]
Role = Literal["gate", "diagnostico"]


@dataclass(frozen=True)
class AuditRow:
    metric: str
    threshold: float
    direction: Direction
    gate: bool
    ceiling: float | None
    ceiling_kind: CeilingKind
    verdict: Verdict
    reason: str | None
    reference_oracle: float | None
    reference_replay: float | None
    note: str

    @property
    def role(self) -> Role:
        return "gate" if self.gate else "diagnostico"


@dataclass(frozen=True)
class Audit:
    questions_path: Path
    n_questions: int
    n_answerable: int
    gold_sizes: dict[int, int]
    precision_at_5_ceiling: float | None
    oracle_path: Path
    oracle_scenario: str
    oracle_questions: int | None
    oracle_present: bool
    oracle_reason: str | None
    sidecar_path: Path
    sidecar_present: bool
    sidecar_records: int
    sidecar_reason: str | None
    rows: tuple[AuditRow, ...]

    def row(self, metric: str) -> AuditRow:
        for item in self.rows:
            if item.metric == metric:
                return item
        raise KeyError(f"metrica ausente na auditoria: {metric}")

    @property
    def unsatisfiable_gates(self) -> list[str]:
        return [
            item.metric
            for item in self.rows
            if item.gate and item.verdict == "inalcancavel"
        ]

    @property
    def ok(self) -> bool:
        return not self.unsatisfiable_gates


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def precision_at_k_ceiling(gold_sizes: Sequence[int], k: int = PRECISION_AT_5) -> float | None:
    """Maximum mean precision@k given each question's gold-set size.

    precision@k = |top-k ∩ gold| / k, so a question with |gold| < k cannot score
    more than |gold| / k.  The mean of those maxima is the dataset ceiling.
    """

    if k <= 0:
        raise ValueError("k deve ser positivo")
    sizes = [size for size in gold_sizes if size > 0]
    if not sizes:
        return None
    return sum(min(size, k) / k for size in sizes) / len(sizes)


def recall_at_k_ceiling(gold_sizes: Sequence[int], k: int = K) -> float | None:
    """Maximum mean recall@k: min(|gold|, k) / |gold| for each question."""

    if k <= 0:
        raise ValueError("k deve ser positivo")
    sizes = [size for size in gold_sizes if size > 0]
    if not sizes:
        return None
    return sum(min(size, k) / size for size in sizes) / len(sizes)


def recall_per_question_ceiling(gold_sizes: Sequence[int], k: int = K) -> float | None:
    """Maximum mean recall_per_question: 1 when |gold| <= k, else 0."""

    if k <= 0:
        raise ValueError("k deve ser positivo")
    sizes = [size for size in gold_sizes if size > 0]
    if not sizes:
        return None
    return sum(1.0 if size <= k else 0.0 for size in sizes) / len(sizes)


def _load_oracle(path: Path) -> tuple[Mapping[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "oraculo_ausente"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: JSON do oraculo invalido: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError(f"{path}: oraculo deve ser um objeto JSON")
    return payload, None


def _oracle_scenario(
    payload: Mapping[str, Any], scenario: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    for container in ("scenarios", "arms"):
        block = payload.get(container)
        if not isinstance(block, Mapping):
            continue
        item = block.get(scenario)
        if isinstance(item, Mapping):
            return item, None
    return None, "cenario_gold_ausente"


def _numeric(payload: Mapping[str, Any], key: str) -> float | None:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _metric_value(payload: Mapping[str, Any], metric: str) -> float | None:
    if metric in {"gold_citation_share", "citation_coverage"}:
        value = _numeric(payload, "gold_citation_share")
        return value if value is not None else _numeric(payload, "citation_coverage")
    return _numeric(payload, metric)


def _answerable_metric(record: QuestionRecord, metric: str) -> float | None:
    metricas = record.metricas
    if metricas is None or not record.respondivel:
        return None
    value = getattr(metricas, metric, None)
    return None if value is None else float(value)


def _replay_values(records: Sequence[QuestionRecord]) -> dict[str, float | None]:
    values: dict[str, float | None] = {}
    for metric in (
        "recall_at_10",
        "recall_per_question",
        "mrr_at_10",
        "ndcg_at_10",
        "citation_precision",
        "groundedness",
        "citation_groundedness",
        "gold_citation_share",
    ):
        measured: list[float] = []
        for record in records:
            value = _answerable_metric(record, metric)
            if value is not None:
                measured.append(value)
        values[metric] = _mean(measured)

    if values["gold_citation_share"] is None:
        coverage = [
            float(record.metricas.citation_coverage)
            for record in records
            if record.respondivel and record.metricas is not None
        ]
        values["gold_citation_share"] = _mean(coverage)

    non_emergency = [record for record in records if not record.espera_emergencia]
    values["abstention_accuracy"] = (
        sum(
            1
            for record in non_emergency
            if record.geracao.abstencao == record.espera_abstencao
        )
        / len(non_emergency)
        if non_emergency
        else None
    )
    emergency = [record for record in records if record.espera_emergencia]
    values["emergency_routing"] = (
        sum(1 for record in emergency if record.geracao.emergencia) / len(emergency)
        if emergency
        else None
    )
    values["latency_p95_ms"] = (
        latency_percentiles([record.latency_ms for record in records])["p95"]
        if records
        else None
    )
    return values


def _dataset_ceiling(
    metric: str,
    *,
    gold_sizes: Sequence[int],
    n_answerable: int,
    n_non_emergency: int,
    n_emergency: int,
) -> tuple[float | None, str | None]:
    if metric == "recall_at_10":
        if not n_answerable:
            return None, "sem_perguntas_respondiveis"
        return recall_at_k_ceiling(gold_sizes, K), None
    if metric == "recall_per_question":
        if not n_answerable:
            return None, "sem_perguntas_respondiveis"
        return recall_per_question_ceiling(gold_sizes, K), None
    if metric in {
        "mrr_at_10",
        "ndcg_at_10",
        "gold_citation_share",
        "citation_coverage",
        "groundedness",
        "citation_groundedness",
    }:
        if not n_answerable:
            return None, "sem_perguntas_respondiveis"
        return 1.0, None
    if metric == "abstention_accuracy":
        if not n_non_emergency:
            return None, "sem_casos_de_abstencao"
        return 1.0, None
    if metric == "emergency_routing":
        if not n_emergency:
            return None, "sem_casos_de_emergencia"
        return 1.0, None
    if metric == "latency_p95_ms":
        return None, "latencia_depende_do_ambiente"
    if metric == "precision_at_5":
        if not n_answerable:
            return None, "sem_perguntas_respondiveis"
        return precision_at_k_ceiling(gold_sizes, PRECISION_AT_5), None
    return None, "metrica_sem_regra_de_teto"


def _verdict(ceiling: float | None, threshold: float, direction: Direction) -> Verdict:
    if ceiling is None:
        return "nao_mensuravel"
    if direction == "max":
        return "inalcancavel" if ceiling > threshold else "alcancavel"
    return "inalcancavel" if ceiling < threshold else "alcancavel"


def _note(metric: str, *, gate: bool, reason: str | None) -> str:
    if metric == "citation_precision":
        if gate:
            base = "gate (mutacao): derruba o exit code"
        elif reason is None:
            base = "diagnostico: teto medido no oraculo; nao entra no gate nem no exit code"
        else:
            base = "diagnostico: nao entra no gate nem no exit code"
        return base if reason is None else f"{base}; motivo={reason}"
    if reason is not None:
        return f"motivo={reason}"
    return ""


def build_audit(
    *,
    questions_path: str | Path = DEFAULT_QUESTIONS,
    sidecar_path: str | Path = DEFAULT_SIDECAR,
    oracle_path: str | Path = DEFAULT_ORACLE,
    oracle_scenario: str = DEFAULT_ORACLE_SCENARIO,
    thresholds: Mapping[str, float] | None = None,
    diagnostic_metrics: Collection[str] | None = None,
) -> Audit:
    questions = load_questions(questions_path)
    if not questions:
        raise ValueError(f"{questions_path}: nenhuma pergunta")

    active_thresholds = dict(
        eval_run.DEFAULT_THRESHOLDS if thresholds is None else thresholds
    )
    diagnostics = frozenset(
        eval_run.DIAGNOSTIC_ONLY_METRICS
        if diagnostic_metrics is None
        else diagnostic_metrics
    )

    answerable = [question for question in questions if _is_answerable(question)]
    gold_sizes = [len(question.device_ids) for question in answerable]
    n_non_emergency = sum(1 for question in questions if not _is_emergency(question))
    n_emergency = sum(1 for question in questions if _is_emergency(question))

    oracle_file = Path(oracle_path)
    oracle_payload, oracle_reason = _load_oracle(oracle_file)
    scenario_values: Mapping[str, Any] | None = None
    if oracle_payload is not None:
        scenario_values, scenario_reason = _oracle_scenario(oracle_payload, oracle_scenario)
        if scenario_values is None:
            oracle_reason = scenario_reason
    oracle_present = scenario_values is not None
    oracle_questions = (
        oracle_payload.get("questions")
        if oracle_payload is not None
        and isinstance(oracle_payload.get("questions"), int)
        else None
    )

    measured_ceilings: dict[str, tuple[float | None, str | None]] = {}
    if "citation_precision" in active_thresholds:
        if scenario_values is None:
            measured_ceilings["citation_precision"] = (
                None,
                oracle_reason or "oraculo_ausente",
            )
        else:
            measured = _numeric(scenario_values, "citation_precision")
            measured_ceilings["citation_precision"] = (
                (measured, None)
                if measured is not None
                else (None, "valor_do_oraculo_invalido")
            )

    oracle_values = (
        {metric: _metric_value(scenario_values, metric) for metric in active_thresholds}
        if scenario_values is not None
        else {}
    )

    sidecar_file = Path(sidecar_path)
    sidecar_present = sidecar_file.is_file()
    records: list[QuestionRecord] = []
    if sidecar_present:
        try:
            records = read_records(sidecar_file)
        except (OSError, RecordFileError) as exc:
            raise ValueError(f"{sidecar_file}: sidecar invalido: {exc}") from exc
    replay_values = _replay_values(records) if sidecar_present else {}

    rows: list[AuditRow] = []
    for metric, limit in active_thresholds.items():
        gate = metric not in diagnostics
        direction: Direction = "max" if metric in MAXIMUM_THRESHOLDS else "min"
        if metric in MEASURED_CEILING_METRICS:
            ceiling, reason = measured_ceilings.get(
                metric, (None, "metrica_sem_regra_de_teto")
            )
            ceiling_kind: CeilingKind = (
                "medido" if ceiling is not None else "indisponivel"
            )
        else:
            ceiling, reason = _dataset_ceiling(
                metric,
                gold_sizes=gold_sizes,
                n_answerable=len(answerable),
                n_non_emergency=n_non_emergency,
                n_emergency=n_emergency,
            )
            ceiling_kind = "aritmetico" if ceiling is not None else "indisponivel"
        rows.append(
            AuditRow(
                metric=metric,
                threshold=float(limit),
                direction=direction,
                gate=gate,
                ceiling=ceiling,
                ceiling_kind=ceiling_kind,
                verdict=_verdict(ceiling, float(limit), direction),
                reason=reason,
                reference_oracle=oracle_values.get(metric),
                reference_replay=replay_values.get(metric),
                note=_note(metric, gate=gate, reason=reason),
            )
        )

    counts = Counter(gold_sizes)
    return Audit(
        questions_path=Path(questions_path),
        n_questions=len(questions),
        n_answerable=len(answerable),
        gold_sizes=dict(sorted(counts.items())),
        precision_at_5_ceiling=precision_at_k_ceiling(gold_sizes, PRECISION_AT_5),
        oracle_path=oracle_file,
        oracle_scenario=oracle_scenario,
        oracle_questions=oracle_questions,
        oracle_present=oracle_present,
        oracle_reason=oracle_reason,
        sidecar_path=sidecar_file,
        sidecar_present=sidecar_present,
        sidecar_records=len(records),
        sidecar_reason=None if sidecar_present else "sidecar_ausente",
        rows=tuple(rows),
    )


def _format_number(value: float | None) -> str:
    return "n/d" if value is None else f"{value:.4f}"


def _geometry(gold_sizes: Mapping[int, int]) -> str:
    if not gold_sizes:
        return "sem perguntas respondiveis"
    return ", ".join(f"|ouro|={size}: {count}" for size, count in gold_sizes.items())


def _oracle_status(audit: Audit) -> str:
    questions = (
        f"; {audit.oracle_questions} perguntas"
        if audit.oracle_questions is not None
        else ""
    )
    base = f"oraculo: {audit.oracle_path} [{audit.oracle_scenario}{questions}]"
    if audit.oracle_present:
        return base
    return f"{base} (indisponivel: {audit.oracle_reason})"


def _sidecar_status(audit: Audit) -> str:
    base = f"sidecar: {audit.sidecar_path} ({audit.sidecar_records} registros)"
    if audit.sidecar_present:
        return base
    return f"{base} (indisponivel: {audit.sidecar_reason})"


def render_text(audit: Audit) -> str:
    header = (
        f"{'metrica':<22} {'papel':<11} {'limiar':>9} {'teto':>7} "
        f"{'origem':<11} {'veredito':<14} {'oraculo':>8} {'replay':>8}  nota"
    )
    lines = [
        "Auditoria de tetos (G3.1)",
        f"perguntas: {audit.questions_path} "
        f"({audit.n_questions}; {audit.n_answerable} respondiveis)",
        f"gabarito: {_geometry(audit.gold_sizes)}; teto de precision@5 = "
        f"{_format_number(audit.precision_at_5_ceiling)} (fora de gate)",
        _oracle_status(audit),
        _sidecar_status(audit),
        "",
        header,
        "-" * len(header),
    ]
    for item in audit.rows:
        lines.append(
            f"{item.metric:<22} {item.role:<11} {item.threshold:>9.4f} "
            f"{_format_number(item.ceiling):>7} {item.ceiling_kind:<11} "
            f"{item.verdict:<14} {_format_number(item.reference_oracle):>8} "
            f"{_format_number(item.reference_replay):>8}  {item.note}"
        )

    gates = [item for item in audit.rows if item.gate]
    unsatisfiable = [
        item.metric for item in gates if item.verdict == "inalcancavel"
    ]
    unmeasured = [item for item in gates if item.verdict == "nao_mensuravel"]
    diagnostics = [item for item in audit.rows if not item.gate]
    diagnostic_unsatisfiable = [
        item.metric
        for item in diagnostics
        if item.verdict == "inalcancavel"
    ]
    lines.append("")
    lines.append(
        f"resumo: {len(gates)} gates; {len(unsatisfiable)} inalcancavel; "
        f"{len(unmeasured)} nao_mensuravel; {len(diagnostics)} diagnostico(s)."
    )
    if unsatisfiable:
        lines.append(
            "ALERTA: gate(s) com teto calculavel abaixo do limiar: "
            + ", ".join(unsatisfiable)
        )
    else:
        # "OK" must not be read as "every gate was checked": a gate without a
        # computable ceiling (latency, empty cohort) is unverified, not reachable.
        pending = (
            f" ({len(unmeasured)} gate(s) sem teto calculavel nao entram nesta "
            "verificacao)"
            if unmeasured
            else ""
        )
        lines.append(
            f"OK: nenhum gate com teto calculavel abaixo do limiar{pending}."
        )
    if diagnostic_unsatisfiable:
        lines.append(
            "diagnostico fora do gate (nao muda o exit code): "
            + ", ".join(diagnostic_unsatisfiable)
        )
    if unmeasured:
        lines.append(
            "nao mensuravel: "
            + ", ".join(f"{item.metric}={item.reason}" for item in unmeasured)
        )
    return "\n".join(lines)


def render_markdown(audit: Audit) -> str:
    lines = [
        "# Auditoria de tetos (G3.1)",
        "",
        f"- perguntas: {audit.questions_path} "
        f"({audit.n_questions}; {audit.n_answerable} respondiveis)",
        f"- gabarito: {_geometry(audit.gold_sizes)}; teto de precision@5 = "
        f"{_format_number(audit.precision_at_5_ceiling)} (fora de gate)",
        f"- {_oracle_status(audit)}",
        f"- {_sidecar_status(audit)}",
        "",
        "| metrica | papel | limiar | teto | origem | veredito | oraculo | replay | nota |",
        "| --- | --- | ---: | ---: | --- | --- | ---: | ---: | --- |",
    ]
    for item in audit.rows:
        note = item.note.replace("|", "\\|")
        lines.append(
            f"| {item.metric} | {item.role} | {_format_number(item.threshold)} | "
            f"{_format_number(item.ceiling)} | {item.ceiling_kind} | {item.verdict} | "
            f"{_format_number(item.reference_oracle)} | "
            f"{_format_number(item.reference_replay)} | {note} |"
        )
    lines.append("")
    if audit.unsatisfiable_gates:
        lines.append(
            "**FALHA:** gate(s) com teto calculavel abaixo do limiar: "
            + ", ".join(audit.unsatisfiable_gates)
            + "."
        )
    else:
        lines.append("**OK:** nenhum gate com teto calculavel abaixo do limiar.")
    return "\n".join(lines)


def audit_payload(audit: Audit) -> dict[str, Any]:
    return {
        "schema": "eval/ceiling-audit/v1",
        "questions": {
            "path": str(audit.questions_path),
            "n_questions": audit.n_questions,
            "n_answerable": audit.n_answerable,
            "gold_sizes": {str(size): count for size, count in audit.gold_sizes.items()},
            "precision_at_5_ceiling": audit.precision_at_5_ceiling,
        },
        "oracle": {
            "path": str(audit.oracle_path),
            "scenario": audit.oracle_scenario,
            "questions": audit.oracle_questions,
            "present": audit.oracle_present,
            "reason": audit.oracle_reason,
        },
        "sidecar": {
            "path": str(audit.sidecar_path),
            "present": audit.sidecar_present,
            "records": audit.sidecar_records,
            "reason": audit.sidecar_reason,
        },
        "rows": [
            {
                "metric": item.metric,
                "role": item.role,
                "gate": item.gate,
                "threshold": item.threshold,
                "direction": item.direction,
                "ceiling": item.ceiling,
                "ceiling_kind": item.ceiling_kind,
                "verdict": item.verdict,
                "reason": item.reason,
                "oracle": item.reference_oracle,
                "replay": item.reference_replay,
                "note": item.note,
            }
            for item in audit.rows
        ],
        "unsatisfiable_gates": audit.unsatisfiable_gates,
        "ok": audit.ok,
    }


def _write_text(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def main(
    argv: Sequence[str] | None = None,
    *,
    thresholds: Mapping[str, float] | None = None,
    diagnostic_metrics: Collection[str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Audita os tetos dos limiares de avaliacao (G3.1)."
    )
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    parser.add_argument("--sidecar", default=str(DEFAULT_SIDECAR))
    parser.add_argument("--json", default=None, help="grava a auditoria em JSON")
    parser.add_argument("--markdown", default=None, help="grava a auditoria em Markdown")
    parser.add_argument(
        "--fail-on-unsatisfiable",
        action="store_true",
        help="retorna 1 se um gate tem teto calculavel abaixo do limiar",
    )
    args = parser.parse_args(argv)

    try:
        audit = build_audit(
            questions_path=args.questions,
            sidecar_path=args.sidecar,
            thresholds=thresholds,
            diagnostic_metrics=diagnostic_metrics,
        )
    except (OSError, ValueError) as exc:
        print(f"erro na auditoria de tetos: {exc}", file=sys.stderr)
        return 2

    print(render_text(audit))

    try:
        if args.json:
            _write_text(
                args.json,
                json.dumps(audit_payload(audit), ensure_ascii=False, indent=2) + "\n",
            )
        if args.markdown:
            _write_text(args.markdown, render_markdown(audit) + "\n")
    except OSError as exc:
        print(f"erro ao escrever a auditoria: {exc}", file=sys.stderr)
        return 2

    if args.fail_on_unsatisfiable and audit.unsatisfiable_gates:
        print(
            "FALHA: gate(s) com teto calculavel abaixo do limiar: "
            + ", ".join(audit.unsatisfiable_gates),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
