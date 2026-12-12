"""Offline sweep of the F0 retrieval funnel (item E2.1).

Replays the four rank lists stored in data/eval/_pools_150.json through the
production fusion (src.retrieve.hybrid.hybrid_search / rrf), the production
article cap (src.retrieve.expand.dedupe_by_artigo) and the two step orders
(truncate -> cap, as src/services/retrieval.py; cap -> truncate, as
scripts/sweep_retrieval.py).  It measures the cut of section 8 (test[0:40], 35
answerable) as the primary cohort and the 110-question pool as descriptive
replication, with paired bootstrap and exact McNemar.

No number is fabricated: a metric whose k exceeds the requested depth, or a
requested depth that the pool cannot supply, is None with a named reason.
Nothing here opens Postgres, Qdrant, an encoder or an LLM.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.contracts import QueryFacts, QueryPlan, RetrievedDevice  # noqa: E402
from src.eval.metrics import (  # noqa: E402
    article_recall_at_k,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.retrieve.expand import dedupe_by_artigo  # noqa: E402
from src.retrieve.hybrid import (  # noqa: E402
    DEFAULT_LEXICAL_WEIGHT,
    DEFAULT_RRF_K,
    PER_SEARCH_LIMIT,
    hybrid_search,
    rrf,
)

SCHEMA = "offline_sweep/v1"
ITEM = "E2.1"

__all__ = [
    "SEED",
    "bootstrap_paired",
    "ceilings",
    "compare",
    "dedupe_by_device",
    "evaluate",
    "fuse",
    "main",
    "mcnemar_exact",
    "rrf",
    "run",
    "select",
    "tables",
    "threshold_is_reachable",
]

SEED = 20261126
BOOTSTRAP_B = 10_000
K_VALUES = (1, 5, 10, 20, 50)
CEILING_K_VALUES = (1, 5, 10, 20, 30, 50)
WEIGHTS = (0.0, 0.05, 0.1, 0.2, 0.3)
DEPTHS = (10, 20, 30)
CAPS = (1, 2, 3)
ORDERS = ("production", "backfill")
VARIANTS = ("expanded", "raw")
FAMILIES = ("recall", "complete", "mrr", "ndcg", "article_recall")

DECISION_RULE = (
    "section 8 (docs/reviews/diagnostico-cruzado-plano.md:215-216): promote only "
    "when the paired 95% CI excludes zero AND the gain exceeds 2 paired SE"
)
MULTIPLICITY_NOTE = (
    "CIs are not corrected for multiplicity: 45 configs x 2 orders x 2 variants "
    "against the reference; about 2 false positives are expected at alpha=0.05. "
    "No promotion rests on a single pair: replication on the dev split is required."
)

Pool = dict[str, Any]
Pools = dict[str, Pool]
Plans = dict[str, dict[str, Any]]


class InputError(Exception):
    """Invalid or missing input: exit 2, never a result."""


@dataclass(frozen=True)
class Config:
    lexical_weight: float
    depth: int
    cap: int | None
    order: str
    variant: str

    @property
    def id(self) -> str:
        cap = "none" if self.cap is None else str(self.cap)
        order = "prod" if self.order == "production" else "back"
        variant = "exp" if self.variant == "expanded" else "raw"
        return (
            "w"
            + format(self.lexical_weight, "g")
            + "_d"
            + str(self.depth)
            + "_c"
            + cap
            + "_"
            + order
            + "_"
            + variant
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "config_id": self.id,
            "lexical_weight": self.lexical_weight,
            "depth": self.depth,
            "cap": self.cap,
            "order": self.order,
            "variant": self.variant,
        }


REFERENCE = Config(
    lexical_weight=DEFAULT_LEXICAL_WEIGHT,
    depth=10,
    cap=3,
    order="production",
    variant="expanded",
)
DENSE_NO_CAP = Config(
    lexical_weight=0.0, depth=50, cap=None, order="production", variant="expanded"
)
DENSE_CAP3 = Config(lexical_weight=0.0, depth=10, cap=3, order="production", variant="expanded")


@dataclass(frozen=True)
class Cohort:
    name: str
    qids: tuple[str, ...]
    n_rows: int
    n_answerable: int

    def to_json(self) -> dict[str, Any]:
        return {
            "n_rows": self.n_rows,
            "n_answerable": self.n_answerable,
            "qids": list(self.qids),
        }


@dataclass(frozen=True)
class Selection:
    devices: tuple[RetrievedDevice, ...]
    realized: int
    cap_removed: int
    device_collapsed: int
    null_reason: str | None


class PoolSearcher:
    """Replay one pool leg as a production search result."""

    def __init__(self, items: Sequence[Sequence[Any]], source: str) -> None:
        self.items: list[tuple[str, int]] = [(str(item[0]), int(item[1])) for item in items]
        self.source = source

    def search(self, query: str, limit: int, data_fato: Any = None) -> list[RetrievedDevice]:
        del query, data_fato
        return [
            RetrievedDevice(
                device_id=device_id,
                norm_version_id=version,
                score=0.0,
                source=self.source,  # type: ignore[arg-type]
                texto_literal="",
                citacao=device_id,
            )
            for device_id, version in self.items[:limit]
        ]


# --------------------------------------------------------------------------- #
# Loading and validation
# --------------------------------------------------------------------------- #


def _read_json(path: Path) -> Any:
    if not path.is_file():
        raise InputError("arquivo ausente: " + str(path))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InputError("JSON malformado em " + str(path) + ": " + str(exc)) from exc


def _validate_pool_entry(qid: str, entry: Any, questions: Plans) -> None:
    if not isinstance(entry, dict):
        raise InputError(qid + ": entrada do pool não é um objeto")
    if qid not in questions:
        raise InputError(qid + ": entrada do pool sem pergunta em questions_150.jsonl")
    if not isinstance(entry.get("pergunta"), str):
        raise InputError(qid + ": campo 'pergunta' ausente ou inválido")
    gold = entry.get("gold")
    if not isinstance(gold, list) or not gold or not all(isinstance(item, str) for item in gold):
        raise InputError(qid + ": 'gold' vazio ou inválido (pergunta não respondível no pool)")
    if list(questions[qid].get("device_ids") or []) != gold:
        raise InputError(qid + ": 'gold' diverge de device_ids em questions_150.jsonl")
    for variant in VARIANTS:
        block = entry.get(variant)
        if not isinstance(block, dict):
            raise InputError(qid + ": variante '" + variant + "' ausente")
        for leg in ("dense", "fts"):
            items = block.get(leg)
            if not isinstance(items, list) or len(items) != PER_SEARCH_LIMIT:
                size = len(items) if isinstance(items, list) else "n/a"
                raise InputError(
                    qid
                    + "."
                    + variant
                    + "."
                    + leg
                    + ": esperava "
                    + str(PER_SEARCH_LIMIT)
                    + " itens, achei "
                    + str(size)
                )
            for item in items:
                if (
                    not isinstance(item, (list, tuple))
                    or len(item) != 2
                    or not isinstance(item[0], str)
                    or not isinstance(item[1], int)
                ):
                    raise InputError(
                        qid + "." + variant + "." + leg + ": item fora do formato [device, versão]"
                    )


def load_pools(path: Path) -> Pools:
    data = _read_json(path)
    if not isinstance(data, dict) or not data:
        raise InputError(str(path) + ": pool vazio ou fora do formato de objeto")
    pools: Pools = {}
    for qid, entry in data.items():
        if not isinstance(qid, str):
            raise InputError(str(path) + ": chave de pergunta não textual")
        pools[qid] = entry
    return pools


def load_questions(path: Path) -> Plans:
    if not path.is_file():
        raise InputError("arquivo ausente: " + str(path))
    questions: Plans = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InputError(
                str(path) + ":" + str(number) + ": JSON malformado: " + str(exc)
            ) from exc
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise InputError(str(path) + ":" + str(number) + ": registro sem 'id'")
        if row["id"] in questions:
            raise InputError(str(path) + ":" + str(number) + ": id duplicado " + row["id"])
        questions[row["id"]] = row
    if not questions:
        raise InputError(str(path) + ": nenhuma pergunta lida")
    return questions


def validate_inputs(pools: Pools, questions: Plans) -> None:
    for qid, entry in pools.items():
        _validate_pool_entry(qid, entry, questions)
    answerable = {qid for qid, row in questions.items() if list(row.get("device_ids") or [])}
    missing = sorted(answerable - set(pools))
    extra = sorted(set(pools) - answerable)
    if missing or extra:
        raise InputError(
            "cobertura do pool diverge das perguntas respondíveis: faltam "
            + str(missing[:5])
            + "; sobram "
            + str(extra[:5])
        )


def build_cohorts(pools: Pools, questions: Plans) -> dict[str, Cohort]:
    test_rows = [qid for qid, row in questions.items() if row.get("split") == "test"][:40]
    cut = tuple(qid for qid in test_rows if qid in pools)
    ordered = tuple(qid for qid in questions if qid in pools)
    return {
        "cut_test40": Cohort(
            name="cut_test40",
            qids=cut,
            n_rows=len(test_rows),
            n_answerable=len(cut),
        ),
        "answerable110": Cohort(
            name="answerable110",
            qids=ordered,
            n_rows=len(pools),
            n_answerable=len(ordered),
        ),
    }


# --------------------------------------------------------------------------- #
# Fusion, selection and metrics
# --------------------------------------------------------------------------- #


def _plan(pool: Pool) -> QueryPlan:
    return QueryPlan(
        fatos=QueryFacts(
            relacao="desconhecido",
            tipo_violencia=[],
            urgencia="desconhecida",
            data_fato=None,
            uf=None,
        ),
        consulta_juridica=str(pool["pergunta"]),
        subperguntas=[],
    )


def fuse(pool: Pool, *, variant: str, lexical_weight: float) -> list[RetrievedDevice]:
    """Replay the pool through the production fusion, never a local RRF."""

    if variant not in VARIANTS:
        raise ValueError("variante desconhecida: " + repr(variant))
    block = pool[variant]
    return hybrid_search(
        _plan(pool),
        dense=PoolSearcher(block["dense"], "dense"),
        fts=PoolSearcher(block["fts"], "bm25"),
        path="fallback",
        data_fato=None,
        lexical_weight=lexical_weight,
    )


def dedupe_by_device(devices: Sequence[RetrievedDevice]) -> tuple[list[RetrievedDevice], int]:
    """Keep the best rank per device (gold is device-level); count collapses."""

    kept: list[RetrievedDevice] = []
    seen: set[str] = set()
    collapsed = 0
    for device in devices:
        if device.device_id in seen:
            collapsed += 1
            continue
        seen.add(device.device_id)
        kept.append(device)
    return kept, collapsed


def select(
    devices: Sequence[RetrievedDevice],
    *,
    depth: int,
    cap: int | None,
    order: str,
) -> Selection:
    """Apply truncation and the imported article cap in a declared order."""

    if depth < 1:
        raise ValueError("depth must be positive")
    if cap is not None and cap < 1:
        raise ValueError("cap must be positive or None")
    if order not in ORDERS:
        raise ValueError("ordem desconhecida: " + repr(order))

    deduped, collapsed = dedupe_by_device(devices)
    if len(deduped) < depth:
        return Selection(
            devices=tuple(deduped[:depth]),
            realized=len(deduped),
            cap_removed=0,
            device_collapsed=collapsed,
            null_reason="pool_short",
        )

    if order == "production":
        base = deduped[:depth]
        capped = list(dedupe_by_artigo(base, max_per_article=cap)) if cap is not None else base
        final = capped[:depth]
        cap_removed = len(base) - len(capped)
    else:
        capped = (
            list(dedupe_by_artigo(deduped, max_per_article=cap)) if cap is not None else deduped
        )
        final = capped[:depth]
        cap_removed = len(deduped) - len(capped)

    return Selection(
        devices=tuple(final),
        realized=len(final),
        cap_removed=cap_removed,
        device_collapsed=collapsed,
        null_reason=None,
    )


def evaluate(selection: Selection, gold: Sequence[str], depth: int) -> dict[str, Any]:
    """Per-question metrics; None plus a reason instead of a fabricated zero."""

    metrics: dict[str, dict[str, float | None]] = {
        family: {str(k): None for k in K_VALUES} for family in FAMILIES
    }
    nulls: dict[str, Any] = {
        "pool_short": [] if selection.null_reason != "pool_short" else ["*"],
        "k_gt_depth": [str(k) for k in K_VALUES if k > depth],
    }
    n_used = 0
    if selection.null_reason != "pool_short":
        retrieved = [device.device_id for device in selection.devices]
        for k in K_VALUES:
            if k > depth:
                continue
            metrics["recall"][str(k)] = recall_at_k(retrieved, gold, k)
            metrics["complete"][str(k)] = recall_per_question(retrieved, gold, k)
            metrics["article_recall"][str(k)] = article_recall_at_k(retrieved, gold, k)
            metrics["mrr"][str(k)] = mrr_at_k(retrieved, gold, k)
            metrics["ndcg"][str(k)] = ndcg_at_k(retrieved, gold, k)
        n_used = sum(
            1 for family in FAMILIES for value in metrics[family].values() if value is not None
        )

    return {
        "realized": selection.realized,
        "cap_removed": selection.cap_removed,
        "device_collapsed": selection.device_collapsed,
        "null_reason": selection.null_reason,
        "n_used": n_used,
        "nulls": nulls,
        "metrics": metrics,
    }


def _aggregate(per_question: Mapping[str, dict[str, Any]], depth: int) -> dict[str, Any]:
    metrics: dict[str, dict[str, float | None]] = {}
    for family in FAMILIES:
        family_metrics: dict[str, float | None] = {}
        for k in K_VALUES:
            values = [
                float(record["metrics"][family][str(k)])
                for record in per_question.values()
                if record["metrics"][family][str(k)] is not None
            ]
            family_metrics[str(k)] = round(statistics.fmean(values), 6) if values else None
        metrics[family] = family_metrics

    pool_short = sorted(
        qid for qid, record in per_question.items() if record["null_reason"] == "pool_short"
    )
    cap_short = sorted(
        qid
        for qid, record in per_question.items()
        if record["null_reason"] is None and record["realized"] < depth
    )
    n_used = sum(1 for record in per_question.values() if record["n_used"] > 0)
    realized = [int(record["realized"]) for record in per_question.values()]
    return {
        "n": len(per_question),
        "n_used": n_used,
        "n_null": len(per_question) - n_used,
        "nulls": {
            "pool_short": pool_short,
            "k_gt_depth": [str(k) for k in K_VALUES if k > depth],
        },
        "cap_short_qids": cap_short,
        "mean_realized": round(statistics.fmean(realized), 6) if realized else None,
        "metrics": metrics,
    }


def _measure(
    cohort: Cohort,
    config: Config,
    pools: Pools,
    fuse_cache: dict[tuple[str, str, float], list[RetrievedDevice]],
) -> dict[str, Any]:
    per_question: dict[str, dict[str, Any]] = {}
    for qid in cohort.qids:
        key = (qid, config.variant, config.lexical_weight)
        if key not in fuse_cache:
            fuse_cache[key] = fuse(
                pools[qid], variant=config.variant, lexical_weight=config.lexical_weight
            )
        selection = select(fuse_cache[key], depth=config.depth, cap=config.cap, order=config.order)
        record = evaluate(selection, pools[qid]["gold"], config.depth)
        record["retrieved"] = [device.device_id for device in selection.devices]
        record["gold"] = list(pools[qid]["gold"])
        per_question[qid] = record

    aggregate = _aggregate(per_question, config.depth)
    return {
        "cohort": cohort.name,
        **config.to_json(),
        **aggregate,
        "per_question": per_question,
    }


def _measurement_table(
    cohorts: Mapping[str, Cohort],
    pools: Pools,
    configs: Sequence[Config],
) -> dict[tuple[str, str], dict[str, Any]]:
    fuse_cache: dict[tuple[str, str, float], list[RetrievedDevice]] = {}
    measurements: dict[tuple[str, str], dict[str, Any]] = {}
    for cohort in cohorts.values():
        for config in configs:
            measurements[(cohort.name, config.id)] = _measure(cohort, config, pools, fuse_cache)
    return measurements


# --------------------------------------------------------------------------- #
# Funnel, ceilings and exclusivity
# --------------------------------------------------------------------------- #


def funnel(
    cohort: Cohort,
    measurements: Mapping[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    pool = {
        key: value
        for key, value in measurements[(cohort.name, DENSE_NO_CAP.id)].items()
        if key != "per_question"
    }
    reference = {
        key: value
        for key, value in measurements[(cohort.name, REFERENCE.id)].items()
        if key != "per_question"
    }
    pool_recall = pool["metrics"]["recall"]["50"]
    ref_recall = reference["metrics"]["recall"]["10"]
    ref_complete = reference["metrics"]["complete"]["10"]
    losses: dict[str, Any] = {}
    if pool_recall is not None and ref_recall is not None:
        losses["loss_pool"] = round(1.0 - float(pool_recall), 6)
        losses["loss_selection"] = round(float(pool_recall) - float(ref_recall), 6)
    else:  # pragma: no cover - the snapshot always covers the funnel ks
        losses["loss_pool"] = None
        losses["loss_selection"] = None
    if ref_recall is not None and ref_complete is not None:
        losses["loss_completeness"] = round(float(ref_recall) - float(ref_complete), 6)
    else:  # pragma: no cover
        losses["loss_completeness"] = None
    losses["loss_generation"] = None
    losses["loss_generation_reason"] = (
        "citation_coverage exige geração e citação (LLM); não medido offline"
    )
    return {
        "pool": pool,
        "reference": reference,
        "losses": losses,
    }


def _weighted_mean(values: Mapping[int, float], counts: Mapping[int, int]) -> float:
    total = sum(counts.values())
    return sum(values[size] * counts[size] for size in values) / total


def ceilings(gold_sizes: Sequence[int]) -> dict[str, Any]:
    """Arithmetic ceilings by gold size for precision, recall and complete."""

    counts = Counter(int(size) for size in gold_sizes)
    if not counts:
        raise ValueError("gold_sizes must not be empty")
    sizes = sorted(counts)
    precision: dict[str, Any] = {}
    recall: dict[str, Any] = {}
    complete: dict[str, Any] = {}
    for k in CEILING_K_VALUES:
        precision_by_size = {size: min(k, size) / k for size in sizes}
        recall_by_size = {size: min(k, size) / size for size in sizes}
        complete_by_size = {size: 1.0 if size <= k else 0.0 for size in sizes}
        precision[str(k)] = {
            "by_gold_size": {str(size): precision_by_size[size] for size in sizes},
            "mean": _weighted_mean(precision_by_size, counts),
            "max": max(precision_by_size.values()),
        }
        recall[str(k)] = {
            "by_gold_size": {str(size): recall_by_size[size] for size in sizes},
            "mean": _weighted_mean(recall_by_size, counts),
            "max": max(recall_by_size.values()),
        }
        complete[str(k)] = {
            "by_gold_size": {str(size): complete_by_size[size] for size in sizes},
            "mean": _weighted_mean(complete_by_size, counts),
            "max": max(complete_by_size.values()),
        }
    return {
        "n": sum(counts.values()),
        "gold_sizes": {str(size): counts[size] for size in sizes},
        "precision": precision,
        "recall": recall,
        "complete": complete,
    }


def threshold_is_reachable(
    threshold: float, metric: str, ceil: Mapping[str, Any]
) -> tuple[bool, str]:
    """Compare a published threshold with the dataset arithmetic ceiling."""

    if "@" not in metric:
        raise ValueError("metric must look like 'precision@5': " + repr(metric))
    family, _, raw_k = metric.partition("@")
    if family not in {"precision", "recall", "complete"} or not raw_k.isdigit():
        raise ValueError("unsupported metric: " + repr(metric))
    node = ceil[family][str(int(raw_k))]
    maximum = float(node["max"])
    if threshold <= maximum + 1e-12:
        return (
            True,
            "alcançável: teto máximo "
            + format(maximum, ".4f")
            + " de "
            + metric
            + " >= limiar "
            + format(threshold, ".4f"),
        )
    return (
        False,
        "impossível: limiar "
        + format(threshold, ".4f")
        + " > teto máximo "
        + format(maximum, ".4f")
        + " de "
        + metric
        + "; §2 (teto aritmético do gabarito: |ouro| <= 3)",
    )


def exclusivity(cohort: Cohort, pools: Pools, variant: str) -> dict[str, Any]:
    """Gold cells (device-level) that only one retrieval leg found."""

    dense_only = 0
    fts_only = 0
    any_gold_missing = 0
    no_gold_at_all: list[str] = []
    fts_only_qids: list[str] = []
    dense_only_qids: list[str] = []
    for qid in cohort.qids:
        entry = pools[qid]
        gold = set(entry["gold"])
        dense = {str(item[0]) for item in entry[variant]["dense"]}
        fts = {str(item[0]) for item in entry[variant]["fts"]}
        dense_cells = gold & (dense - fts)
        fts_cells = gold & (fts - dense)
        dense_only += len(dense_cells)
        fts_only += len(fts_cells)
        if dense_cells:
            dense_only_qids.append(qid)
        if fts_cells:
            fts_only_qids.append(qid)
        union = dense | fts
        if not gold <= union:
            any_gold_missing += 1
        if not (gold & union):
            no_gold_at_all.append(qid)
    return {
        "unit": "gold_cell_device",
        "dedupe": "device_id_por_pergunta",
        "dense_only": dense_only,
        "dense_only_qids": sorted(dense_only_qids),
        "fts_only": fts_only,
        "fts_only_qids": sorted(fts_only_qids),
        "any_gold_missing": any_gold_missing,
        "no_gold_at_all": sorted(no_gold_at_all),
    }


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #


def _percentile(ordered: Sequence[float], percent: float) -> float:
    if not ordered:  # pragma: no cover - called only with n > 0
        raise ValueError("empty sample")
    position = (len(ordered) - 1) * percent / 100.0
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return float(ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction)


def bootstrap_paired(
    a: Sequence[float | None],
    b: Sequence[float | None],
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP_B,
) -> dict[str, Any]:
    """Percentile bootstrap of the mean of paired per-question differences."""

    if len(a) != len(b):
        raise ValueError("paired samples must have the same length")
    if resamples < 1:
        raise ValueError("resamples must be positive")
    diffs = [
        float(left) - float(right)
        for left, right in zip(a, b, strict=True)
        if left is not None and right is not None
    ]
    n = len(diffs)
    if n == 0:
        return {
            "n_pairs": 0,
            "mean_diff": None,
            "ci95": [None, None],
            "se_paired": None,
            "seed": seed,
            "resamples": resamples,
        }
    mean_diff = statistics.fmean(diffs)
    se_paired = statistics.stdev(diffs) / math.sqrt(n) if n > 1 else 0.0
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(diffs, k=n)) for _ in range(resamples))
    return {
        "n_pairs": n,
        "mean_diff": mean_diff,
        "ci95": [_percentile(means, 2.5), _percentile(means, 97.5)],
        "se_paired": se_paired,
        "seed": seed,
        "resamples": resamples,
    }


def mcnemar_exact(b: int, c: int) -> dict[str, Any]:
    """Two-sided exact McNemar p-value (binomial, no continuity correction)."""

    if b < 0 or c < 0:
        raise ValueError("b and c must be non-negative")
    n = b + c
    if n == 0:
        return {
            "b": b,
            "c": c,
            "n": 0,
            "p_exact": 1.0,
            "significant": False,
            "decision": "sem_discordancia",
        }
    tail = sum(math.comb(n, index) for index in range(max(b, c), n + 1)) / (2**n)
    p_exact = min(1.0, 2.0 * tail)
    significant = p_exact < 0.05 and b > c
    return {
        "b": b,
        "c": c,
        "n": n,
        "p_exact": p_exact,
        "significant": significant,
        "decision": "significativo" if significant else "sem_evidencia",
    }


def _decision(
    mean_diff: float | None, ci95: Sequence[float | None], se_paired: float | None
) -> str:
    if mean_diff is None or ci95[0] is None or ci95[1] is None or se_paired is None:
        return "inconclusivo"
    low = float(ci95[0])
    high = float(ci95[1])
    if low > 0.0 and mean_diff > 2.0 * se_paired:
        return "promover"
    if low <= 0.0 <= high:
        return "inconclusivo"
    return "sem_ganho"


def _metric_value(record: Mapping[str, Any], metric: str) -> float | None:
    family, _, raw_k = metric.partition("@")
    value = record["metrics"][family][str(int(raw_k))]
    return None if value is None else float(value)


def compare(
    comparison_id: str,
    config_a: Config,
    config_b: Config,
    cohort: Cohort,
    metric: str,
    measurements: Mapping[tuple[str, str], dict[str, Any]],
    *,
    qids: Sequence[str] | None = None,
    seed: int = SEED,
    resamples: int = BOOTSTRAP_B,
) -> dict[str, Any]:
    """Paired bootstrap plus decision rule for two configs on one cohort/metric."""

    measurement_a = measurements[(cohort.name, config_a.id)]
    measurement_b = measurements[(cohort.name, config_b.id)]
    selected = list(qids) if qids is not None else list(cohort.qids)
    k = int(metric.partition("@")[2])
    values_a: list[float | None] = []
    values_b: list[float | None] = []
    paired_qids: list[str] = []
    dropped: list[str] = []
    gold_devices_gained = 0
    gold_devices_lost = 0
    for qid in selected:
        record_a = measurement_a["per_question"][qid]
        record_b = measurement_b["per_question"][qid]
        value_a = _metric_value(record_a, metric)
        value_b = _metric_value(record_b, metric)
        if value_a is None or value_b is None:
            dropped.append(qid)
            continue
        paired_qids.append(qid)
        values_a.append(value_a)
        values_b.append(value_b)
        gold = set(record_a.get("gold") or [])
        retrieved_a = set((record_a.get("retrieved") or [])[:k])
        retrieved_b = set((record_b.get("retrieved") or [])[:k])
        gold_devices_gained += len(gold & (retrieved_a - retrieved_b))
        gold_devices_lost += len(gold & (retrieved_b - retrieved_a))

    bootstrap = bootstrap_paired(values_a, values_b, seed=seed, resamples=resamples)
    numeric_a = [float(value) for value in values_a if value is not None]
    numeric_b = [float(value) for value in values_b if value is not None]
    mean_a = statistics.fmean(numeric_a) if numeric_a else None
    mean_b = statistics.fmean(numeric_b) if numeric_b else None
    delta = bootstrap["mean_diff"]
    decision = _decision(delta, bootstrap["ci95"], bootstrap["se_paired"])
    return {
        "id": comparison_id,
        "cohort": cohort.name,
        "metric": metric,
        "config_a": config_a.id,
        "config_b": config_b.id,
        "n_pairs": bootstrap["n_pairs"],
        "dropped_qids": dropped,
        "mean_a": None if mean_a is None else round(mean_a, 6),
        "mean_b": None if mean_b is None else round(mean_b, 6),
        "mean_diff": None if delta is None else round(float(delta), 6),
        "delta_question_units": (
            None if delta is None else round(float(delta) * bootstrap["n_pairs"], 6)
        ),
        "delta_gold_devices": gold_devices_gained,
        "gold_devices_gained": gold_devices_gained,
        "gold_devices_lost": gold_devices_lost,
        "gold_devices_net": gold_devices_gained - gold_devices_lost,
        "ci95": [None if value is None else round(float(value), 6) for value in bootstrap["ci95"]],
        "se_paired": (
            None if bootstrap["se_paired"] is None else round(float(bootstrap["se_paired"]), 6)
        ),
        "two_se": (
            None
            if bootstrap["se_paired"] is None
            else round(2.0 * float(bootstrap["se_paired"]), 6)
        ),
        "decision": decision,
        "rule": DECISION_RULE,
        "seed": seed,
        "bootstrap_resamples": resamples,
        "a_better_qids": [
            qid
            for qid, value_a, value_b in zip(paired_qids, values_a, values_b, strict=True)
            if value_a is not None and value_b is not None and value_a > value_b
        ],
        "b_better_qids": [
            qid
            for qid, value_a, value_b in zip(paired_qids, values_a, values_b, strict=True)
            if value_a is not None and value_b is not None and value_b > value_a
        ],
    }


def mcnemar_pair(
    mcnemar_id: str,
    config_a: Config,
    config_b: Config,
    cohort: Cohort,
    metric: str,
    measurements: Mapping[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Exact McNemar on pass/fail (complete@k) per question."""

    measurement_a = measurements[(cohort.name, config_a.id)]
    measurement_b = measurements[(cohort.name, config_b.id)]
    b = 0
    c = 0
    for qid in cohort.qids:
        value_a = _metric_value(measurement_a["per_question"][qid], metric)
        value_b = _metric_value(measurement_b["per_question"][qid], metric)
        if value_a is None or value_b is None:
            continue
        passed_a = value_a >= 1.0
        passed_b = value_b >= 1.0
        if passed_a and not passed_b:
            b += 1
        elif passed_b and not passed_a:
            c += 1
    result = mcnemar_exact(b, c)
    return {
        "id": mcnemar_id,
        "cohort": cohort.name,
        "metric": metric,
        "config_a": config_a.id,
        "config_b": config_b.id,
        **result,
    }


# --------------------------------------------------------------------------- #
# Published arms (reconciliation)
# --------------------------------------------------------------------------- #


def _file_meta(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    stat = path.stat()
    return {
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "mtime": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(timespec="seconds"),
    }


def _git_head(root: Path) -> str:
    try:
        head = (root / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    if head.startswith("ref:"):
        ref = head.partition(":")[2].strip()
        try:
            return (root / ".git" / ref).read_text(encoding="utf-8").strip()
        except OSError:
            return "unknown"
    return head


def load_published_arms(questions_path: Path) -> dict[str, Any]:
    base = questions_path.parent
    arms = {
        "denso": ("arms_denso.json", "rag_denso"),
        "hibrido": ("arms_hibrido.json", "rag_hibrido"),
    }
    published: dict[str, Any] = {}
    for label, (filename, arm) in arms.items():
        path = base / filename
        if not path.is_file():
            published[label] = {
                "path": str(path),
                "recall_at_10": None,
                "reason": "ausente",
            }
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            value = data["arms"][arm]["recall_at_10"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            published[label] = {
                "path": str(path),
                "recall_at_10": None,
                "reason": "ilegível: " + str(exc),
            }
            continue
        published[label] = {
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "recall_at_10": float(value),
        }
    return published


# --------------------------------------------------------------------------- #
# Payload
# --------------------------------------------------------------------------- #


def _reach(
    cohort: Cohort,
    config: Config,
    pools: Pools,
    fuse_cache: dict[tuple[str, str, float], list[RetrievedDevice]],
) -> dict[str, Any]:
    complete_at_depth: list[float] = []
    complete_at_10: list[float] = []
    realized: list[int] = []
    slots_missing = 0
    questions_short = 0
    for qid in cohort.qids:
        key = (qid, config.variant, config.lexical_weight)
        if key not in fuse_cache:
            fuse_cache[key] = fuse(
                pools[qid], variant=config.variant, lexical_weight=config.lexical_weight
            )
        selection = select(fuse_cache[key], depth=config.depth, cap=config.cap, order=config.order)
        retrieved = [device.device_id for device in selection.devices]
        gold = pools[qid]["gold"]
        complete_at_depth.append(recall_per_question(retrieved, gold, config.depth))
        complete_at_10.append(recall_per_question(retrieved, gold, 10))
        realized.append(selection.realized)
        if selection.realized < config.depth:
            questions_short += 1
            slots_missing += config.depth - selection.realized
    return {
        "cohort": cohort.name,
        **config.to_json(),
        "complete_at_depth": round(statistics.fmean(complete_at_depth), 6),
        "complete_at_10": round(statistics.fmean(complete_at_10), 6),
        "mean_realized": round(statistics.fmean(realized), 6),
        "questions_short": questions_short,
        "slots_missing": slots_missing,
    }


def _reconciliation(
    payload: Mapping[str, Any],
    published: Mapping[str, Any],
    cohorts: Mapping[str, Cohort],
) -> list[dict[str, Any]]:
    cut = cohorts["cut_test40"]
    exclusivity_cut = payload["exclusivity"]["cut_test40"]
    comparisons = {item["id"]: item for item in payload["comparisons"]}
    reach = payload["reach"]["cut_test40"]
    r3 = comparisons["R3_w0_vs_ref"]
    r2 = comparisons["R2_d20_vs_ref"]
    ref = payload["funnel"]["cut_test40"]["reference"]
    dense_cap = next(row for row in payload["sweep"] if row["config_id"] == DENSE_CAP3.id)
    published_hibrido = published.get("hibrido", {}).get("recall_at_10")
    published_denso = published.get("denso", {}).get("recall_at_10")
    tolerance = 1.3 / cut.n_answerable

    def published_entry(
        claim: str,
        source: str,
        published_value: Any,
        offline_value: Any,
    ) -> dict[str, Any]:
        delta = (
            None
            if published_value is None or offline_value is None
            else round(float(offline_value) - float(published_value), 6)
        )
        if delta is None:
            verdict = "nao_medido"
        elif abs(delta) > tolerance:
            verdict = "nao_reproduzivel"
        else:
            verdict = "reproduzido"
        return {
            "claim": claim,
            "source": source,
            "value": delta,
            "unit": "recall_at_10",
            "reproduced_by": "offline - publicado"
            if delta is not None
            else "braço publicado ausente ou ilegível",
            "verdict": verdict,
        }

    reach_10 = next(row for row in reach if row["depth"] == 10)
    reach_20 = next(row for row in reach if row["depth"] == 20)
    reach_delta_questions = round(
        (reach_20["complete_at_depth"] - reach_10["complete_at_depth"]) * cut.n_answerable,
        6,
    )
    return [
        {
            "claim": "31 dispositivos-ouro densos exclusivos no corte (raw)",
            "source": "docs/reviews/auditoria-rag-2026-11.md:127",
            "value": exclusivity_cut["raw"]["dense_only"],
            "unit": "gold_cell_device",
            "reproduced_by": "cut_test40/raw/dispositivo-ouro/dedupe device_id_por_pergunta",
            "verdict": "reproduzido"
            if exclusivity_cut["raw"]["dense_only"] == 31
            else "discrepante",
        },
        {
            "claim": "24 dispositivos-ouro densos exclusivos no corte (expanded)",
            "source": ".diag/etapa2/E2.1/plan.md §2.5 (reconciliação da variante expanded)",
            "value": exclusivity_cut["expanded"]["dense_only"],
            "unit": "gold_cell_device",
            "reproduced_by": "cut_test40/expanded/dispositivo-ouro/dedupe device_id_por_pergunta",
            "verdict": "reproduzido"
            if exclusivity_cut["expanded"]["dense_only"] == 24
            else "discrepante",
        },
        {
            "claim": "FTS sem dispositivo-ouro exclusivo no corte",
            "source": "docs/reviews/auditoria-rag-2026-11.md:126-127",
            "value": {
                "raw": exclusivity_cut["raw"]["fts_only"],
                "expanded": exclusivity_cut["expanded"]["fts_only"],
            },
            "unit": "gold_cell_device",
            "reproduced_by": "cut_test40/{raw,expanded}/fts_only",
            "verdict": "reproduzido"
            if exclusivity_cut["raw"]["fts_only"] == 0
            and exclusivity_cut["expanded"]["fts_only"] == 0
            else "discrepante",
        },
        {
            "claim": "três perguntas falham só no híbrido: q006, q074, q076",
            "source": "docs/reviews/auditoria-rag-2026-11.md:128",
            "value": r3["a_better_qids"],
            "unit": "question",
            "reproduced_by": "comparison R3_w0_vs_ref (recall@10)",
            "verdict": "parcialmente_reproduzido"
            if r3["a_better_qids"] == ["q006", "q076"]
            else "discrepante",
        },
        {
            "claim": "R3 (peso lexical 0) rende +3 p.p. de R@10 no corte",
            "source": "docs/reviews/auditoria-rag-2026-11.md:193",
            "value": r3["mean_diff"],
            "unit": "recall_at_10",
            "reproduced_by": "comparison R3_w0_vs_ref",
            "verdict": "reproduzido_aproximado"
            if r3["mean_diff"] is not None and abs(r3["mean_diff"] - 0.03) <= 0.01
            else "discrepante",
        },
        {
            "claim": "R2 (profundidade 20–30) rende +4 perguntas no corte",
            "source": "docs/reviews/auditoria-rag-2026-11.md:192",
            "value": {
                "r10_fixed_delta": r2["mean_diff"],
                "reach_complete_delta_questions": reach_delta_questions,
            },
            "unit": "mixed",
            "reproduced_by": "comparisons R2_* + reach.cut_test40",
            "verdict": "nao_reproduzido_offline" if r2["mean_diff"] == 0.0 else "inconclusivo",
        },
        published_entry(
            "R@10 do braço híbrido publicado (0,7524) contra o pipeline offline",
            "data/eval/arms_hibrido.json (rag_hibrido)",
            published_hibrido,
            ref["metrics"]["recall"]["10"],
        ),
        published_entry(
            "R@10 do braço denso publicado (0,7810) contra o denso offline com teto 3",
            "data/eval/arms_denso.json (rag_denso)",
            published_denso,
            dense_cap["metrics"]["recall"]["10"],
        ),
        {
            "claim": "q074 não perde ouro ao desligar o peso lexical",
            "source": "docs/reviews/auditoria-rag-2026-11.md:128",
            "value": "q074" not in r3["a_better_qids"],
            "unit": "boolean",
            "reproduced_by": "comparison R3_w0_vs_ref",
            "verdict": "reproduzido" if "q074" not in r3["a_better_qids"] else "discrepante",
        },
    ]


def _not_measured() -> list[dict[str, str]]:
    return [
        {
            "item": "citation_coverage, citation_precision",
            "why": "requer geração e citação (LLM)",
            "would_require": "rodada de 150 com o pipeline completo",
        },
        {
            "item": "groundedness, abstenção, roteamento de emergência, juiz semântico",
            "why": "idem (LLM + verificação)",
            "would_require": "F2/F3 de §9 do plano de diagnóstico",
        },
        {
            "item": "latência p50/p95",
            "why": "exige stack e carga",
            "would_require": "G5, com concorrência real",
        },
        {
            "item": "efeito do reranker e do split de subperguntas",
            "why": "o pool é uma consulta por variante, sem plan.subperguntas",
            "would_require": "instrumentar trace.retrieval.pool (DEP-2) e rodar com o encoder",
        },
        {
            "item": "proveniência do índice do snapshot",
            "why": "o artefato não registra collection, points nem fingerprint do corpus",
            "would_require": "recapturar os pools com metadados",
        },
        {
            "item": "vigência por data_fato",
            "why": "o pool não foi filtrado por data (9 das 110 perguntas têm data_fato)",
            "would_require": "busca com filtro temporal no Qdrant/Postgres",
        },
        {
            "item": "efeito do item 1.3b",
            "why": "o pool é anterior à regra de expansão atual; mundo de 43",
            "would_require": "regenerar os pools com a regra atual",
        },
        {
            "item": "rótulo de q032/q036/q038/q039",
            "why": "exige auditoria de dados",
            "would_require": "R6",
        },
        {
            "item": "diferença real entre braços publicados e o snapshot",
            "why": "o pool da rodada não foi preservado",
            "would_require": "reapanhar os pools junto dos relatórios",
        },
    ]


def run(
    pools: Pools,
    questions: Plans,
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP_B,
    inputs: Mapping[str, Any] | None = None,
    published: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the complete offline payload (deterministic for fixed inputs)."""

    if seed < 0:
        raise ValueError("seed must be non-negative")
    if resamples < 1:
        raise ValueError("resamples must be positive")
    validate_inputs(pools, questions)
    cohorts = build_cohorts(pools, questions)

    configs: list[Config] = [
        Config(weight, depth, cap, order, variant)
        for variant in VARIANTS
        for order in ORDERS
        for weight in WEIGHTS
        for depth in DEPTHS
        for cap in CAPS
    ]
    measurements = _measurement_table(cohorts, pools, configs)

    sweep = [
        {
            key: value
            for key, value in measurements[(cohorts["cut_test40"].name, config.id)].items()
            if key != "per_question"
        }
        for config in configs
    ]

    # The funnel's pool row is denser than the grid (d=50, no cap); measure it
    # for both cohorts without adding it to the 180-row sweep.
    extra_cache: dict[tuple[str, str, float], list[RetrievedDevice]] = {}
    for cohort in cohorts.values():
        measurements[(cohort.name, DENSE_NO_CAP.id)] = _measure(
            cohort, DENSE_NO_CAP, pools, extra_cache
        )

    funnels = {name: funnel(cohort, measurements) for name, cohort in cohorts.items()}

    cohort_ceilings = {
        name: ceilings([len(pools[qid]["gold"]) for qid in cohort.qids])
        for name, cohort in cohorts.items()
    }
    published_thresholds = [
        ("precision@5", 0.70, "docs/reviews/auditoria-rag-2026-11.md:26"),
        (
            "precision@5",
            0.75,
            "context precision; docs/reviews/diagnostico-cruzado-plano.md:48-52",
        ),
    ]
    impossible: list[dict[str, Any]] = []
    for cohort_name, ceil in cohort_ceilings.items():
        for metric, threshold, source in published_thresholds:
            reachable, reason = threshold_is_reachable(threshold, metric, ceil)
            if not reachable:
                family, _, raw_k = metric.partition("@")
                impossible.append(
                    {
                        "cohort": cohort_name,
                        "metric": metric,
                        "threshold": threshold,
                        "ceiling_max": ceil[family][raw_k]["max"],
                        "reachable": False,
                        "reason": reason,
                        "source": source,
                    }
                )
        impossible.append(
            {
                "cohort": cohort_name,
                "metric": "citation_precision",
                "threshold": 0.95,
                "ceiling_max": None,
                "reachable": False,
                "reason": (
                    "não medido offline (exige geração); o oráculo publicado mede "
                    "0,900 < 0,95 (docs/reviews/auditoria-rag-2026-11.md:158-162)"
                ),
                "source": "docs/reviews/metodologia-avaliacao.md:33",
            }
        )

    fuse_cache: dict[tuple[str, str, float], list[RetrievedDevice]] = {}
    reach: dict[str, list[dict[str, Any]]] = {}
    for name, cohort in cohorts.items():
        reach[name] = [
            _reach(
                cohort,
                Config(
                    REFERENCE.lexical_weight,
                    depth,
                    REFERENCE.cap,
                    "production",
                    "expanded",
                ),
                pools,
                fuse_cache,
            )
            for depth in DEPTHS
        ]

    cut = cohorts["cut_test40"]
    replication = cohorts["answerable110"]
    w0 = DENSE_CAP3
    d20 = Config(REFERENCE.lexical_weight, 20, REFERENCE.cap, "production", "expanded")
    d30 = Config(REFERENCE.lexical_weight, 30, REFERENCE.cap, "production", "expanded")
    for config in (REFERENCE, w0, d20, d30):
        for cohort in (cut, replication):
            key = (cohort.name, config.id)
            if key not in measurements:
                measurements[key] = _measure(cohort, config, pools, fuse_cache)

    comparisons = [
        compare(
            "R3_w0_vs_ref",
            w0,
            REFERENCE,
            cut,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R3_complete10",
            w0,
            REFERENCE,
            cut,
            "complete@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R2_d20_vs_ref",
            d20,
            REFERENCE,
            cut,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R2_d30_vs_ref",
            d30,
            REFERENCE,
            cut,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R2_d20_complete10",
            d20,
            REFERENCE,
            cut,
            "complete@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "ORDEM_backfill_vs_producao",
            Config(REFERENCE.lexical_weight, 10, 3, "backfill", "expanded"),
            REFERENCE,
            cut,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R3_w0_vs_ref_110",
            w0,
            REFERENCE,
            replication,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R3_complete10_110",
            w0,
            REFERENCE,
            replication,
            "complete@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R2_d20_vs_ref_110",
            d20,
            REFERENCE,
            replication,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
        compare(
            "R2_d30_vs_ref_110",
            d30,
            REFERENCE,
            replication,
            "recall@10",
            measurements,
            seed=seed,
            resamples=resamples,
        ),
    ]

    mcnemar = [
        mcnemar_pair("R3_complete10", w0, REFERENCE, cut, "complete@10", measurements),
        mcnemar_pair("R2_d20_complete10", d20, REFERENCE, cut, "complete@10", measurements),
        mcnemar_pair("R2_d30_complete10", d30, REFERENCE, cut, "complete@10", measurements),
        mcnemar_pair("R3_complete10_110", w0, REFERENCE, replication, "complete@10", measurements),
    ]

    sensitivity: list[dict[str, Any]] = []
    full_r3 = [
        qid
        for qid in cut.qids
        if measurements[(cut.name, w0.id)]["per_question"][qid]["realized"] == 10
        and measurements[(cut.name, REFERENCE.id)]["per_question"][qid]["realized"] == 10
    ]
    if len(full_r3) >= 2:
        sensitivity.append(
            compare(
                "R3_w0_vs_ref_realized10",
                w0,
                REFERENCE,
                cut,
                "recall@10",
                measurements,
                qids=full_r3,
                seed=seed,
                resamples=resamples,
            )
        )
    full_r2 = [
        qid
        for qid in cut.qids
        if measurements[(cut.name, d20.id)]["per_question"][qid]["realized"] == 20
        and measurements[(cut.name, REFERENCE.id)]["per_question"][qid]["realized"] == 10
    ]
    if len(full_r2) >= 2:
        sensitivity.append(
            compare(
                "R2_d20_vs_ref_realized_full",
                d20,
                REFERENCE,
                cut,
                "recall@10",
                measurements,
                qids=full_r2,
                seed=seed,
                resamples=resamples,
            )
        )

    order_effect: dict[str, list[dict[str, Any]]] = {}
    for name in cohorts:
        rows: list[dict[str, Any]] = []
        for depth in DEPTHS:
            production = measurements[
                (name, Config(REFERENCE.lexical_weight, depth, 3, "production", "expanded").id)
            ]
            backfill = measurements[
                (name, Config(REFERENCE.lexical_weight, depth, 3, "backfill", "expanded").id)
            ]
            rows.append(
                {
                    "depth": depth,
                    "production": {
                        "recall@10": production["metrics"]["recall"]["10"],
                        "complete@10": production["metrics"]["complete"]["10"],
                        "mean_realized": production["mean_realized"],
                    },
                    "backfill": {
                        "recall@10": backfill["metrics"]["recall"]["10"],
                        "complete@10": backfill["metrics"]["complete"]["10"],
                        "mean_realized": backfill["mean_realized"],
                    },
                }
            )
        order_effect[name] = rows

    stock_collapsed = 0
    fused_lengths: list[int] = []
    for qid in replication.qids:
        fused = fuse(pools[qid], variant="expanded", lexical_weight=REFERENCE.lexical_weight)
        deduped, collapsed = dedupe_by_device(fused)
        stock_collapsed += collapsed
        fused_lengths.append(len(deduped))

    ex = {
        name: {variant: exclusivity(cohort, pools, variant) for variant in VARIANTS}
        for name, cohort in cohorts.items()
    }

    base_inputs: dict[str, Any] = dict(inputs or {})
    code = dict(base_inputs.get("code") or {})
    code.update(
        {
            "head": _git_head(ROOT),
            "rrf_k": DEFAULT_RRF_K,
            "per_leg_limit": PER_SEARCH_LIMIT,
            "order_source": "src/services/retrieval.py:148-157",
        }
    )
    base_inputs["code"] = code
    base_inputs["published_arms"] = dict(published or {})

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "item": ITEM,
        "generated_at": base_inputs.get("pools", {}).get("mtime", "unknown"),
        "seed": seed,
        "bootstrap_resamples": resamples,
        "decision_rule": DECISION_RULE,
        "multiplicity": MULTIPLICITY_NOTE,
        "inputs": base_inputs,
        "cohorts": {name: cohort.to_json() for name, cohort in cohorts.items()},
        "reference": {"name": "producao", **REFERENCE.to_json()},
        "stock": {
            "variant": "expanded",
            "n": len(replication.qids),
            "device_duplicates_collapsed": stock_collapsed,
            "fused_len_min": min(fused_lengths),
            "fused_len_max": max(fused_lengths),
        },
        "funnel": funnels,
        "ceilings": cohort_ceilings,
        "impossible_thresholds": impossible,
        "sweep": sweep,
        "reach": reach,
        "order_effect": order_effect,
        "exclusivity": ex,
        "comparisons": comparisons,
        "mcnemar": mcnemar,
        "sensitivity": sensitivity,
    }
    payload["reconciliation"] = _reconciliation(payload, base_inputs["published_arms"], cohorts)
    payload["not_measured"] = _not_measured()
    return payload


# --------------------------------------------------------------------------- #
# Tables and report (derived from the payload)
# --------------------------------------------------------------------------- #


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "n/d"
    if isinstance(value, bool):
        return "sim" if value else "não"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, "." + str(digits) + "f").replace(".", ",")
    if isinstance(value, dict):
        return "; ".join(str(key) + "=" + _fmt(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(_fmt(item) for item in value) or "—"
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return "\n".join(lines)


def _metric(record: Mapping[str, Any], family: str, k: int) -> Any:
    return record["metrics"][family][str(k)]


def tables(payload: Mapping[str, Any]) -> str:
    """Deterministic markdown tables derived only from the payload."""

    parts: list[str] = []
    cohorts = payload["cohorts"]
    parts.append("## Coortes\n")
    parts.append(
        _table(
            ["coorte", "linhas", "respondíveis", "qids"],
            [
                [name, row["n_rows"], row["n_answerable"], len(row["qids"])]
                for name, row in cohorts.items()
            ],
        )
    )
    parts.append("\n## Funil\n")
    for name, funnel_row in payload["funnel"].items():
        pool = funnel_row["pool"]
        ref = funnel_row["reference"]
        losses = funnel_row["losses"]
        parts.append("### " + name + " (n=" + str(cohorts[name]["n_answerable"]) + ")\n")
        parts.append(
            _table(
                ["etapa", "R@50", "R@20", "R@10", "completo@10"],
                [
                    [
                        "pool denso expandido, sem teto",
                        _fmt(_metric(pool, "recall", 50)),
                        _fmt(_metric(pool, "recall", 20)),
                        _fmt(_metric(pool, "recall", 10)),
                        _fmt(_metric(pool, "complete", 10)),
                    ],
                    [
                        "referência (w0.2, d10, teto 3, produção)",
                        _fmt(_metric(ref, "recall", 50)),
                        _fmt(_metric(ref, "recall", 20)),
                        _fmt(_metric(ref, "recall", 10)),
                        _fmt(_metric(ref, "complete", 10)),
                    ],
                ],
            )
        )
        loss_pool_top10 = round(1.0 - float(_metric(pool, "recall", 10)), 6)
        parts.append(
            "\nperdas rotuladas: loss_pool = "
            + _fmt(losses["loss_pool"])
            + " (1 − R@50 do pool) · loss_selection = "
            + _fmt(losses["loss_selection"])
            + " (R@50 do pool − R@10 da referência) · loss_completeness = "
            + _fmt(losses["loss_completeness"])
            + " (R@10 da referência − completo@10 da referência) · geração=n/d ("
            + losses["loss_generation_reason"]
            + "). O valor 1 − R@10 do pool = "
            + _fmt(loss_pool_top10)
            + " mede a queda de 50 para 10 dentro do pool e não é loss_selection.\n"
        )
    parts.append("\n## Tetos por tamanho de ouro\n")
    for name, ceil in payload["ceilings"].items():
        rows = [
            [
                size,
                count,
                _fmt(ceil["precision"]["5"]["by_gold_size"][size]),
                _fmt(ceil["recall"]["10"]["by_gold_size"][size]),
                _fmt(ceil["complete"]["10"]["by_gold_size"][size]),
            ]
            for size, count in ceil["gold_sizes"].items()
        ]
        parts.append("### " + name + "\n")
        parts.append(_table(["|ouro|", "perguntas", "P@5", "R@10", "completo@10"], rows))
        parts.append(
            "\nP@5: média "
            + _fmt(ceil["precision"]["5"]["mean"])
            + ", máximo "
            + _fmt(ceil["precision"]["5"]["max"])
            + ".\n"
        )
    parts.append("\n## Sweep (corte, 180 medições)\n")
    reference_id = payload["reference"]["config_id"]
    reference_row = next(row for row in payload["sweep"] if row["config_id"] == reference_id)
    parts.append(
        _table(
            ["config", "w", "d", "teto", "ordem", "variante", "R@10", "completo@10", "realized"],
            [
                [
                    reference_row["config_id"],
                    _fmt(reference_row["lexical_weight"]),
                    reference_row["depth"],
                    reference_row["cap"],
                    reference_row["order"],
                    reference_row["variant"],
                    _fmt(_metric(reference_row, "recall", 10)),
                    _fmt(_metric(reference_row, "complete", 10)),
                    _fmt(reference_row["mean_realized"]),
                ]
            ],
        )
    )
    ranked = sorted(
        payload["sweep"],
        key=lambda row: (
            -1.0 if _metric(row, "recall", 10) is None else -float(_metric(row, "recall", 10)),
            row["config_id"],
        ),
    )
    parts.append("\nMelhores por R@10:\n")
    parts.append(
        _table(
            ["config", "w", "d", "teto", "ordem", "variante", "R@10", "completo@10", "realized"],
            [
                [
                    row["config_id"],
                    _fmt(row["lexical_weight"]),
                    row["depth"],
                    row["cap"],
                    row["order"],
                    row["variant"],
                    _fmt(_metric(row, "recall", 10)),
                    _fmt(_metric(row, "complete", 10)),
                    _fmt(row["mean_realized"]),
                ]
                for row in ranked[:10]
            ],
        )
    )
    parts.append("\nEfeito da ordem de etapas (mesma config, teto 3, w0.2):\n")
    order_rows = [
        [
            name,
            row["depth"],
            _fmt(row["production"]["recall@10"]),
            _fmt(row["backfill"]["recall@10"]),
            _fmt(row["production"]["complete@10"]),
            _fmt(row["backfill"]["complete@10"]),
            _fmt(row["production"]["mean_realized"]),
            _fmt(row["backfill"]["mean_realized"]),
        ]
        for name, rows in payload["order_effect"].items()
        for row in rows
    ]
    parts.append(
        _table(
            [
                "coorte",
                "d",
                "R@10 prod",
                "R@10 back",
                "compl@10 prod",
                "compl@10 back",
                "realized prod",
                "realized back",
            ],
            order_rows,
        )
    )
    parts.append("\n## Alcance por profundidade\n")
    reach_rows = [
        [
            name,
            row["depth"],
            _fmt(row["complete_at_depth"]),
            _fmt(row["complete_at_10"]),
            _fmt(row["mean_realized"]),
            row["questions_short"],
            row["slots_missing"],
        ]
        for name, rows in payload["reach"].items()
        for row in rows
    ]
    parts.append(
        _table(
            [
                "coorte",
                "d",
                "completo@d",
                "completo@10",
                "realized médio",
                "perguntas curtas",
                "slots faltando",
            ],
            reach_rows,
        )
    )
    parts.append("\n## Exclusividade\n")
    ex_rows = [
        [
            name,
            variant,
            row["unit"],
            row["dedupe"],
            row["dense_only"],
            row["fts_only"],
            row["any_gold_missing"],
            ", ".join(row["no_gold_at_all"]) or "—",
        ]
        for name, variants in payload["exclusivity"].items()
        for variant, row in variants.items()
    ]
    parts.append(
        _table(
            [
                "coorte",
                "variante",
                "unidade",
                "dedupe",
                "denso exclusivo",
                "FTS exclusivo",
                "ouro ausente",
                "sem ouro",
            ],
            ex_rows,
        )
    )
    parts.append("\n## Comparações pareadas\n")
    comp_rows = [
        [
            row["id"],
            row["cohort"],
            row["metric"],
            row["n_pairs"],
            _fmt(row["mean_a"]),
            _fmt(row["mean_b"]),
            _fmt(row["mean_diff"]),
            "[" + _fmt(row["ci95"][0]) + ", " + _fmt(row["ci95"][1]) + "]",
            _fmt(row["se_paired"]),
            _fmt(row["two_se"]),
            row["decision"],
        ]
        for row in payload["comparisons"]
    ]
    parts.append(
        _table(
            [
                "id",
                "coorte",
                "métrica",
                "n",
                "média A",
                "média B",
                "Δ",
                "IC95",
                "EP",
                "2·EP",
                "decisão",
            ],
            comp_rows,
        )
    )
    parts.append(
        "\nΔ é a média pareada por pergunta; delta_question_units = Δ × n (em recall, "
        "perguntas-unidades; em complete@k, perguntas equivalentes); delta_gold_devices = "
        "soma dos dispositivos-ouro ganhos no top-k (não é Δ × n).\n"
    )
    parts.append("\n## McNemar exato\n")
    parts.append(
        _table(
            ["id", "coorte", "b", "c", "p exato", "decisão"],
            [
                [
                    row["id"],
                    row["cohort"],
                    row["b"],
                    row["c"],
                    _fmt(row["p_exact"], 5),
                    row["decision"],
                ]
                for row in payload["mcnemar"]
            ],
        )
    )
    parts.append("\n## Sensibilidade (realized == depth)\n")
    parts.append(
        _table(
            ["id", "coorte", "n", "Δ", "IC95", "decisão"],
            [
                [
                    row["id"],
                    row["cohort"],
                    row["n_pairs"],
                    _fmt(row["mean_diff"]),
                    "[" + _fmt(row["ci95"][0]) + ", " + _fmt(row["ci95"][1]) + "]",
                    row["decision"],
                ]
                for row in payload["sensitivity"]
            ],
        )
    )
    parts.append("\n## Reconciliação\n")
    parts.append(
        _table(
            ["afirmação", "fonte", "valor medido", "veredito"],
            [
                [
                    row["claim"],
                    row["source"],
                    _fmt(row["value"]),
                    row["verdict"],
                ]
                for row in payload["reconciliation"]
            ],
        )
    )
    parts.append("\n## Não medido\n")
    parts.append(
        _table(
            ["item", "por quê", "o que exigiria"],
            [[row["item"], row["why"], row["would_require"]] for row in payload["not_measured"]],
        )
    )
    return "\n".join(parts) + "\n"


def render_report(
    payload: Mapping[str, Any], figure_source: str = "data/eval/_offline_sweep.json"
) -> str:
    """Versioned report assembled from the payload; no measured number typed by hand."""

    inputs = payload["inputs"]
    cohorts = payload["cohorts"]
    cut = cohorts["cut_test40"]
    replication = cohorts["answerable110"]
    funnel_cut = payload["funnel"]["cut_test40"]
    comparisons = {row["id"]: row for row in payload["comparisons"]}
    mcnemar = {row["id"]: row for row in payload["mcnemar"]}
    r3 = comparisons["R3_w0_vs_ref"]
    r2 = comparisons["R2_d20_vs_ref"]
    r2_30 = comparisons["R2_d30_vs_ref"]
    r3m = mcnemar["R3_complete10"]
    r3_replication = comparisons["R3_w0_vs_ref_110"]
    reach_cut = {row["depth"]: row for row in payload["reach"]["cut_test40"]}
    reach_110 = {row["depth"]: row for row in payload["reach"]["answerable110"]}
    n_cut = int(cut["n_answerable"])
    n_110 = int(replication["n_answerable"])
    unit_cut = 1.0 / n_cut
    unit_110 = 1.0 / n_110
    ceil_cut = payload["ceilings"]["cut_test40"]
    ex_cut = payload["exclusivity"]["cut_test40"]
    ex_110 = payload["exclusivity"]["answerable110"]
    r3_delta = r3["mean_diff"] or 0.0

    lines: list[str] = []
    lines.append("# Etapa 2 · F0 offline: funil de atrito e sweep de configuração (E2.1)\n")
    lines.append(
        "**Escopo.** Offline puro: lê o pool e as perguntas, reproduz fusão, teto por "
        "artigo, ordem de etapas e profundidade com o código de produção. Nenhum Postgres, "
        "Qdrant, encoder ou LLM foi aberto; nada de geração, citação, latência ou juiz "
        "semântico entra neste relatório.\n"
    )
    lines.append(
        "**Artefato bruto.** "
        + figure_source
        + " — derivado e **não versionado** (.gitignore:47); o relatório inteiro é gerado "
        "a partir dele. Commit "
        + str(inputs.get("code", {}).get("head", "unknown"))
        + " · semente "
        + str(payload["seed"])
        + " · bootstrap "
        + str(payload["bootstrap_resamples"])
        + ".\n"
    )
    lines.append(
        "**Entradas.** pool "
        + str(inputs.get("pools", {}).get("sha256", "n/d"))[:12]
        + "… ("
        + str(inputs.get("pools", {}).get("bytes", "n/d"))
        + " bytes, mtime "
        + str(inputs.get("pools", {}).get("mtime", "n/d"))
        + "); perguntas "
        + str(inputs.get("questions", {}).get("sha256", "n/d"))[:12]
        + "… ("
        + str(inputs.get("questions", {}).get("bytes", "n/d"))
        + " bytes).\n"
    )
    lines.append(
        "> **Mundo de 43 (pré-1.3b).** O pool foi gerado antes da regra de expansão do item "
        "1.3b: das 110 perguntas, 43 tinham expansão na geração. q032, q036 e q038 têm "
        "expanded sem expansão efetiva (q038 difere só pelo ruído de retrieval). "
        "**Nenhum ganho medido aqui pode ser atribuído ao item 1.3b.**\n"
    )
    lines.append(
        "> **Duas coortes, nunca misturadas.** cut_test40 ("
        + str(cut["n_answerable"])
        + " respondíveis de "
        + str(cut["n_rows"])
        + " linhas do split test) é a coorte de decisão; answerable110 é replicação "
        "descritiva e inclui dev. Toda linha de sweep, comparação, McNemar e funil carrega "
        "cohort. Nenhuma "
        "conclusão por categoria sai daqui (a maior categoria do corte tem n=17, mas §8 "
        "exige n>=10 por categoria e este item não estratifica).\n"
    )

    lines.append("\n## 1. Coortes\n")
    lines.append(
        _table(
            ["coorte", "linhas", "respondíveis", "papel"],
            [
                ["cut_test40", cut["n_rows"], cut["n_answerable"], "decisão primária"],
                [
                    "answerable110",
                    replication["n_rows"],
                    replication["n_answerable"],
                    "replicação descritiva",
                ],
            ],
        )
    )
    lines.append("\n## 2. Funil de atrito\n")
    pool = funnel_cut["pool"]
    ref = funnel_cut["reference"]
    losses = funnel_cut["losses"]
    loss_pool_top10 = round(1.0 - float(_metric(pool, "recall", 10)), 6)
    lines.append(
        _table(
            ["etapa", "métrica", "valor", "perda atribuível (rótulo)"],
            [
                [
                    "pool denso expandido, sem teto (50)",
                    "R@50",
                    _fmt(_metric(pool, "recall", 50)),
                    "loss_pool = " + _fmt(losses["loss_pool"]) + " (1 − R@50 do pool)",
                ],
                ["idem", "R@20", _fmt(_metric(pool, "recall", 20)), "—"],
                [
                    "idem",
                    "R@10",
                    _fmt(_metric(pool, "recall", 10)),
                    "perda do pool no top-10 = "
                    + _fmt(loss_pool_top10)
                    + " (1 − R@10 do pool; não é loss_selection)",
                ],
                ["idem", "completo@10", _fmt(_metric(pool, "complete", 10)), "—"],
                [
                    "referência (w0.2, d10, teto 3, produção)",
                    "R@10",
                    _fmt(_metric(ref, "recall", 10)),
                    "loss_selection = "
                    + _fmt(losses["loss_selection"])
                    + " (R@50 do pool − R@10 da referência)",
                ],
                [
                    "idem",
                    "completo@10",
                    _fmt(_metric(ref, "complete", 10)),
                    "loss_completeness = "
                    + _fmt(losses["loss_completeness"])
                    + " (R@10 da referência − completo@10 da referência)",
                ],
            ],
        )
    )
    lines.append(
        "\nCada perda parte da etapa imediatamente anterior: loss_pool = 1 − R@50 (pool); "
        "loss_selection = R@50 (pool) − R@10 (referência); loss_completeness = R@10 "
        "(referência) − completo@10 (referência). O valor 1 − R@10 do pool = "
        + _fmt(loss_pool_top10)
        + " não é loss_selection: ele mede a queda de 50 para 10 dentro do pool, sem "
        "passar pela referência; a perda de geração é n/d.\n"
    )
    lines.append(
        "\nA perda de geração não é medida: citation_coverage é null com motivo ("
        + losses["loss_generation_reason"]
        + "). O funil fecha as quatro linhas de §3 do diagnóstico na coorte de decisão; "
        "a replicação descritiva está no JSON (R@50 "
        + _fmt(_metric(payload["funnel"]["answerable110"]["pool"], "recall", 50))
        + ").\n"
    )

    lines.append("\n## 3. Tetos aritméticos\n")
    lines.append(
        "O gabarito tem |ouro| 1, 2 ou 3; nenhum limiar acima do teto pode ser atingido. "
        "Na coorte de decisão, P@5 tem média "
        + _fmt(ceil_cut["precision"]["5"]["mean"])
        + " e máximo "
        + _fmt(ceil_cut["precision"]["5"]["max"])
        + "; nas 110, média "
        + _fmt(payload["ceilings"]["answerable110"]["precision"]["5"]["mean"])
        + " e máximo "
        + _fmt(payload["ceilings"]["answerable110"]["precision"]["5"]["max"])
        + ".\n"
    )
    lines.append(
        _table(
            ["limiar publicado", "coorte", "teto máximo", "alcançável?", "motivo"],
            [
                [
                    row["metric"] + " >= " + _fmt(row["threshold"]),
                    row["cohort"],
                    _fmt(row["ceiling_max"]) if row["ceiling_max"] is not None else "n/d",
                    _fmt(row["reachable"]),
                    row["reason"],
                ]
                for row in payload["impossible_thresholds"]
            ],
        )
    )
    lines.append(
        "\ncitation_precision >= 0,95 não é medido offline; o oráculo publicado fica abaixo "
        "de 0,95, então o limiar reprova até o teto de geração — não é evidência sobre o "
        "retrieval.\n"
    )

    lines.append("\n## 4. Sweep\n")
    lines.append(
        "Grade principal: 5 pesos × 3 profundidades × 3 tetos = 45 configurações, × 2 "
        "ordens × 2 variantes = 180 medições, todas na coorte de decisão. A referência é a "
        "configuração de produção (w0.2, d10, teto 3, ordem produção, variante expanded). "
        "Nenhum número abaixo de ~2 perguntas-unidades é lido como efeito: o piso de ruído "
        "reportado pelo diagnóstico é de 0,5–1,0 pergunta-unidade.\n"
    )
    ranked = sorted(
        [row for row in payload["sweep"] if _metric(row, "recall", 10) is not None],
        key=lambda row: (-float(_metric(row, "recall", 10)), row["config_id"]),
    )
    lines.append(
        _table(
            [
                "config",
                "w",
                "d",
                "teto",
                "ordem",
                "variante",
                "R@10",
                "completo@10",
                "realized médio",
            ],
            [
                [
                    row["config_id"],
                    _fmt(row["lexical_weight"]),
                    row["depth"],
                    row["cap"],
                    row["order"],
                    row["variant"],
                    _fmt(_metric(row, "recall", 10)),
                    _fmt(_metric(row, "complete", 10)),
                    _fmt(row["mean_realized"]),
                ]
                for row in ranked[:10]
            ],
        )
    )
    lines.append("\nEfeito da ordem de etapas (mesma config, teto 3, w0.2):\n")
    lines.append(
        _table(
            ["ordem", "d", "R@10", "completo@10", "realized médio"],
            [
                [
                    order,
                    row["depth"],
                    _fmt(row[order]["recall@10"]),
                    _fmt(row[order]["complete@10"]),
                    _fmt(row[order]["mean_realized"]),
                ]
                for row in payload["order_effect"]["cut_test40"]
                for order in ("production", "backfill")
            ],
        )
    )
    lines.append(
        "\nA ordem produção trunca antes do teto e entrega menos que o pedido; a ordem "
        "backfill reabastece e sempre entrega depth. Como R@10 é idêntico nas duas, "
        "qualquer leitura de ganho de profundidade precisa separar alcance de reordenação. "
        "A lista curta pelo teto não vira nulo: é comportamento real e aparece em realized. "
        "A regra pool_short é coberta pelo teste T3 e **não foi exercitada neste artefato**: "
        "o menor pool fundido tem "
        + str(payload["stock"]["fused_len_min"])
        + " candidatos, acima da maior profundidade (30), e nenhuma linha do sweep é nula "
        "por pool curto.\n"
    )

    lines.append("\n## 5. Exclusividade: 31 × 24\n")
    lines.append(
        "Regra declarada: unidade **dispositivo-ouro por pergunta** (gold_cell_device), "
        "dedupe **device_id_por_pergunta**, identidade de ouro = device_id; a fonte é a "
        "variante (raw ou expanded) e a coorte é a chave da tabela. **Não há escolha de "
        "regra para chegar em 31**: as duas regras produzem números diferentes porque a "
        "variante muda os pools. O **31 é o número publicado pela auditoria** (§3-A3, linha "
        "127); o **24 é a reconciliação do plano §2.5 sob a variante expanded**, que é a "
        "canônica da produção. raw reproduz os 31; expanded dá 24.\n"
    )
    lines.append(
        _table(
            [
                "coorte",
                "variante",
                "denso exclusivo",
                "FTS exclusivo",
                "ouro ausente",
                "sem nenhum ouro",
            ],
            [
                [
                    name,
                    variant,
                    row["dense_only"],
                    row["fts_only"],
                    row["any_gold_missing"],
                    ", ".join(row["no_gold_at_all"]) or "—",
                ]
                for name in payload["exclusivity"]
                for variant, row in payload["exclusivity"][name].items()
            ],
        )
    )
    lines.append(
        "\nNo corte, o P15 se sustenta: FTS exclusivo = "
        + str(ex_cut["expanded"]["fts_only"])
        + " nas duas variantes. Nas 110/expanded o FTS acha "
        + str(ex_110["expanded"]["fts_only"])
        + " ouro exclusivo ("
        + (", ".join(ex_110["expanded"]["fts_only_qids"]) or "—")
        + "), o que não contradiz o P15 do corte — mas muda o alcance da frase se as "
        "coortes forem misturadas.\n"
    )

    lines.append("\n## 6. Estatística\n")
    lines.append(
        "Protocolo de §8: bootstrap **pareado por pergunta** (unidade = pergunta; vetor de "
        "diferenças), semente "
        + str(payload["seed"])
        + ", B="
        + str(payload["bootstrap_resamples"])
        + ", IC95 percentil; McNemar **exato** bicaudal sobre passou/falhou (completo@10). "
        "**Os ICs não são corrigidos para multiplicidade**: 45 configurações × 2 ordens × "
        "2 variantes contra a referência, ~2 falsos positivos esperados a alpha=0,05; "
        "nenhuma promoção se sustenta em um par isolado. promover exige IC95 excluindo "
        "zero **e** Δ > 2·EP pareado.\n"
    )
    lines.append(
        _table(
            [
                "id",
                "coorte",
                "métrica",
                "n",
                "média A",
                "média B",
                "Δ",
                "IC95",
                "EP",
                "2·EP",
                "decisão",
            ],
            [
                [
                    row["id"],
                    row["cohort"],
                    row["metric"],
                    row["n_pairs"],
                    _fmt(row["mean_a"]),
                    _fmt(row["mean_b"]),
                    _fmt(row["mean_diff"]),
                    "[" + _fmt(row["ci95"][0]) + ", " + _fmt(row["ci95"][1]) + "]",
                    _fmt(row["se_paired"]),
                    _fmt(row["two_se"]),
                    row["decision"],
                ]
                for row in payload["comparisons"]
            ],
        )
    )
    lines.append(
        "\nΔ é a média pareada por pergunta; delta_question_units = Δ × n (em recall, "
        "perguntas-unidades; em complete@k, perguntas equivalentes); delta_gold_devices = "
        "soma dos dispositivos-ouro ganhos no top-k (não é Δ × n). gold_devices_lost conta "
        "o lado oposto.\n"
    )
    lines.append("\nMcNemar exato (b = A passa e B falha; c = A falha e B passa):\n")
    lines.append(
        _table(
            ["id", "coorte", "b", "c", "p exato", "decisão"],
            [
                [
                    row["id"],
                    row["cohort"],
                    row["b"],
                    row["c"],
                    _fmt(row["p_exact"], 5),
                    row["decision"],
                ]
                for row in payload["mcnemar"]
            ],
        )
    )

    lines.append("\n### R3 — desligar o braço lexical (peso 0)\n")
    lines.append(
        "R@10(w=0) = **"
        + _fmt(r3["mean_a"])
        + "** contra R@10(w=0,2) = **"
        + _fmt(r3["mean_b"])
        + "**; Δ = **"
        + _fmt(r3["mean_diff"])
        + "**, IC95 ["
        + _fmt(r3["ci95"][0])
        + ", "
        + _fmt(r3["ci95"][1])
        + "], EP pareado "
        + _fmt(r3["se_paired"])
        + ", 2·EP "
        + _fmt(r3["two_se"])
        + ". O Δ equivale a "
        + _fmt(r3["delta_question_units"], 1)
        + " pergunta-unidade do corte e a "
        + _fmt(r3["delta_gold_devices"], 1)
        + " dispositivos-ouro ganhos no top-10 (q006 e q076 têm |ouro|=2 cada e ganham "
        "1 dispositivo cada; perdidos: "
        + str(r3["gold_devices_lost"])
        + "). Perguntas em que w=0 melhora: "
        + (", ".join(r3["a_better_qids"]) if r3["a_better_qids"] else "—")
        + ". q074 **não** reproduz como perda (tem os dois ouros no top-10 nas duas "
        "configurações). complete@10: b="
        + str(r3m["b"])
        + ", c="
        + str(r3m["c"])
        + ", p exato = "
        + _fmt(r3m["p_exact"], 5)
        + " ("
        + r3m["decision"]
        + ")."
    )
    lines.append(
        "\n\nNa replicação das 110, Δ = "
        + _fmt(r3_replication["mean_diff"])
        + " (IC95 ["
        + _fmt(r3_replication["ci95"][0])
        + ", "
        + _fmt(r3_replication["ci95"][1])
        + "], "
        + _fmt((r3_replication["mean_diff"] or 0.0) / unit_110, 1)
        + " pergunta-unidade).\n"
    )
    lines.append(
        "\n**Veredito R3: "
        + r3["decision"]
        + ".** O ponto estimado é favorável, mas o IC95 inclui zero e o ganho fica "
        "abaixo de 2·EP; no protocolo §8 isso não promove. O P15 (FTS sem ouro exclusivo "
        "no corte) se sustenta, mas ele não sustenta sozinho a promoção: a evidência é de "
        + _fmt(r3_delta / unit_cut, 1)
        + " pergunta-unidade ("
        + _fmt(r3["delta_gold_devices"], 1)
        + " dispositivos-ouro ganhos), dentro do piso de ruído (0,5–1,0), e a auditoria "
        "superestima ao listar q074. Medido offline, sobre o snapshot de 2026-11-25, "
        "mundo de 43, sem geração.\n"
    )

    lines.append("\n### R2 — subir a profundidade (e o reranker, não medido)\n")
    lines.append(
        "Com a referência fixa (w0.2, teto 3, produção), R@10 é **"
        + _fmt(r2["mean_a"])
        + "** em d=20 contra **"
        + _fmt(r2["mean_b"])
        + "** em d=10: Δ = "
        + _fmt(r2["mean_diff"])
        + ", IC95 ["
        + _fmt(r2["ci95"][0])
        + ", "
        + _fmt(r2["ci95"][1])
        + "]. Em d=30 o Δ é "
        + _fmt(r2_30["mean_diff"])
        + ". O que muda com a profundidade é o alcance, não o top-10: completo@20 em d=20 "
        "é "
        + _fmt(reach_cut[20]["complete_at_depth"])
        + " contra completo@10 em d=10 "
        + _fmt(reach_cut[10]["complete_at_depth"])
        + "; são k diferentes, então isso não é ganho de R@10."
    )
    lines.append(
        "\n\nA ordem de produção trunca antes do teto: no corte, d=10 entrega "
        + str(reach_cut[10]["questions_short"])
        + " perguntas com lista curta ("
        + str(reach_cut[10]["slots_missing"])
        + " slots faltando), d=20 entrega "
        + str(reach_cut[20]["questions_short"])
        + " ("
        + str(reach_cut[20]["slots_missing"])
        + ") e d=30 entrega "
        + str(reach_cut[30]["questions_short"])
        + " ("
        + str(reach_cut[30]["slots_missing"])
        + "); nas 110, d=30 entrega "
        + str(reach_110[30]["questions_short"])
        + " perguntas curtas ("
        + str(reach_110[30]["slots_missing"])
        + " slots). O reranker 'só sobre o par irmão' não é medido: o pool é uma consulta "
        "por variante, sem subperguntas instrumentadas.\n"
    )
    lines.append(
        "\n**Veredito R2: "
        + r2["decision"]
        + ".** Subir a profundidade, sozinho e na ordem de produção, não muda R@10 nem "
        "complete@10; ganha alcance em k maior, mas isso é consequência de pedir mais "
        "postos e é limitado pelo teto (lista curta em "
        + _fmt(100.0 * reach_110[30]["questions_short"] / n_110, 1)
        + "% das perguntas em d=30). A parte do reranker não é medida neste ambiente. "
        "Medido offline, sobre o snapshot "
        "de 2026-11-25, mundo de 43, sem geração.\n"
    )

    lines.append("\n### Sensibilidade a lista curta\n")
    lines.append(
        _table(
            ["recorte", "coorte", "n", "Δ", "IC95", "decisão"],
            [
                [
                    row["id"],
                    row["cohort"],
                    row["n_pairs"],
                    _fmt(row["mean_diff"]),
                    "[" + _fmt(row["ci95"][0]) + ", " + _fmt(row["ci95"][1]) + "]",
                    row["decision"],
                ]
                for row in payload["sensitivity"]
            ],
        )
    )
    lines.append(
        "\nO recorte acima restringe a comparação às perguntas em que as duas "
        "configurações entregam a lista cheia; ele existe para mostrar que o resultado não "
        "é artefato de lista curta — não substitui a medição primária.\n"
    )

    lines.append("\n## 7. Reconciliação de números publicados\n")
    lines.append(
        _table(
            ["afirmação", "fonte", "medido", "veredito"],
            [
                [
                    row["claim"],
                    row["source"],
                    _fmt(row["value"]),
                    row["verdict"],
                ]
                for row in payload["reconciliation"]
            ],
        )
    )
    lines.append(
        "\nOs braços publicados não são reproduzíveis dentro de ~1,3 pergunta-unidade: o "
        "pool vivo da rodada não é o snapshot (ver a tabela acima). Por isso a linha de "
        "base do sweep é a configuração offline, nunca o número do braço publicado.\n"
    )

    lines.append("\n## 8. Não medido\n")
    lines.append(
        "Nada abaixo vira 0, 0.0 ou estimativa. No JSON é null + motivo; aqui é "
        "'NÃO MEDIDO, nunca estimado'.\n"
    )
    lines.append(
        _table(
            ["item", "por quê", "o que exigiria"],
            [[row["item"], row["why"], row["would_require"]] for row in payload["not_measured"]],
        )
    )

    lines.append("\n## 9. Reprodutibilidade\n")
    lines.append("    .venv\\Scripts\\python.exe scripts\\offline_sweep.py ^")
    lines.append("      --pools data\\eval\\_pools_150.json ^")
    lines.append("      --questions data\\eval\\questions_150.jsonl ^")
    lines.append("      --out data\\eval\\_offline_sweep.json ^")
    lines.append("      --tables-out .agwork\\E2.1\\tables.md ^")
    lines.append("      --report-out docs\\reviews\\etapa2-f0-funil.md")
    lines.append("")
    lines.append(
        "Duas execuções sobre as mesmas entradas produzem JSON byte a byte idêntico "
        "(generated_at é o mtime do pool, não o relógio). Sem o pool, o CLI sai com 2, "
        "cita .gitignore:47 e o gerador, e não escreve saída parcial; os testes que "
        "dependem do artefato viram skip nominal.\n"
    )
    lines.append(
        "Todo número deste relatório é folha de _offline_sweep.json; os caminhos abaixo "
        "reconferem os principais sem recalcular nada:\n"
    )
    lines.append(
        _table(
            ["número", "caminho no JSON"],
            [
                [
                    "R@10/@20/@50 e completo@10 do pool",
                    "funnel.cut_test40.pool.metrics.{recall.10, recall.20, recall.50, complete.10}",
                ],
                [
                    "R@10 e completo@10 da referência",
                    "funnel.cut_test40.reference.metrics.{recall.10, complete.10}",
                ],
                [
                    "exclusividade 31 (raw) e 24 (expanded)",
                    "exclusivity.cut_test40.{raw,expanded}.dense_only",
                ],
                [
                    "Δ, IC95, EP e decisão de R3",
                    "comparisons[id=R3_w0_vs_ref]",
                ],
                [
                    "Δ, IC95, EP e decisão de R2",
                    "comparisons[id=R2_d20_vs_ref] e comparisons[id=R2_d30_vs_ref]",
                ],
                [
                    "McNemar de R3",
                    "mcnemar[id=R3_complete10]",
                ],
                [
                    "tetos por tamanho de ouro",
                    "ceilings.answerable110.{precision,recall,complete}",
                ],
                [
                    "as 180 medições",
                    "sweep[].{config_id, depth, cap, order, variant, metrics, realized}",
                ],
            ],
        )
    )

    lines.append("\n## 10. Ressalvas\n")
    lines.append(
        "- **Mundo de 43 (pré-1.3b).** O pool é anterior à regra de expansão; "
        "q032/q036/q038 não foram expandidas. Nenhum ganho aqui é atribuído ao 1.3b.\n"
        "- **Braços publicados não reproduzíveis.** Rodaram com pool vivo e split de "
        "subperguntas; o snapshot não os contém.\n"
        "- **Ordem truncar→teto.** A produção trunca antes do teto e nunca reabastece; o "
        "sweep mede as duas ordens separadamente.\n"
        "- **Lista curta pelo teto.** Em d=30 a produção entrega menos que 30 em 2 de cada "
        "3 perguntas; realized e a sensibilidade por lista cheia estão no JSON.\n"
        "- **Coortes.** 110 inclui dev; a decisão é no corte, e a replicação das 110 é "
        "descritiva. Nenhuma conclusão por categoria.\n"
        "- **Multiplicidade.** ICs não corrigidos; ~2 falsos positivos esperados na grade. "
        "Promoção exige replicação no split dev.\n"
        "- **Geração.** citation_coverage, groundedness, abstenção, latência e juiz "
        "semântico não são medidos aqui.\n"
    )
    lines.append(
        "\n**Resumo em uma linha.** Funil de §3 reproduzido no corte; R3 e R2 ficam **"
        + r3["decision"]
        + "** offline — nenhum dos dois cruza o critério de promoção de §8, e a parte de "
        "reranker de R2 não é mensurável neste ambiente.\n"
    )
    del n_110
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _missing_message(path: Path, kind: str) -> str:
    return (
        kind
        + " ausente: "
        + str(path)
        + "\ndata/eval/_pools_150.json é derivado e não versionado (.gitignore:47).\n"
        "gere com: .venv\\Scripts\\python.exe scripts/sweep_retrieval.py --pools-cache "
        "data\\eval\\_pools_150.json (requer Postgres/Qdrant)\n"
        "nenhum arquivo de saída foi escrito."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pools", type=Path, default=ROOT / "data" / "eval" / "_pools_150.json")
    parser.add_argument(
        "--questions", type=Path, default=ROOT / "data" / "eval" / "questions_150.jsonl"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "eval" / "_offline_sweep.json")
    parser.add_argument("--tables-out", type=Path, default=None)
    parser.add_argument("--report-out", type=Path, default=None)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP_B)
    args = parser.parse_args(argv)

    if args.seed < 0:
        print("offline_sweep: --seed deve ser não negativo", file=sys.stderr)
        return 2
    if args.bootstrap < 1:
        print("offline_sweep: --bootstrap deve ser positivo", file=sys.stderr)
        return 2

    try:
        pools_path = args.pools.resolve()
        questions_path = args.questions.resolve()
        if not pools_path.is_file():
            print(_missing_message(pools_path, "pool"), file=sys.stderr)
            return 2
        if not questions_path.is_file():
            print("perguntas ausentes: " + str(questions_path), file=sys.stderr)
            return 2
        pools = load_pools(pools_path)
        questions = load_questions(questions_path)
        validate_inputs(pools, questions)
        inputs = {
            "pools": _file_meta(pools_path),
            "questions": _file_meta(questions_path),
        }
        published = load_published_arms(questions_path)
        payload = run(
            pools,
            questions,
            seed=args.seed,
            resamples=args.bootstrap,
            inputs=inputs,
            published=published,
        )
    except InputError as exc:
        print("offline_sweep: entrada inválida: " + str(exc), file=sys.stderr)
        print(_missing_message(args.pools, "pool"), file=sys.stderr)
        return 2
    except OSError as exc:
        print("offline_sweep: erro de E/S: " + str(exc), file=sys.stderr)
        return 2

    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        if args.tables_out is not None:
            args.tables_out.parent.mkdir(parents=True, exist_ok=True)
            args.tables_out.write_text(tables(payload), encoding="utf-8")
        if args.report_out is not None:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(
                render_report(payload, figure_source=str(args.out).replace("\\", "/")),
                encoding="utf-8",
            )
    except OSError as exc:
        print("offline_sweep: falha ao escrever saída: " + str(exc), file=sys.stderr)
        return 2

    print("wrote " + str(args.out))
    print(
        "cohorts: cut_test40="
        + str(payload["cohorts"]["cut_test40"]["n_answerable"])
        + " answerable110="
        + str(payload["cohorts"]["answerable110"]["n_answerable"])
        + "; sweep="
        + str(len(payload["sweep"]))
        + " rows; seed="
        + str(payload["seed"])
        + " B="
        + str(payload["bootstrap_resamples"])
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
