"""Per-run funnel diagnosis for the legal RAG harness (item 1.2).

Reads the per-question record file written by run_eval(jsonl_path=...) and
applies the decision rules of docs/reviews/diagnostico-cruzado-plano.md
section 5: P1 selection/indexing, P5, P6/P3, P7, P8, P11 and P12.

Honesty rules enforced here:

- a value that was not measured is null, never 0;
- recall@k with k beyond the retrieved depth is not measured (recall@50 of a
  top-10 run is not a number, it is the easiest false positive of all);
- a rule whose effective n is below --min-n goes to "suprimidas", never to
  "conclusoes", whether or not its condition fired;
- every evaluated rule appears in "avaliadas" with disparou true/false, so no
  rule can disappear silently.

Exit codes: 0 analysed, 2 invalid input, 3 --fail-on matched.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.eval.metrics import (  # noqa: E402
    abstention_accuracy,
    citation_groundedness,
    latency_percentiles,
    recall_at_k,
)
from src.eval.records import QuestionRecord, RecordMetrics, parse_record  # noqa: E402
from src.eval.run import DEFAULT_THRESHOLDS  # noqa: E402

SCHEMA = "diagnose/v1"
K_VALUES: tuple[int, ...] = (1, 5, 10, 20, 50)
K_AUTORITATIVO = 10

LATENCY_RESSALVA = "latência medida sob carga concorrente; auditoria §6: não estima produção"
POOL_MISSING = "sem trace.retrieval.pool: não é possível separar seleção de indexação"


@dataclass(frozen=True)
class Params:
    """Decision thresholds; all of them are echoed in the output."""

    top_k: int = 10
    recall_limiar: float = DEFAULT_THRESHOLDS["recall_at_10"]
    pool_ceiling: float = 0.90
    p5_margin: float = 0.10
    citation_limiar: float = 0.80  # documentado como gold_citation_share
    citation_groundedness_limiar: float = 1.0  # NOVO (E2.3)
    abstention_limiar: float = 0.80
    latency_limiar_ms: float = 8000.0
    min_n: int = 10
    queda_categoria: float = 0.15

    def as_dict(self) -> dict[str, float | int]:
        return {
            "top_k": self.top_k,
            "recall_limiar": self.recall_limiar,
            "pool_ceiling": self.pool_ceiling,
            "p5_margin": self.p5_margin,
            "citation_limiar": self.citation_limiar,
            "citation_groundedness_limiar": self.citation_groundedness_limiar,
            "abstention_limiar": self.abstention_limiar,
            "latency_limiar_ms": self.latency_limiar_ms,
            "min_n": self.min_n,
            "queda_categoria": self.queda_categoria,
        }


@dataclass
class Rule:
    """One evaluated decision rule; the single unit of the report."""

    padrao: str
    regra: str
    etapa: str
    valor: float | None
    limiar: float | None
    n_efetivo: int
    disparou: bool
    confianca_valor: float | None = None
    confianca_limiar: float | None = None
    absoluta: bool = False
    variante: str | None = None
    categoria: str | None = None
    evidencia: dict[str, Any] = field(default_factory=dict)


@dataclass
class PoolStats:
    """What trace.retrieval.pool allows (and does not allow) to claim."""

    n_efetivo: int = 0
    n_respondiveis: int = 0
    por_fonte: dict[str, float] = field(default_factory=dict)
    melhor_fonte: float | None = None
    contribuicao: dict[str, int] | None = None
    golds_ausentes: list[str] = field(default_factory=list)
    motivo: str | None = None

    @property
    def parcial(self) -> bool:
        """Pool medido em parte dos respondíveis: o recall do pool e' parcial."""

        return 0 < self.n_efetivo < self.n_respondiveis


@dataclass
class CitationStats:
    """Citation adherence (gold share) and grounding (cited subset of context)."""

    gold_share: float | None = None
    coverage: float | None = None
    groundedness: float | None = None
    origem: str | None = None  # "metricas" | "recalculado" | "misto"
    n_com_citacao: int = 0
    n_sem_citacao: int = 0
    fora: list[str] = field(default_factory=list)
    qids: list[str] = field(default_factory=list)


def _num(value: float | None) -> float | None:
    """Round only for output; every decision uses the full value."""

    return None if value is None else round(float(value), 4)


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _close(left: float, right: float, tolerance: float = 1e-9) -> bool:
    return abs(left - right) <= tolerance


def _metric_rows(records: Sequence[QuestionRecord]) -> list[RecordMetrics]:
    rows: list[RecordMetrics] = []
    for record in records:
        if record.metricas is not None:
            rows.append(record.metricas)
    return rows


def _gold_share(metric: RecordMetrics) -> float | None:
    """Nome novo quando medido; senão o nome histórico (mesma fórmula)."""

    if metric.gold_citation_share is not None:
        return metric.gold_citation_share
    return metric.citation_coverage


def _citation_groundedness(record: QuestionRecord) -> tuple[float | None, str]:
    """Valor medido, ou recalculado do próprio registro (D9), com origem declarada."""

    stored = None if record.metricas is None else record.metricas.citation_groundedness
    if stored is not None:
        return float(stored), "metricas"
    if not record.geracao.citacoes:
        return 1.0, "recalculado(vazio)"
    return citation_groundedness(record.geracao.citacoes, record.retrieved), "recalculado"


def _citation_stats(answerable: Sequence[QuestionRecord]) -> CitationStats:
    """Agrega aderência e lastro sobre as linhas respondíveis, uma vez por diagnose."""

    metrics = _metric_rows(answerable)
    gold_values = [value for metric in metrics if (value := _gold_share(metric)) is not None]
    coverage_values = [metric.citation_coverage for metric in metrics]
    pairs = [_citation_groundedness(record) for record in answerable]
    grounded_values = [value for value, _ in pairs if value is not None]
    if not answerable:
        origem: str | None = None
    elif all(item == "metricas" for _, item in pairs):
        origem = "metricas"
    elif all(item.startswith("recalculado") for _, item in pairs):
        origem = "recalculado"
    else:
        origem = "misto"

    stats = CitationStats(
        gold_share=_mean(gold_values),
        coverage=_mean(coverage_values),
        groundedness=_mean(grounded_values),
        origem=origem,
        n_com_citacao=sum(1 for record in answerable if record.geracao.citacoes),
        n_sem_citacao=sum(1 for record in answerable if not record.geracao.citacoes),
    )
    for record in answerable:
        context = set(record.retrieved)
        missing = [cited for cited in record.geracao.citacoes if cited not in context]
        if not missing:
            continue
        stats.qids.append(record.qid)
        stats.fora.extend(cited for cited in missing if cited not in stats.fora)
    return stats


def _pool_of(record: QuestionRecord) -> dict[str, list[str]] | None:
    if record.trace is None or record.trace.retrieval is None:
        return None
    return record.trace.retrieval.pool or None


def confidence(
    valor: float | None,
    limiar: float | None,
    n_efetivo: int,
    min_n: int,
    *,
    absoluta: bool = False,
) -> str:
    """Single confidence policy for every rule (section 5 of the plan).

    suprimida when n is below min_n (it takes precedence over everything,
    including a missing value), nao_medido when the value is absent, then the
    distance to the rule threshold measured in standard errors of the observed
    proportion.
    """

    if n_efetivo < min_n:
        return "suprimida"
    if valor is None or limiar is None:
        return "nao_medido"
    if absoluta:
        return "alta"
    p = min(max(float(valor), 0.0), 1.0)
    se = 0.0 if p in (0.0, 1.0) else math.sqrt(p * (1.0 - p) / n_efetivo)
    margem = abs(float(valor) - float(limiar))
    if margem >= 2 * se:
        return "alta"
    if margem >= 0.5 * se:
        return "media"
    return "baixa"


def _funnel(
    answerable: Sequence[QuestionRecord], params: Params
) -> tuple[dict[str, Any], dict[str, str]]:
    metrics = _metric_rows(answerable)
    total = len(answerable)
    funil: dict[str, Any] = {}
    nao_medido: dict[str, str] = {}

    for k in K_VALUES:
        key = f"recall_at_{k}"
        if k == K_AUTORITATIVO:
            # k=10 is the value the harness computed; recomputing it could
            # contradict the aggregate the diagnosis is checked against.
            value = _mean([metric.recall_at_10 for metric in metrics])
            if value is None:
                nao_medido[key] = "sem linha respondível com métricas"
        else:
            deep = [record for record in answerable if len(record.retrieved) >= k]
            if len(deep) < params.min_n:
                value = None
                nao_medido[key] = (
                    f"profundidade insuficiente: {total - len(deep)}/{total} "
                    f"linhas com retrieved < {k}"
                )
            else:
                value = _mean([recall_at_k(record.retrieved, record.gold, k) for record in deep])
        funil[key] = _num(value)

    completo = _mean([metric.recall_per_question for metric in metrics])
    funil["completo_at_10"] = _num(completo)
    if completo is None:
        nao_medido["completo_at_10"] = "sem linha respondível com métricas"

    funil["recall_at_k_nao_medido"] = nao_medido
    return funil, nao_medido


def _pool_stats(answerable: Sequence[QuestionRecord]) -> PoolStats:
    stats = PoolStats()
    if not answerable:
        stats.motivo = "sem linha respondível"
        return stats

    per_source: dict[str, list[float]] = {}
    contribution: dict[str, int] = {}
    seen: set[str] = set()
    golds: list[str] = []
    with_pool = 0

    for record in answerable:
        for gold in record.gold:
            if gold not in golds:
                golds.append(gold)
        pool = _pool_of(record)
        if not pool:
            continue
        with_pool += 1
        pool_top = {source: list(ids)[:50] for source, ids in pool.items()}
        hits = {source: set(ids) & set(record.gold) for source, ids in pool_top.items()}
        union: set[str] = set()
        for hit in hits.values():
            union |= hit
        seen |= union
        for source, ids in pool_top.items():
            per_source.setdefault(source, []).append(recall_at_k(ids, record.gold, 50))
        for source, hit in hits.items():
            # Golds this source finds and no other source does (the P15 probe).
            contribution[source] = contribution.get(source, 0) + len(hit - (union - hit))

    stats.n_efetivo = with_pool
    stats.n_respondiveis = len(answerable)
    if per_source:
        stats.por_fonte = {
            source: sum(values) / len(values) for source, values in per_source.items()
        }
        stats.melhor_fonte = max(stats.por_fonte.values())
        stats.contribuicao = dict(sorted(contribution.items()))
        stats.golds_ausentes = [gold for gold in golds if gold not in seen]
    else:
        stats.motivo = (
            f"trace.retrieval.pool ausente em {len(answerable)}/{len(answerable)} "
            "linhas respondíveis"
        )
    return stats


def _rules(
    records: Sequence[QuestionRecord],
    answerable: Sequence[QuestionRecord],
    funil: Mapping[str, Any],
    pool: PoolStats,
    params: Params,
    citacao: CitationStats,
) -> list[Rule]:
    metrics = _metric_rows(answerable)
    n_answerable = len(answerable)
    recall = funil.get(f"recall_at_{params.top_k}")
    coverage = citacao.gold_share
    grounded_value = citacao.groundedness
    ground = _mean([metric.groundedness for metric in metrics])
    rules: list[Rule] = []

    # ---------------------------------------------------------------- P1 (5.1/5.2)
    # O recall do pool e' medido so nos registros que TEM pool: com cobertura
    # parcial, o n do P1 tem de ser esse, nunca o total de respondiveis (senao
    # 2/12 medidos vira "confianca alta" sobre 12).
    n_p1 = pool.n_efetivo if pool.n_efetivo > 0 else n_answerable
    p1_evidence: dict[str, Any] = {
        f"recall_at_{params.top_k}": _num(recall),
        "limiar_recall": params.recall_limiar,
        "pool_recall_at_50": _num(pool.melhor_fonte),
        "n_efetivo": n_p1,
        "n_respondiveis": n_answerable,
        "parcial": pool.parcial,
    }
    p1_variant: str | None = None
    p1_confianca_valor: float | None = None
    p1_disparou = recall is not None and recall < params.recall_limiar
    if p1_disparou and pool.melhor_fonte is None:
        p1_variant = "indeterminado"
        p1_evidence["motivo"] = POOL_MISSING
    elif p1_disparou:
        p1_confianca_valor = pool.melhor_fonte
        if pool.melhor_fonte is not None and pool.melhor_fonte >= params.pool_ceiling:
            p1_variant = "selecao"
        else:
            p1_variant = "indexacao"
            p1_evidence["golds_ausentes_no_pool"] = pool.golds_ausentes
    rules.append(
        Rule(
            padrao="P1",
            regra="5.1/5.2",
            etapa="recuperacao",
            valor=recall,
            limiar=params.recall_limiar,
            n_efetivo=n_p1,
            disparou=p1_disparou,
            confianca_valor=p1_confianca_valor,
            confianca_limiar=params.pool_ceiling,
            variante=p1_variant,
            evidencia=p1_evidence,
        )
    )

    # ------------------------------------------------------------------------ P5 (5.3)
    linha_p5 = recall - params.p5_margin if recall is not None else None
    p5_disparou = (
        recall is not None
        and coverage is not None
        and linha_p5 is not None
        and recall >= params.recall_limiar
        and coverage < linha_p5
    )
    p5_variante = (
        "lastro_quebrado"
        if p5_disparou
        and grounded_value is not None
        and grounded_value < params.citation_groundedness_limiar - 1e-12
        else None
    )
    exemplos = [
        record.qid
        for record in answerable
        if (set(record.retrieved[: params.top_k]) & set(record.gold))
        and not (set(record.retrieved[: params.top_k]) & set(record.gold))
        <= set(record.geracao.citacoes)
    ]
    rules.append(
        Rule(
            padrao="P5",
            regra="5.3",
            etapa="geracao",
            valor=coverage,
            limiar=linha_p5,
            n_efetivo=n_answerable,
            disparou=p5_disparou,
            confianca_valor=coverage,
            confianca_limiar=linha_p5,
            variante=p5_variante,
            evidencia={
                f"recall_at_{params.top_k}": _num(recall),
                "citation_coverage": _num(citacao.coverage),
                "gold_citation_share": _num(coverage),
                "citation_groundedness": _num(grounded_value),
                "n_com_citacao": citacao.n_com_citacao,
                "origem": citacao.origem,
                "linha_p5": _num(linha_p5),
                "margem_p5": params.p5_margin,
                "exemplos": exemplos[:10],
                "n_efetivo": n_answerable,
            },
        )
    )

    # -------------------------------------------------------------------- P6/P3 (5.4)
    judges = [
        float(record.judge.answer_correctness)
        for record in answerable
        if record.judge is not None and record.judge.answer_correctness is not None
    ]
    correctness = _mean(judges)
    p6_disparou = coverage is not None and coverage >= params.citation_limiar
    p6_variant: str | None = None
    p6_confianca_valor: float | None = None
    p6_evidence: dict[str, Any] = {
        "citation_coverage": _num(citacao.coverage),
        "gold_citation_share": _num(coverage),
        "citation_groundedness": _num(grounded_value),
        "n_com_citacao": citacao.n_com_citacao,
        "origem": citacao.origem,
        "limiar_citation": params.citation_limiar,
        "judge_answer_correctness": _num(correctness),
        "n_efetivo": n_answerable,
    }
    if grounded_value is not None and (
        grounded_value < params.citation_groundedness_limiar - 1e-12
    ):
        # Sem lastro, citar nao e premissa valida: a conclusao muda de natureza.
        p6_variant = "cita_fora_do_contexto"
        p6_confianca_valor = grounded_value
    elif p6_disparou and correctness is not None and correctness >= 0.5:
        # The coverage is high and the answer is right: nothing to conclude.
        p6_disparou = False
    elif p6_disparou and correctness is None:
        p6_variant = "indeterminado"
        p6_evidence["motivo"] = "sem judge.answer_correctness"
    elif p6_disparou:
        p6_variant = "candidato"
        p6_confianca_valor = coverage
        p6_evidence["desempate"] = "nao_medido (vigência/NLI)"
    rules.append(
        Rule(
            padrao="P6/P3",
            regra="5.4",
            etapa="dados",
            valor=coverage,
            limiar=params.citation_limiar,
            n_efetivo=n_answerable,
            disparou=p6_disparou,
            confianca_valor=p6_confianca_valor,
            confianca_limiar=params.citation_limiar,
            variante=p6_variant,
            evidencia=p6_evidence,
        )
    )

    # ------------------------------------------------------------- P3-lastro (5.3/5.4)
    # Regra própria: P5 só avalia com recall >= limiar e P6/P3 só com
    # gold share >= 0.80; sem esta regra uma violação de lastro num run de
    # cobertura baixa desapareceria.
    p3_lastro_disparou = (
        grounded_value is not None and grounded_value < params.citation_groundedness_limiar - 1e-12
    )
    rules.append(
        Rule(
            padrao="P3-lastro",
            regra="5.3/5.4 (lastro)",
            etapa="metrica",
            valor=grounded_value,
            limiar=params.citation_groundedness_limiar,
            n_efetivo=citacao.n_com_citacao,
            disparou=p3_lastro_disparou,
            confianca_valor=grounded_value,
            confianca_limiar=params.citation_groundedness_limiar,
            absoluta=True,
            variante="cita_fora_do_contexto" if p3_lastro_disparou else None,
            evidencia={
                "citation_groundedness": _num(grounded_value),
                "limiar": params.citation_groundedness_limiar,
                "n_com_citacao": citacao.n_com_citacao,
                "n_sem_citacao": citacao.n_sem_citacao,
                "citacoes_fora_do_contexto": citacao.fora[:10],
                "qids_com_citacao_fora": citacao.qids[:10],
                "origem": citacao.origem,
                "nota": (
                    "lastro medido contra retrieved_ids; contra o contexto renderizado: nao_medido"
                ),
            },
        )
    )

    # ------------------------------------------------------------------------ P7 (5.5)
    p7_variant: str | None = None
    if ground is not None and abs(ground) <= 1e-12:
        p7_variant = "zero_por_construcao"
    elif ground is not None and abs(ground - 1.0) <= 1e-12:
        p7_variant = "teto_1"
    rules.append(
        Rule(
            padrao="P7",
            regra="5.5",
            etapa="metrica",
            valor=ground,
            limiar=1.0,
            n_efetivo=n_answerable,
            disparou=p7_variant is not None,
            confianca_valor=ground,
            confianca_limiar=1.0,
            variante=p7_variant,
            evidencia={
                "groundedness": _num(ground),
                "variante": p7_variant,
                "n_efetivo": n_answerable,
            },
        )
    )

    # ------------------------------------------------------------------------ P8 (P8)
    abst_answerable = sum(1 for record in answerable if record.geracao.abstencao)
    taxa_abstencao = abst_answerable / n_answerable if n_answerable else None
    non_emergency = [record for record in records if not record.espera_emergencia]
    accuracy = (
        abstention_accuracy(
            [record.geracao.abstencao for record in non_emergency],
            [record.espera_abstencao for record in non_emergency],
        )
        if non_emergency
        else None
    )
    fora = [record for record in records if record.espera_abstencao]
    rules.append(
        Rule(
            padrao="P8",
            regra="P8 (catálogo §4)",
            etapa="geracao",
            valor=taxa_abstencao,
            limiar=0.0,
            n_efetivo=n_answerable,
            disparou=(
                accuracy is not None
                and accuracy >= params.abstention_limiar
                and abst_answerable > 0
            ),
            confianca_valor=taxa_abstencao,
            confianca_limiar=0.0,
            variante="abstencao_defensiva" if abst_answerable else None,
            evidencia={
                "matriz_2x2": {
                    "respondivel": {
                        "absteve": abst_answerable,
                        "respondeu": n_answerable - abst_answerable,
                    },
                    "fora": {
                        "absteve": sum(1 for record in fora if record.geracao.abstencao),
                        "respondeu": sum(1 for record in fora if not record.geracao.abstencao),
                    },
                },
                "abstention_accuracy": _num(accuracy),
                "abstencoes_em_respondiveis": abst_answerable,
                "n_respondiveis": n_answerable,
                "limiar_abstencao": params.abstention_limiar,
            },
        )
    )

    # ---------------------------------------------------------------------- P12 (5.6)
    latencies = [float(record.latency_ms) for record in answerable]
    if latencies:
        percentiles = latency_percentiles(latencies)
        p50: float | None = percentiles["p50"]
        p95: float | None = percentiles["p95"]
    else:
        p50 = None
        p95 = None
    rules.append(
        Rule(
            padrao="P12",
            regra="5.6",
            etapa="operacao",
            valor=p95,
            limiar=params.latency_limiar_ms,
            n_efetivo=n_answerable,
            disparou=p95 is not None and p95 > params.latency_limiar_ms,
            confianca_valor=p95,
            confianca_limiar=params.latency_limiar_ms,
            absoluta=True,
            evidencia={
                "p50": _num(p50),
                "p95": _num(p95),
                "limiar": params.latency_limiar_ms,
                "n_efetivo": n_answerable,
                "ressalva": LATENCY_RESSALVA,
                "decomposicao": _decomposition(answerable),
            },
        )
    )

    # ---------------------------------------------------------------------- P11 (P11)
    by_category: dict[str, list[QuestionRecord]] = {}
    for record in answerable:
        by_category.setdefault(record.categoria, []).append(record)
    for category in sorted(by_category):
        rows = by_category[category]
        cat_metrics = _metric_rows(rows)
        cat_recall = _mean([metric.recall_at_10 for metric in cat_metrics])
        queda = recall - cat_recall if recall is not None and cat_recall is not None else None
        n_cat = len(rows)
        rules.append(
            Rule(
                padrao="P11",
                regra="5.5/P11",
                etapa="recuperacao",
                valor=queda,
                limiar=params.queda_categoria,
                n_efetivo=n_cat,
                disparou=(
                    queda is not None and n_cat >= params.min_n and queda >= params.queda_categoria
                ),
                confianca_valor=queda,
                confianca_limiar=params.queda_categoria,
                categoria=category,
                evidencia={
                    "categoria": category,
                    "recall_categoria": _num(cat_recall),
                    "recall_global": _num(recall),
                    "queda": _num(queda),
                    "n": n_cat,
                    "limiar_queda": params.queda_categoria,
                },
            )
        )
    return rules


def _decomposition(answerable: Sequence[QuestionRecord]) -> Any:
    stages = ("expand", "embed", "search", "fuse", "generate", "verify")
    per_stage: dict[str, list[float]] = {stage: [] for stage in stages}
    found = False
    for record in answerable:
        if record.trace is None or record.trace.latency_ms is None:
            continue
        found = True
        for stage in stages:
            value = getattr(record.trace.latency_ms, stage)
            if value is not None:
                per_stage[stage].append(float(value))
    if not found:
        return "nao_medido"
    return {stage: _num(_mean(values)) for stage, values in per_stage.items()}


def _evaluated_entry(rule: Rule, confianca: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "regra": rule.regra,
        "padrao": rule.padrao,
        "disparou": rule.disparou,
        "valor": _num(rule.valor),
        "limiar": _num(rule.limiar),
        "n_efetivo": rule.n_efetivo,
        "confianca": confianca,
    }
    if rule.variante is not None:
        entry["variante"] = rule.variante
    if rule.categoria is not None:
        entry["categoria"] = rule.categoria
    return entry


def _conclusion_entry(rule: Rule, confianca: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "padrao": rule.padrao,
        "confianca": confianca,
        "etapa": rule.etapa,
        "regra": rule.regra,
        "evidencia": rule.evidencia,
    }
    if rule.variante is not None:
        entry["variante"] = rule.variante
    return entry


def _suppressed_entry(rule: Rule, min_n: int) -> dict[str, Any]:
    if rule.categoria is None:
        motivo = f"n efetivo {rule.n_efetivo} < {min_n} (cláusula final de 5)"
    else:
        motivo = f"n={rule.n_efetivo} < {min_n} (cláusula final de 5)"
    entry: dict[str, Any] = {
        "padrao": rule.padrao,
        "regra": rule.regra,
        "n": rule.n_efetivo,
        "motivo": motivo,
    }
    if rule.categoria is not None:
        entry["categoria"] = rule.categoria
    return entry


def _not_measured(
    answerable: Sequence[QuestionRecord],
    pool: PoolStats,
    rules: Sequence[Rule],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if answerable and pool.n_efetivo == 0:
        entries.append(
            {
                "campo": "trace.retrieval.pool",
                "efeito": ["P1", "P15", "P11-estrito"],
                "como_medir": (
                    "DEP-2: o adaptador real precisa preencher "
                    "trace.retrieval.pool; rodada com Postgres+Qdrant"
                ),
            }
        )
    if pool.parcial:
        entries.append(
            {
                "campo": "trace.retrieval.pool (parcial)",
                "efeito": ["P1", "P15"],
                "como_medir": (
                    f"pool medido em {pool.n_efetivo}/{pool.n_respondiveis} respondíveis: "
                    "o R@50 do pool vale para essa amostra, não para a coorte"
                ),
            }
        )
    if not any(
        record.judge is not None and record.judge.answer_correctness is not None
        for record in answerable
    ):
        entries.append(
            {
                "campo": "judge.answer_correctness",
                "efeito": ["P6/P3"],
                "como_medir": (
                    "fase F2 (juiz LLM): preencher judge.answer_correctness no registro"
                ),
            }
        )
    if answerable and not any(
        record.trace is not None and record.trace.latency_ms is not None for record in answerable
    ):
        entries.append(
            {
                "campo": "trace.latency_ms",
                "efeito": ["P12-decomposicao"],
                "como_medir": "DEP-2: o adaptador real preenche a latência por etapa",
            }
        )
    entries.append(
        {
            "campo": "citation_groundedness (contra o contexto renderizado)",
            "efeito": ["P3-lastro-estrito"],
            "como_medir": (
                "exige os context_ids pós-truncagem no PipelineResult/trace "
                "(DEP-2/E2.2); hoje o lastro é medido contra retrieved_ids"
            ),
        }
    )
    del rules  # kept in the signature: future rules may add their own entries
    return entries


def _consistency(
    records: Sequence[QuestionRecord],
    answerable: Sequence[QuestionRecord],
    report: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if report is None:
        return {"ok": None, "divergencias": [], "motivo": "sem --report"}

    divergencias: list[dict[str, Any]] = []
    metrics = _metric_rows(answerable)
    citacao = _citation_stats(answerable)
    computed: dict[str, float | None] = {
        "recall_at_10": _mean([metric.recall_at_10 for metric in metrics]),
        "article_recall_at_10": _mean([metric.article_recall_at_10 for metric in metrics]),
        "recall_per_question": _mean([metric.recall_per_question for metric in metrics]),
        "mrr_at_10": _mean([metric.mrr_at_10 for metric in metrics]),
        "ndcg_at_10": _mean([metric.ndcg_at_10 for metric in metrics]),
        "citation_precision": _mean([metric.citation_precision for metric in metrics]),
        "citation_coverage": _mean([metric.citation_coverage for metric in metrics]),
        "gold_citation_share": citacao.gold_share,
        "citation_groundedness": citacao.groundedness,
        "groundedness": _mean([metric.groundedness for metric in metrics]),
    }
    for name, value in computed.items():
        reported = report.get(name)
        if value is None or not isinstance(reported, (int, float)):
            continue
        if not _close(value, float(reported)):
            divergencias.append({"metrica": name, "registros": _num(value), "relatorio": reported})

    latencies = [float(record.latency_ms) for record in records]
    if latencies:
        percentiles = latency_percentiles(latencies)
        for name, key in (("latency_p50_ms", "p50"), ("latency_p95_ms", "p95")):
            reported = report.get(name)
            if not isinstance(reported, (int, float)):
                continue
            if not _close(percentiles[key], float(reported)):
                divergencias.append(
                    {
                        "metrica": name,
                        "registros": _num(percentiles[key]),
                        "relatorio": reported,
                    }
                )

    reported_n = report.get("n_questions")
    if isinstance(reported_n, int) and reported_n != len(records):
        divergencias.append(
            {"metrica": "n_questions", "registros": len(records), "relatorio": reported_n}
        )
    return {"ok": not divergencias, "divergencias": divergencias}


def analyse(
    records: Sequence[QuestionRecord],
    params: Params,
    *,
    fonte: str = "<memoria>",
    ignored: int = 0,
    report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the whole diagnose/v1 payload from the records."""

    answerable = [record for record in records if record.respondivel]
    funil, nao_medido_k = _funnel(answerable, params)
    pool = _pool_stats(answerable)
    funil["pool_recall_at_50"] = {
        "melhor_fonte": _num(pool.melhor_fonte),
        "por_fonte": {source: _num(value) for source, value in pool.por_fonte.items()},
        "n_efetivo": pool.n_efetivo,
        "motivo": pool.motivo,
    }
    funil["ranks_ausentes"] = [
        gold for record in answerable for gold, rank in record.gold_ranks.items() if rank is None
    ]
    funil["ranks_ausentes"] = list(dict.fromkeys(funil["ranks_ausentes"]))
    funil["gold_ausente_em_todos_os_pools"] = pool.golds_ausentes if pool.n_efetivo else []
    funil["contribuicao_por_fonte"] = pool.contribuicao

    citacao = _citation_stats(answerable)
    rules = _rules(records, answerable, funil, pool, params, citacao)

    avaliadas: list[dict[str, Any]] = []
    conclusoes: list[dict[str, Any]] = []
    suprimidas: list[dict[str, Any]] = []
    for rule in rules:
        confianca = confidence(
            rule.confianca_valor,
            rule.confianca_limiar,
            rule.n_efetivo,
            params.min_n,
            absoluta=rule.absoluta,
        )
        avaliadas.append(_evaluated_entry(rule, confianca))
        if confianca == "suprimida":
            suprimidas.append(_suppressed_entry(rule, params.min_n))
            continue
        if rule.disparou:
            conclusoes.append(_conclusion_entry(rule, confianca))

    por_categoria: dict[str, int] = {}
    for record in records:
        por_categoria[record.categoria] = por_categoria.get(record.categoria, 0) + 1

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "fonte": str(fonte),
        "run_id": records[0].run_id if records else None,
        "parametros": params.as_dict(),
        "n": {
            "linhas": len(records),
            "respondiveis": len(answerable),
            "emergencia": sum(1 for record in records if record.espera_emergencia),
            "fora_do_corpus": sum(1 for record in records if record.espera_abstencao),
            "linhas_ignoradas": ignored,
            "por_categoria": por_categoria,
        },
        "funil": funil,
        "citacao": {
            "gold_citation_share": _num(citacao.gold_share),
            "citation_coverage": _num(citacao.coverage),
            "citation_groundedness": _num(citacao.groundedness),
            "n": len(answerable),
            "n_com_citacao": citacao.n_com_citacao,
            "origem": citacao.origem,
        },
        "avaliadas": avaliadas,
        "conclusoes": conclusoes,
        "suprimidas": suprimidas,
        "nao_medido": _not_measured(answerable, pool, rules),
        "consistencia": _consistency(records, answerable, report),
    }
    payload["politica_confianca"] = (
        "SE = sqrt(p*(1-p)/n_efetivo) com p = valor observado; margem = |valor - "
        "limiar|; suprimida quando n_efetivo < min_n (precede tudo); alta quando "
        "margem >= 2*SE; media quando 0.5*SE <= margem < 2*SE; baixa quando "
        "margem < 0.5*SE. Exceção declarada: P12 é sempre alta quando p95 > limiar "
        "e n_efetivo >= min_n (o percentil é um fato da execução; a incerteza é "
        "externa e vai em evidencia.ressalva)."
    )
    return payload


def _markdown(payload: Mapping[str, Any]) -> str:
    lines: list[str] = [f"# Diagnóstico — {payload.get('run_id')}", ""]
    n = payload["n"]
    lines.append("## N e composição")
    lines.append("")
    lines.append(f"- linhas: {n['linhas']} (ignoradas: {n['linhas_ignoradas']})")
    lines.append(f"- respondíveis: {n['respondiveis']}")
    lines.append(f"- emergência: {n['emergencia']}")
    lines.append(f"- fora do corpus: {n['fora_do_corpus']}")
    for categoria, count in sorted(n["por_categoria"].items()):
        lines.append(f"- categoria {categoria}: {count}")
    lines.append("")

    funil = payload["funil"]
    lines.append("## Funil")
    lines.append("")
    lines.append("| métrica | valor |")
    lines.append("| --- | --- |")
    nao_medido_k = funil.get("recall_at_k_nao_medido", {})
    for k in K_VALUES:
        key = f"recall_at_{k}"
        value = funil.get(key)
        if value is None:
            cell = f"não medido ({nao_medido_k.get(key, 'sem medição')})"
        else:
            cell = f"{value}"
        lines.append(f"| {key} | {cell} |")
    completo = funil.get("completo_at_10")
    if completo is None:
        cell = f"não medido ({nao_medido_k.get('completo_at_10', 'sem medição')})"
    else:
        cell = f"{completo}"
    lines.append(f"| completo_at_10 | {cell} |")
    pool_value = funil.get("pool_recall_at_50") or {}
    melhor = pool_value.get("melhor_fonte")
    if melhor is None:
        motivo = pool_value.get("motivo") or "sem pool"
        lines.append(f"| R@50 do pool | não medido ({motivo}) |")
    else:
        lines.append(f"| R@50 do pool | {melhor} (melhor fonte) |")
    lines.append("")

    citacao = payload.get("citacao") or {}
    n_citacao = citacao.get("n")
    n_com_citacao = citacao.get("n_com_citacao")

    def celula(value: Any) -> str:
        return "não medido" if value is None else str(value)

    lines.append("## Citação")
    lines.append("")
    lines.append("| métrica | valor | n |")
    lines.append("| --- | --- | --- |")
    lines.append(
        "| gold_citation_share (aderência ao gabarito) | "
        f"{celula(citacao.get('gold_citation_share'))} | {n_citacao} |"
    )
    lines.append(
        "| citation_coverage (alias histórico) | "
        f"{celula(citacao.get('citation_coverage'))} | {n_citacao} |"
    )
    lines.append(
        "| citation_groundedness (lastro no contexto) | "
        f"{celula(citacao.get('citation_groundedness'))} | {n_citacao} "
        f"({n_com_citacao} com citação) |"
    )
    lines.append("")

    lines.append("## Conclusões")
    lines.append("")
    if payload["conclusoes"]:
        lines.append("| padrão | variante | confiança | etapa | evidência |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in payload["conclusoes"]:
            evidencia = json.dumps(item["evidencia"], ensure_ascii=False)
            lines.append(
                f"| {item['padrao']} | {item.get('variante', '—')} | "
                f"{item['confianca']} | {item['etapa']} | {evidencia} |"
            )
    else:
        lines.append("Nenhuma conclusão: ver as regras avaliadas e as suprimidas.")
    lines.append("")

    lines.append("## Regras avaliadas")
    lines.append("")
    lines.append("| padrão | disparou | valor | limiar | n efetivo | confiança |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for item in payload["avaliadas"]:
        rotulo = item["padrao"]
        if item.get("categoria"):
            rotulo = f"{rotulo} ({item['categoria']})"
        lines.append(
            f"| {rotulo} | {'sim' if item['disparou'] else 'não'} | "
            f"{item['valor']} | {item['limiar']} | {item['n_efetivo']} | "
            f"{item['confianca']} |"
        )
    lines.append("")

    lines.append("## Conclusões suprimidas")
    lines.append("")
    if payload["suprimidas"]:
        lines.append("| padrão | n | motivo |")
        lines.append("| --- | --- | --- |")
        for item in payload["suprimidas"]:
            rotulo = item["padrao"]
            if item.get("categoria"):
                rotulo = f"{rotulo} ({item['categoria']})"
            lines.append(f"| {rotulo} | {item['n']} | {item['motivo']} |")
    else:
        lines.append("Nenhuma regra suprimida por n efetivo.")
    lines.append("")

    lines.append("## O que não foi medido")
    lines.append("")
    if payload["nao_medido"]:
        for item in payload["nao_medido"]:
            lines.append(
                f"- {item['campo']} (efeito: {', '.join(item['efeito'])}) — "
                f"como medir: {item['como_medir']}"
            )
    else:
        lines.append("Nada ficou sem medição nesta rodada.")
    lines.append("")

    lines.append("## Parâmetros")
    lines.append("")
    for key, value in payload["parametros"].items():
        lines.append(f"- {key}: {value}")
    lines.append("")
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Diagnóstico do funil de atrito a partir do registro por pergunta.",
    )
    parser.add_argument("jsonl", help="arquivo de registros (eval/question/v1)")
    parser.add_argument("--json", default=None, help="grava o diagnóstico em JSON")
    parser.add_argument("--md", default=None, help="grava o relatório em Markdown")
    parser.add_argument(
        "--report",
        default=None,
        help="last_run.json do mesmo run, para checagem de consistência",
    )
    parser.add_argument("--top-k", type=int, default=10, help="k do funil principal")
    parser.add_argument("--recall-limiar", type=float, default=DEFAULT_THRESHOLDS["recall_at_10"])
    parser.add_argument("--pool-ceiling", type=float, default=0.90)
    parser.add_argument("--p5-margin", type=float, default=0.10)
    parser.add_argument(
        "--citation-limiar",
        type=float,
        default=0.80,
        help=(
            "limiar de gold_citation_share; o nome histórico citation_coverage "
            "continua aceito em --report"
        ),
    )
    parser.add_argument(
        "--citation-groundedness-limiar",
        type=float,
        default=1.0,
        help="limiar de citation_groundedness (lastro no contexto; padrão 1.0)",
    )
    parser.add_argument("--abstention-limiar", type=float, default=0.80)
    parser.add_argument("--latency-limiar-ms", type=float, default=8000.0)
    parser.add_argument("--min-n", type=int, default=10)
    parser.add_argument("--queda-categoria", type=float, default=0.15)
    parser.add_argument(
        "--skip-invalid-lines",
        action="store_true",
        help="ignora linha inválida, contando em n.linhas_ignoradas",
    )
    parser.add_argument(
        "--fail-on",
        default=None,
        help="lista separada por vírgula; exit 3 se algum padrão concluir",
    )
    return parser


def _load(path: str | Path, *, skip_invalid: bool) -> tuple[list[QuestionRecord], int]:
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    records: list[QuestionRecord] = []
    ignored = 0
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            decoded = json.loads(line)
        except json.JSONDecodeError as exc:
            if not skip_invalid:
                raise ValueError(f"{source}:{number}: JSON inválido: {exc.msg}") from exc
            ignored += 1
            continue
        try:
            if not isinstance(decoded, dict):
                raise ValueError(f"{source}:{number}: esperado um objeto JSON com o registro")
            records.append(parse_record(decoded, where=f"{source}:{number}"))
        except ValueError as exc:
            if not skip_invalid:
                raise
            ignored += 1
            del exc
    if not records:
        detail = f" ({ignored} linha(s) ignorada(s))" if ignored else ""
        raise ValueError(f"{source}: nenhum registro legível{detail}")
    return records, ignored


def _write_text(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    params = Params(
        top_k=args.top_k,
        recall_limiar=args.recall_limiar,
        pool_ceiling=args.pool_ceiling,
        p5_margin=args.p5_margin,
        citation_limiar=args.citation_limiar,
        citation_groundedness_limiar=args.citation_groundedness_limiar,
        abstention_limiar=args.abstention_limiar,
        latency_limiar_ms=args.latency_limiar_ms,
        min_n=args.min_n,
        queda_categoria=args.queda_categoria,
    )

    try:
        records, ignored = _load(args.jsonl, skip_invalid=args.skip_invalid_lines)
    except (OSError, ValueError) as exc:
        print(f"erro ao ler registros: {exc}", file=sys.stderr)
        return 2

    report: Mapping[str, Any] | None = None
    if args.report:
        try:
            loaded = json.loads(Path(args.report).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"erro ao ler relatório {args.report}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"erro ao ler relatório {args.report}: esperado um objeto JSON")
            return 2
        report = loaded

    payload = analyse(records, params, fonte=str(args.jsonl), ignored=ignored, report=report)

    if args.json:
        _write_text(args.json, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if args.md:
        _write_text(args.md, _markdown(payload))
    if not args.json and not args.md:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if args.fail_on:
        wanted = {item.strip() for item in args.fail_on.split(",") if item.strip()}
        if any(
            item["padrao"] in wanted and item["confianca"] != "nao_medido"
            for item in payload["conclusoes"]
        ):
            return 3
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
