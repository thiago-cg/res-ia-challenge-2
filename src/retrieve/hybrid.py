"""Hybrid retrieval: dense + FTS with RRF, or Qdrant BM25 on the target path.

The fallback path never mixes embedding spaces: each subquestion runs a dense
search and a lexical search, both capped at ``per_search_limit``, and the two
ranked lists are fused with Reciprocal Rank Fusion (``k=60``).  The cap is a
first-class input: production passes ``Settings.search_depth`` (200, the arm
measured in docs/reviews/etapa4-sistema-vivo.md §4); the historical 50 stays
exported as ``PER_SEARCH_LIMIT`` and as the default, so calls written before
E5.1 keep the depth they were measured with.  The target path delegates the
lexical BM25 search to Qdrant (top 100 per subquestion) and ignores the cap;
MaxSim rescoring is RET-04's job.  Both paths keep candidates keyed by ``(device_id,
norm_version_id)`` so different versions of the same device are never merged.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Sequence
from datetime import date
from typing import Any, Protocol

from src.contracts import QueryPlan, RetrievedDevice

DEFAULT_RRF_K = 60

#: Historical per-source, per-subquestion depth.  Kept exported and used as the
#: default of ``hybrid_search(per_search_limit=...)`` on purpose: sweeps and
#: replays written before E5.1 were measured at 50 and must keep reproducing
#: that number.  Production no longer relies on the constant - it passes
#: ``Settings.search_depth`` (default 200) explicitly.
PER_SEARCH_LIMIT = 50

#: Weight of the lexical list inside the RRF sum.  Measured on 110
#: answerable questions, equal weights give 0.533 recall@10 while the dense
#: leg alone gives 0.688: ts_rank_cd over a long question ranks poorly, and
#: equal-weight RRF lets that noise outrank the dense hits.  The lexical leg
#: still contributes candidates; it just does not outvote the dense ranker.
DEFAULT_LEXICAL_WEIGHT = 0.2
TARGET_BM25_LIMIT = 100
DEFAULT_MAX_CANDIDATES = 150

PairKey = tuple[str, int]

#: Receives one ranked list per source, in the order the fusion uses it.
#: "dense" and "fts" are the per-subquestion top ``per_search_limit``;
#: "fused" is the RRF order.  Only device ids travel: never scores, norm
#: versions or text.
PoolCollector = Callable[[str, Sequence[str]], None]


class DenseSearcher(Protocol):
    def search(self, query: str, limit: int, data_fato: date | None = None) -> Sequence[Any]: ...


class FtsSearcher(Protocol):
    def search(self, query: str, limit: int, data_fato: date | None = None) -> Sequence[Any]: ...


class QdrantSearcher(Protocol):
    def search(
        self, subquestion: str, top_k: int, data_fato: date | None = None
    ) -> Sequence[Any]: ...


def rrf[Key: Hashable](
    rank_lists: Sequence[Sequence[Key]],
    k: int = DEFAULT_RRF_K,
    weights: Sequence[float] | None = None,
) -> list[tuple[Key, float]]:
    """Weighted Reciprocal Rank Fusion as in docs/05 §6.

    Each list contributes ``weight / (k + position)`` with ``position``
    starting at 1.  Ties keep first-seen order because Python's sort is
    stable.  Equal weights give classic RRF.
    """

    if k < 0:
        raise ValueError("k must be non-negative")
    if weights is not None and len(weights) != len(rank_lists):
        raise ValueError("weights must match the number of rank lists")
    if any(weight < 0 for weight in (weights or ())):
        raise ValueError("weights must be non-negative")

    scores: dict[Key, float] = {}
    for index, ranks in enumerate(rank_lists):
        weight = 1.0 if weights is None else float(weights[index])
        if weight == 0.0:
            continue
        for position, key in enumerate(ranks, start=1):
            scores[key] = scores.get(key, 0.0) + weight / (k + position)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


def hybrid_search(
    plan: QueryPlan,
    *,
    dense: DenseSearcher | None = None,
    fts: FtsSearcher | None = None,
    qdrant: QdrantSearcher | None = None,
    path: str = "fallback",
    data_fato: date | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    lexical_weight: float = DEFAULT_LEXICAL_WEIGHT,
    coleta: PoolCollector | None = None,
    per_search_limit: int = PER_SEARCH_LIMIT,
) -> list[RetrievedDevice]:
    """Search every subquestion and return at most ``max_candidates`` devices.

    An empty result is a normal outcome (the caller abstains); no exception is
    raised for "nothing found".

    ``per_search_limit`` is the depth of each source leg, per subquestion: it is
    both what the searcher is asked for and the defensive truncation applied to
    whatever the searcher returns.  The default stays ``PER_SEARCH_LIMIT`` (50)
    so old calls and sweeps keep their measured depth; production passes
    ``Settings.search_depth`` (200).  The target path does not use it.

    ``coleta`` is optional and receives, once per subquestion in plan order,
    ``(source, ids)`` for every list the fusion uses: ``dense`` and ``fts``
    (top ``per_search_limit`` after the defensive truncation) and ``fused``
    (the RRF order).
    It is evidence, never input: the return value, its order and the later
    per-article cap and rerank are identical with or without a collector.
    Deliberately not collected: the final truncated list, scores, norm
    versions and text.  The target path has no dense/fts legs and does not
    fuse, so it reports nothing at all.
    """

    if max_candidates <= 0:
        raise ValueError("max_candidates must be positive")
    if per_search_limit <= 0:
        raise ValueError("per_search_limit must be positive")

    subquestions = list(plan.subperguntas) or [plan.consulta_juridica]
    if path == "target":
        best = _target_candidates(subquestions, qdrant, data_fato)
    elif path == "fallback":
        best = _fallback_candidates(
            subquestions,
            dense,
            fts,
            data_fato,
            lexical_weight,
            coleta,
            per_search_limit=per_search_limit,
        )
    else:
        raise ValueError(f"unknown retrieval path: {path!r}")

    ranked = sorted(best.values(), key=lambda item: item.score, reverse=True)
    return ranked[:max_candidates]


def _fallback_candidates(
    subquestions: Sequence[str],
    dense: DenseSearcher | None,
    fts: FtsSearcher | None,
    data_fato: date | None,
    lexical_weight: float = DEFAULT_LEXICAL_WEIGHT,
    coleta: PoolCollector | None = None,
    per_search_limit: int = PER_SEARCH_LIMIT,
) -> dict[PairKey, RetrievedDevice]:
    if dense is None or fts is None:
        raise ValueError("fallback requires both dense and fts searchers")

    best: dict[PairKey, RetrievedDevice] = {}
    for subquestion in subquestions:
        dense_raw = list(dense.search(subquestion, per_search_limit, data_fato))[
            :per_search_limit
        ]
        fts_raw = list(fts.search(subquestion, per_search_limit, data_fato))[
            :per_search_limit
        ]
        dense_hits = [_as_retrieved(item) for item in dense_raw]
        fts_hits = [_as_retrieved(item) for item in fts_raw]

        by_key = _by_pair(dense_hits + fts_hits)
        fts_keys = {_key(item) for item in fts_hits}
        fused = rrf(
            [[_key(item) for item in dense_hits], [_key(item) for item in fts_hits]],
            k=DEFAULT_RRF_K,
            weights=[1.0, lexical_weight],
        )
        if coleta is not None:
            coleta("dense", [item.device_id for item in dense_hits])
            coleta("fts", [item.device_id for item in fts_hits])
            coleta("fused", [key[0] for key, _ in fused])

        for key, score in fused:
            source_item = by_key[key]
            source = "bm25" if key in fts_keys else "dense"
            candidate = source_item.model_copy(update={"score": score, "source": source})
            _keep_best(best, candidate)

    return best


def _target_candidates(
    subquestions: Sequence[str],
    qdrant: QdrantSearcher | None,
    data_fato: date | None,
) -> dict[PairKey, RetrievedDevice]:
    if qdrant is None:
        raise ValueError("target path requires a qdrant searcher")

    best: dict[PairKey, RetrievedDevice] = {}
    for subquestion in subquestions:
        raw_hits = list(qdrant.search(subquestion, TARGET_BM25_LIMIT, data_fato))[
            :TARGET_BM25_LIMIT
        ]
        for raw in raw_hits:
            candidate = _as_retrieved(raw).model_copy(update={"source": "bm25"})
            _keep_best(best, candidate)
    return best


def _keep_best(best: dict[PairKey, RetrievedDevice], candidate: RetrievedDevice) -> None:
    key = _key(candidate)
    current = best.get(key)
    if current is None or candidate.score > current.score:
        best[key] = candidate


def _by_pair(items: Sequence[RetrievedDevice]) -> dict[PairKey, RetrievedDevice]:
    result: dict[PairKey, RetrievedDevice] = {}
    for item in items:
        key = _key(item)
        current = result.get(key)
        if current is None or item.score > current.score:
            result[key] = item
    return result


def _key(item: RetrievedDevice) -> PairKey:
    return (item.device_id, item.norm_version_id)


def _as_retrieved(item: Any) -> RetrievedDevice:
    if isinstance(item, RetrievedDevice):
        return item
    if isinstance(item, dict):
        return RetrievedDevice(
            device_id=item["device_id"],
            norm_version_id=item["norm_version_id"],
            score=float(item.get("score", 0.0)),
            source=item.get("source", "bm25"),
            texto_literal=item.get("texto_literal", ""),
            citacao=item.get("citacao", ""),
            vigencia=item.get("vigencia"),
            contexto=item.get("contexto"),
            explicacao=item.get("explicacao"),
        )
    return RetrievedDevice(
        device_id=item.device_id,
        norm_version_id=item.norm_version_id,
        score=float(item.score),
        source=getattr(item, "source", "bm25"),
        texto_literal=getattr(item, "texto_literal", "") or "",
        citacao=getattr(item, "citacao", "") or "",
        vigencia=getattr(item, "vigencia", None),
        contexto=getattr(item, "contexto", None),
        explicacao=getattr(item, "explicacao", None),
    )
