"""Replay benchmark of generation over a frozen retrieval (item E2.0).

The index is frozen: data/eval/_pools_150.json stores, per question, the two
ranked lists of 50 that production retrieval returned (dense in Qdrant, lexical
in Postgres FTS) for both query variants.  What varies in this experiment is
only generation -- exactly what the v3 prompt and the coverage gate touch.

Everything that decides the result is imported, never reimplemented: rrf
(fusion), dedupe_by_artigo (cap), hydrate (text by pair),
pipeline.expand_devices (article expansion), build_user_prompt,
rendered_device_ids, parse_llm_output, verify and resolve_citation.  The single
controlled duplication is the generation loop (plan 5.4): the original fixes
(1, 2) and exposes no per-attempt evidence.  T11 pins the copy field by field,
including the prompts sent, against LegalRAGPipeline._generate; if the copy
drifts, T11 is red.

Hydration never uses the pool pair: those norm_version_id values do not exist in
the local corpus (F4).  The version is resolved by the fact date with
InMemoryRepo.get_current_version_id and the remap goes to the trace.

Exit codes: 0 measured (even when thresholds fail), 2 setup error, and 1 only
with --fail-on-threshold.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import traceback
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.api.main import LegalRAGPipeline  # noqa: E402
from src.api.main import PipelineResult as ChatResult  # noqa: E402
from src.config import Settings  # noqa: E402
from src.contracts import InvalidCitation, QueryFacts, RetrievedDevice  # noqa: E402
from src.eval.inmemory import InMemoryRepo, dedupe_corpus_rows, load_corpus  # noqa: E402
from src.eval.metrics import (  # noqa: E402
    article_recall_at_k,
    latency_percentiles,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.eval.pipeline import facts_from_question  # noqa: E402
from src.eval.records import QuestionRecord, read_records  # noqa: E402
from src.eval.run import (  # noqa: E402
    EvalQuestion,
    EvalReport,
    _is_answerable,
    load_questions,
    run_eval,
)
from src.eval.run import PipelineResult as EvalResult  # noqa: E402
from src.generate.fallback import abstain as fallback_abstain  # noqa: E402
from src.generate.llm import LLMClient, MockLLM, get_llm  # noqa: E402
from src.generate.prompt import (  # noqa: E402
    PROMPT_VERSION,
    build_user_prompt,
    estimate_tokens,
    rendered_device_ids,
)
from src.generate.schemas import LLMOutputError, parse_llm_output  # noqa: E402
from src.generate.verify import verify  # noqa: E402
from src.retrieve.expand import dedupe_by_artigo  # noqa: E402
from src.retrieve.hybrid import rrf  # noqa: E402
from src.retrieve.hydrate import hydrate  # noqa: E402
from src.retrieve.query import default_facts, understand_query  # noqa: E402
from src.safety.risk import classify_risk, emergency_answer  # noqa: E402
from src.services.retrieval import with_extracted_data_fato  # noqa: E402

DEFAULT_QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
DEFAULT_POOLS = ROOT / "data" / "eval" / "_pools_150.json"
DEFAULT_RUNS_DIR = ROOT / "data" / "eval" / "runs"
DEFAULT_CORPUS = ROOT / "data" / "processed"
DEFAULT_SEED = ROOT / "data" / "seed" / "stj-sumulas.jsonl"
DEFAULT_MODEL = "openrouter/free"
FREE_MIN_INTERVAL = 20.0
DEFAULT_MAX_CALLS_PER_ANSWERABLE = 2
DEFAULT_MAX_CALLS_MARGIN = 5
MISSING_GUARD = 0.20
SCHEMA = "replay/meta/v1"

PoolKey = tuple[str, int]

#: Reasons the meta must never present as measurement (plan section 8).
NAO_MEDIDO: tuple[dict[str, str], ...] = (
    {
        "campo": "recuperacao.recall_at_10",
        "efeito": "N1/N2: é replay do snapshot de 09/11, não a busca viva",
        "como_medir": "rodada com Postgres+Qdrant e o corpus reindexado",
    },
    {
        "campo": "citation_coverage_sem_fallback_e_sem_ancestral",
        "efeito": "N3: o harness soma citações do build_safe_answer e do ancestral",
        "como_medir": "E2.3/G3 separando a origem da citação",
    },
    {
        "campo": "judge.answer_correctness",
        "efeito": "N4: P6/P3 exigem juiz semântico, que não existe nesta rodada",
        "como_medir": "juiz semântico (F2)",
    },
    {
        "campo": "latency_ms.embed",
        "efeito": "N5: o replay não tem busca vetorial, logo não há embed/search real",
        "como_medir": "rodada com índice vivo",
    },
    {
        "campo": "custo_usd",
        "efeito": "N6: openrouter/free não devolve preço por token no caminho",
        "como_medir": "contabilidade do provedor",
    },
    {
        "campo": "comparacao.pareado",
        "efeito": "N7: arms_denso.json não tem par por pergunta",
        "como_medir": "E2.1 (frequências pareadas)",
    },
    {
        "campo": "abstencao_fora_do_corpus",
        "efeito": "N9: sem pool para as perguntas fora do corpus",
        "como_medir": "rodada com recuperação viva",
    },
)


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class ReplayConfig:
    """Retrieval replay settings; the defaults are the production profile."""

    variant: str = "expanded"
    lexical_weight: float = 0.2
    rrf_k: int = 60
    top_k: int = 10
    cap: int | None = 3
    cap_mode: str = "item"
    as_of: date | None = None
    profile_stem: str = "_pools_150"

    def __post_init__(self) -> None:
        if self.cap_mode not in {"item", "production"}:
            raise ValueError(f"cap_mode inválido: {self.cap_mode!r}")
        if self.top_k <= 0:
            raise ValueError("top_k deve ser positivo")
        if self.cap is not None and self.cap < 0:
            raise ValueError("cap deve ser positivo ou 0/None")

    @property
    def profile(self) -> str:
        cap = self.cap or 0
        return (
            f"replay:{self.profile_stem}:{self.variant}:w{self.lexical_weight:g}"
            f":k{self.rrf_k}:cap{cap}:{self.cap_mode}"
        )


@dataclass
class Resolution:
    """Which local version the fact date selected for each pool pair."""

    devices: list[RetrievedDevice] = field(default_factory=list)
    remap: dict[str, tuple[int, int]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    direct: int = 0
    by_window: int = 0


@dataclass(frozen=True)
class ReplayPlan:
    """Everything retrieval decides for one question, with no generation."""

    qid: str
    present: bool
    variant: str
    dense_n: int
    fts_n: int
    fused_n: int
    dropped_devices: int
    after_cap_n: int
    resolution: Resolution
    expanded: list[RetrievedDevice]
    rendered: list[str]
    prompt_tokens: int
    pool: dict[str, list[str]]
    on_date: date
    on_date_origem: str
    facts: QueryFacts
    subperguntas: list[str]
    fuse_ms: float = 0.0
    search_ms: float = 0.0

    @property
    def retrieved_ids(self) -> list[str]:
        return [device.device_id for device in self.expanded]

    @property
    def truncated(self) -> bool:
        return len(self.rendered) < len(self.expanded)


@dataclass
class GenEvent:
    """Per-question generation evidence: attempts, rejections, outcome."""

    attempts: int = 0
    calls: int = 0
    schema_errors: int = 0
    rejections: list[dict[str, Any]] = field(default_factory=list)
    coverage_gaps: int = 0
    final: str = "pendente"
    abstain_reason: str | None = None
    error_kind: str | None = None
    latency_generate_ms: float = 0.0
    latency_verify_ms: float = 0.0
    gap_regenerations: int = 0

    @property
    def second_call(self) -> bool:
        return self.calls >= 2


@dataclass
class CallBudget:
    """Logical-call budget; exhausting it degrades one line, never the run."""

    limit: int | None = None
    used: int = 0
    exhausted: int = 0

    def take(self) -> bool:
        if self.limit is not None and self.used >= self.limit:
            self.exhausted += 1
            return False
        self.used += 1
        return True


@dataclass
class RunStats:
    """Transport counters, filled by CountingLLM (zero in a dry-run)."""

    http_calls: int = 0
    preflight: int = 0
    latency_ms: list[float] = field(default_factory=list)
    errors: Counter[str] = field(default_factory=Counter)


@dataclass(frozen=True)
class RunContext:
    """Resolved configuration echoed into the meta; nothing here is guessed."""

    run_id: str
    command: list[str]
    questions_path: str
    pools_path: str
    corpus_paths: list[str]
    corpus_rows: int
    corpus_deduped: int
    split: str | None
    limit: int | None
    qids: list[str] | None
    as_of: date
    as_of_origem: str
    cfg: ReplayConfig
    settings: Settings
    dry_run: bool
    max_attempts: int
    min_interval: float
    max_tokens: int
    timeout: float
    http_retries: int
    provider_only: str
    model: str
    stats: RunStats
    budget: CallBudget | None
    preflight: Mapping[str, Any] | None
    cohort: list[EvalQuestion]
    modo: str = "replay"


# ------------------------------------------------------------------- fusion (T1-T3)


def _variant_block(entry: Mapping[str, Any], variant: str, qid: str = "") -> Mapping[str, Any]:
    block = entry.get(variant)
    if block is None:
        return {}
    if not isinstance(block, Mapping):
        raise ValueError(f"{qid}: variante {variant!r} do pool não é um objeto")
    return block


def _as_pairs(block: Mapping[str, Any], source: str, qid: str = "") -> list[PoolKey]:
    raw = block.get(source)
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError(f"{qid}: {source} deve ser uma lista de pares (device_id, versão)")
    pairs: list[PoolKey] = []
    for item in raw:
        if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) != 2:
            raise ValueError(f"{qid}: par inválido em {source}: {item!r}")
        pairs.append((str(item[0]), int(item[1])))
    return pairs


def _pool_pairs(
    entry: Mapping[str, Any], cfg: ReplayConfig, qid: str = ""
) -> tuple[list[PoolKey], list[PoolKey]]:
    block = _variant_block(entry, cfg.variant, qid)
    return _as_pairs(block, "dense", qid), _as_pairs(block, "fts", qid)


def fuse_rank(entry: Mapping[str, Any], cfg: ReplayConfig) -> list[tuple[PoolKey, float]]:
    """Fuse the two recorded lists with the project RRF; never a copy of it."""

    dense, fts = _pool_pairs(entry, cfg, str(entry.get("pergunta", ""))[:40])
    return rrf([dense, fts], k=cfg.rrf_k, weights=[1.0, cfg.lexical_weight])


def dedupe_by_device(
    fused: Sequence[tuple[PoolKey, float]],
) -> tuple[list[tuple[PoolKey, float]], list[PoolKey]]:
    """Keep the best-ranked version of each device and report the rest."""

    kept: list[tuple[PoolKey, float]] = []
    dropped: list[PoolKey] = []
    seen: set[str] = set()
    for key, score in fused:
        if key[0] in seen:
            dropped.append(key)
            continue
        seen.add(key[0])
        kept.append((key, score))
    return kept, dropped


def select_devices(
    fused: Sequence[tuple[PoolKey, float]],
    cfg: ReplayConfig,
    *,
    fts_keys: Collection[PoolKey] = (),
) -> list[RetrievedDevice]:
    """Cap by article, then cut at top_k (the item order of F12).

    score keeps the RRF value on purpose: build_safe_answer filters
    score > 0, so a zeroed score would turn the fallback into a pure
    abstention and change the measured behaviour.
    """

    devices = [
        RetrievedDevice(
            device_id=key[0],
            norm_version_id=int(key[1]),
            score=float(score),
            source="bm25" if key in fts_keys else "dense",
            texto_literal="",
            citacao=key[0],
        )
        for key, score in fused
    ]
    cap = cfg.cap or 0
    if cap <= 0:
        return devices[: cfg.top_k]
    if cfg.cap_mode == "production":
        return dedupe_by_artigo(devices[: cfg.top_k], max_per_article=cap)[: cfg.top_k]
    return dedupe_by_artigo(devices, max_per_article=cap)[: cfg.top_k]


# ------------------------------------------------------------- hydration (T4, F4/F5)


def resolve_local_versions(
    devices: Sequence[RetrievedDevice],
    repo: Any,
    on_date: date,
) -> Resolution:
    """Resolve the local version by the fact date, never by the pool pair."""

    resolution = Resolution()
    pairs: list[RetrievedDevice] = []
    for device in devices:
        version = repo.get_current_version_id(device.device_id, on_date)
        if version is None:
            row = repo.get_device_version_on(device.device_id, on_date)
            resolved = row.get("norm_version_id") if isinstance(row, Mapping) else None
            version = int(resolved) if resolved is not None else None
            if version is not None:
                resolution.by_window += 1
        else:
            resolution.direct += 1
        if version is None:
            resolution.missing.append(device.device_id)
            continue
        resolution.remap[device.device_id] = (int(device.norm_version_id), int(version))
        pairs.append(device.model_copy(update={"norm_version_id": int(version)}))
    if pairs:
        resolution.devices.extend(hydrate(pairs, repo=repo).devices)
    return resolution


# ------------------------------------------------------------------ plans (T4, T17)


def resolve_on_date(
    question_date: date | None,
    extracted_date: date | None,
    as_of: date | None,
) -> tuple[date, str]:
    """Reference date for hydration, and where it came from.

    Production filters both retrieval legs by the fact date the question carries
    or the one extracted from its text (src/services/retrieval.py:81,132), and
    the prompt is built with those same facts.  Hydrating the replay by
    question.data_fato alone made the text and the prompt disagree whenever the
    date lived only in the text (q080: prompt 2025, text 2026).
    """

    if question_date is not None:
        return question_date, "question"
    if extracted_date is not None:
        return extracted_date, "extraida"
    if as_of is not None:
        return as_of, "as_of"
    return date.today(), "hoje"


def build_plan(
    repo: Any,
    pipeline: LegalRAGPipeline,
    question: EvalQuestion,
    pools: Mapping[str, Mapping[str, Any]],
    cfg: ReplayConfig,
) -> ReplayPlan:
    """Freeze retrieval for one question: fuse, cap, hydrate, expand, frame."""

    settings = pipeline.settings
    qid = question.id
    entry = pools.get(qid)
    initial_facts = (
        with_extracted_data_fato(
            question.pergunta, facts_from_question(question.model_dump(mode="json"))
        )
        or default_facts()
    )
    query_plan = understand_query(
        question.pergunta,
        initial_facts,
        max_subquestions=settings.max_subquestions,
        expand=settings.query_expansion,
    )
    facts = query_plan.fatos
    subperguntas = list(query_plan.subperguntas)
    # Same date that framed the prompt (production filters the legs by it):
    # the question's own fact date, else the extracted one, else the run reference.
    on_date, on_date_origem = resolve_on_date(question.data_fato, facts.data_fato, cfg.as_of)

    pool: dict[str, list[str]] = {}
    dense: list[PoolKey] = []
    fts: list[PoolKey] = []
    fused: list[tuple[PoolKey, float]] = []
    fuse_ms = 0.0
    if entry is not None:
        dense, fts = _pool_pairs(entry, cfg, qid)
        pool[f"dense_{cfg.variant}"] = [key[0] for key in dense]
        pool[f"fts_{cfg.variant}"] = [key[0] for key in fts]
        fused_started = time.perf_counter()
        fused = fuse_rank(entry, cfg)
        fuse_ms = (time.perf_counter() - fused_started) * 1000.0

    deduped, dropped = dedupe_by_device(fused)
    search_started = time.perf_counter()
    selected = select_devices(deduped, cfg, fts_keys=set(fts))
    resolution = resolve_local_versions(selected, repo, on_date) if selected else Resolution()
    expanded = pipeline.expand_devices(resolution.devices) if resolution.devices else []
    search_ms = (time.perf_counter() - search_started) * 1000.0

    rendered = rendered_device_ids(
        expanded,
        pergunta=question.pergunta,
        fatos=facts,
        subperguntas=subperguntas,
        max_devices=settings.max_devices,
        max_context_tokens=settings.max_context_tokens,
    )
    prompt = build_user_prompt(
        question.pergunta,
        facts,
        subperguntas,
        expanded,
        max_devices=settings.max_devices,
        max_context_tokens=settings.max_context_tokens,
    )
    return ReplayPlan(
        qid=qid,
        present=entry is not None,
        variant=cfg.variant,
        dense_n=len(dense),
        fts_n=len(fts),
        fused_n=len(fused),
        dropped_devices=len(dropped),
        after_cap_n=len(selected),
        resolution=resolution,
        expanded=list(expanded),
        rendered=rendered,
        prompt_tokens=estimate_tokens(prompt),
        pool=pool,
        on_date=on_date,
        on_date_origem=on_date_origem,
        facts=facts,
        subperguntas=subperguntas,
        fuse_ms=fuse_ms,
        search_ms=search_ms,
    )


# ------------------------------------------------------------------ cohort (T10)


def select_cohort(
    questions: Sequence[EvalQuestion],
    *,
    split: str | None,
    limit: int | None,
    qids: Sequence[str] | None,
) -> list[EvalQuestion]:
    """Split filter, then limit, then the explicit qid intersection (file order)."""

    selected = [question for question in questions if not split or question.split == split]
    if limit is not None and limit > 0:
        selected = selected[:limit]
    if qids:
        wanted = set(qids)
        selected = [question for question in selected if question.id in wanted]
    return selected


# --------------------------------------------------------------- generation (T7-T14)


class CountingLLM:
    """Transport proxy: counts logical calls, times them, classifies failures."""

    def __init__(self, inner: LLMClient, stats: RunStats) -> None:
        self.inner = inner
        self.stats = stats
        self.model_name = str(getattr(inner, "model_name", "desconhecido"))
        self.version = str(getattr(inner, "version", PROMPT_VERSION))

    def set_context_ids(self, context_ids: Sequence[str]) -> None:
        setter = getattr(self.inner, "set_context_ids", None)
        if callable(setter):
            setter(list(context_ids))

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        self.stats.http_calls += 1
        started = time.perf_counter()
        try:
            raw = self.inner.complete(system, user, timeout=timeout)
        except Exception as exc:
            # A failed call still took time: excluding it would hide the tail
            # that a hanging provider produces.
            self.stats.errors[classify_llm_error(exc)] += 1
            self.stats.latency_ms.append((time.perf_counter() - started) * 1000.0)
            raise
        self.stats.latency_ms.append((time.perf_counter() - started) * 1000.0)
        return raw


def classify_llm_error(exc: BaseException) -> str:
    """Map a transport failure onto the meta buckets (timeout|rate_limit|network|http|outro).

    An HTTP 200 whose body carries no content is not an HTTP failure: it is the
    provider spending the whole budget on a reasoning trace (measured with
    openrouter/free at max_tokens=900: completion_tokens 900 = reasoning_tokens
    900, content null).  Labelling that "outro" keeps erros.http meaning what it
    says.
    """

    message = str(exc).lower()
    if "timeout" in message:
        return "timeout"
    if "429" in message or "rate limit" in message:
        return "rate_limit"
    if "network" in message:
        return "network"
    if "unexpected response" in message or "empty" in message:
        return "outro"
    return "http"


def classify_parse_error(exc: LLMOutputError) -> str:
    message = str(exc)
    if message.startswith("JSON inválido"):
        return "json_invalido"
    if message.startswith("Schema inválido"):
        return "schema_invalido"
    if message.startswith("device_id não recuperado"):
        return "device_nao_recuperado"
    return "outro"


class ReplayPipeline(LegalRAGPipeline):
    """Production pipeline with replay retrieval and an observed generation loop."""

    def __init__(
        self,
        *,
        repo: Any,
        settings: Settings,
        llm: LLMClient,
        plans: Mapping[str, ReplayPlan],
        max_attempts: int,
        budget: Any,
        events: dict[str, GenEvent],
    ) -> None:
        super().__init__(repo=repo, settings=settings, llm=llm)
        self.plans = dict(plans)
        self.max_attempts = max(1, int(max_attempts))
        self.budget = budget
        self.events = events
        self.current_qid = ""
        self.config = ReplayConfig()
        self.outcomes: dict[str, EvalResult] = {}

    # -- controlled copy of LegalRAGPipeline._generate (plan 5.4) -------------
    def _generate_replay(
        self,
        message: str,
        fatos: QueryFacts,
        subperguntas: Sequence[str],
        retrieved: Sequence[RetrievedDevice],
        *,
        max_attempts: int,
    ) -> ChatResult:
        event = self.events.setdefault(self.current_qid, GenEvent())
        if not retrieved:
            event.final = "abstencao_contexto"
            return self._abstain("contexto_incompleto")

        retrieved_ids = tuple(item.device_id for item in retrieved)
        prompt = build_user_prompt(
            message,
            fatos,
            list(subperguntas),
            retrieved,
            max_devices=self.settings.max_devices,
            max_context_tokens=self.settings.max_context_tokens,
        )
        context_ids = rendered_device_ids(
            retrieved,
            pergunta=message,
            fatos=fatos,
            subperguntas=list(subperguntas),
            max_devices=self.settings.max_devices,
            max_context_tokens=self.settings.max_context_tokens,
        )

        for attempt in range(1, max_attempts + 1):
            event.attempts = attempt
            if not self.budget.take():
                event.error_kind = "orcamento_esgotado"
                event.final = "orcamento_esgotado"
                return self._abstain("orcamento_esgotado", retrieved_ids=retrieved_ids)
            event.calls += 1
            started = time.perf_counter()
            try:
                raw = self._complete(prompt, retrieved)
            except Exception as exc:
                event.latency_generate_ms += (time.perf_counter() - started) * 1000.0
                event.error_kind = classify_llm_error(exc)
                event.final = "fallback_llm"
                return self._safe_answer(retrieved, "llm_indisponivel")
            event.latency_generate_ms += (time.perf_counter() - started) * 1000.0

            try:
                output = parse_llm_output(
                    raw,
                    allowed_ids={item.device_id for item in retrieved},
                )
            except LLMOutputError as exc:
                event.schema_errors += 1
                event.rejections.append(
                    {
                        "tentativa": attempt,
                        "tipo": classify_parse_error(exc),
                        "detalhe": str(exc)[:120],
                    }
                )
                event.error_kind = "schema"
                if attempt < max_attempts:
                    prompt = self._feedback_prompt(prompt, str(exc))
                    continue
                event.final = "fallback_schema"
                return self._safe_answer(retrieved, "saida_invalida")

            if output.abstencao:
                reason = output.motivo_abstencao or "abstencao_do_modelo"
                event.final = "absteve_modelo"
                event.abstain_reason = reason
                return self._result(
                    fallback_abstain(
                        reason,
                        retrieved=retrieved,
                        data_atualizacao=self.data_atualizacao_base,
                    ),
                    emergencia=False,
                    retrieved_ids=retrieved_ids,
                )

            try:
                answer = self._render_answer(output, retrieved)
            except InvalidCitation as exc:
                event.error_kind = "citacao_invalida"
                if attempt < max_attempts:
                    prompt = self._feedback_prompt(prompt, str(exc))
                    continue
                event.final = "fallback_citacao"
                return self._safe_answer(retrieved, "citacao_invalida")
            except Exception:
                event.final = "abstencao_erro"
                return self._abstain("erro_recuperacao", retrieved_ids=retrieved_ids)

            started = time.perf_counter()
            try:
                verification = verify(
                    answer,
                    retrieved,
                    repo=self.repo,
                    judge=self.judge,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    context_ids=context_ids,
                )
            except Exception:
                event.latency_verify_ms += (time.perf_counter() - started) * 1000.0
                event.final = "abstencao_verificacao"
                return self._abstain("erro_recuperacao", retrieved_ids=retrieved_ids)
            event.latency_verify_ms += (time.perf_counter() - started) * 1000.0
            gaps = sum(
                1 for issue in verification.issues if issue.startswith("citation coverage gap")
            )
            if gaps:
                event.coverage_gaps += gaps

            if verification.action == "accept":
                event.final = "aceita"
                return self._result(
                    answer,
                    emergencia=False,
                    retrieved_ids=retrieved_ids,
                    claims_supported=verification.claims_supported,
                )
            if verification.action == "regenerate" and attempt < max_attempts:
                if gaps:
                    event.gap_regenerations += 1
                prompt = self._feedback_prompt(prompt, "; ".join(verification.issues))
                continue
            event.final = "abstencao_verificacao"
            return self._abstain("verificacao_falhou", retrieved_ids=retrieved_ids)

        return self._safe_answer(retrieved, "nao_foi_possivel_gerar")

    # -- one question, never aborting the round -----------------------------
    def run(self, payload: Mapping[str, Any]) -> EvalResult:
        qid = str(payload.get("id") or self.current_qid)
        self.current_qid = qid
        plan = self.plans.get(qid)
        event = self.events.setdefault(qid, GenEvent())
        pergunta = str(payload.get("pergunta", ""))
        categoria = str(payload.get("categoria", ""))
        control = "medido"
        started = time.perf_counter()
        try:
            # Risk routing comes before any storage, as in LegalRAGPipeline.answer:
            # an emergency question has no pool and must never be read as "not measured".
            if categoria == "emergencia" or classify_risk(pergunta).immediate:
                control = "guardrail"
                event.final = "guardrail"
                result = self._result(emergency_answer(), emergencia=True)
            elif plan is None or not plan.present:
                control = "abstencao_nao_medida_pool_ausente"
                event.final = "nao_medido_pool_ausente"
                reason = (
                    "fora_do_corpus" if categoria == "fora_do_corpus" else "contexto_incompleto"
                )
                result = self._abstain(reason)
            else:
                result = self._generate_replay(
                    pergunta,
                    plan.facts,
                    plan.subperguntas,
                    plan.expanded,
                    max_attempts=self.max_attempts,
                )
        except Exception:
            traceback.print_exc(file=sys.stderr)
            event.error_kind = event.error_kind or "outro"
            event.final = "abstencao_erro"
            control = "erro"
            result = self._abstain("erro_recuperacao")
        total_ms = (time.perf_counter() - started) * 1000.0
        try:
            trace = self._trace(plan, event, control, total_ms)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            trace = {"prompt_version": PROMPT_VERSION, "controle": control}
        evaluation = build_eval_result(
            result,
            retrieved_ids=plan.retrieved_ids if plan is not None else [],
            latency_ms=total_ms,
            trace=trace,
        )
        self.outcomes[qid] = evaluation
        return evaluation

    def _trace(
        self,
        plan: ReplayPlan | None,
        event: GenEvent,
        control: str,
        total_ms: float,
    ) -> dict[str, Any]:
        retrieval: dict[str, Any] | None = None
        context: dict[str, Any] | None = None
        replay: dict[str, Any] | None = None
        search_ms = 0.0
        fuse_ms = 0.0
        if plan is not None:
            search_ms = plan.search_ms
            fuse_ms = plan.fuse_ms
            if plan.present:
                retrieval = {
                    "pool_dense": plan.dense_n,
                    "pool_fts": plan.fts_n,
                    "fused": plan.fused_n,
                    "after_cap": plan.after_cap_n,
                    "top_k": self.settings.max_devices,
                    "pool": plan.pool,
                    "pool_profile": self.config.profile,
                }
                context = {
                    "devices": len(plan.rendered),
                    "tokens": plan.prompt_tokens,
                    "truncated": plan.truncated,
                }
            replay = {
                "qid": plan.qid,
                "variant": plan.variant,
                "cap_mode": self.config.cap_mode,
                "on_date": plan.on_date.isoformat(),
                "on_date_origem": plan.on_date_origem,
                "pool_version_remap": {
                    device_id: [old, new]
                    for device_id, (old, new) in list(plan.resolution.remap.items())[:10]
                },
                "dropped_devices": plan.dropped_devices,
                "hydrate_missing": list(plan.resolution.missing),
            }
        return {
            "prompt_version": PROMPT_VERSION,
            "model": str(getattr(self.llm, "model_name", "desconhecido")),
            "retrieval": retrieval,
            "context": context,
            "latency_ms": {
                "expand": None,
                "embed": None,
                "search": search_ms,
                "fuse": fuse_ms,
                "generate": event.latency_generate_ms,
                "verify": event.latency_verify_ms,
            },
            "replay": replay,
            "generation": generation_block(event),
            "controle": control,
            "total_ms": total_ms,
        }


def generation_block(event: GenEvent) -> dict[str, Any]:
    return {
        "attempts": event.attempts,
        "calls": event.calls,
        "schema_errors": event.schema_errors,
        "rejections": list(event.rejections),
        "coverage_gaps": event.coverage_gaps,
        "final": event.final,
        "abstain_reason": event.abstain_reason,
        "error_kind": event.error_kind,
        "second_call": event.second_call,
    }


def build_eval_result(
    result: ChatResult,
    *,
    retrieved_ids: Sequence[str],
    latency_ms: float,
    trace: Mapping[str, Any],
) -> EvalResult:
    """Same fields and rules as make_eval_pipeline, plus the trace."""

    abstained = bool(result.answer.abstencao)
    emergency = bool(result.emergencia)
    return EvalResult(
        retrieved_ids=tuple(retrieved_ids),
        answer=result.answer.resposta,
        latency_ms=float(latency_ms),
        emergency=emergency,
        citations=tuple(citation.device_id for citation in result.answer.citacoes),
        abstained=abstained,
        claims_supported=(() if abstained or emergency else tuple(result.claims_supported)),
        trace=dict(trace),
    )


# ----------------------------------------------------------------- meta (T5, T9, T15)


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _numbers(values: Sequence[float]) -> dict[str, float]:
    return latency_percentiles([float(value) for value in values])


def _trace_extra(record: QuestionRecord) -> Mapping[str, Any]:
    trace = record.trace
    if trace is None:
        return {}
    extra = getattr(trace, "model_extra", None) or {}
    return extra if isinstance(extra, Mapping) else {}


def _record_final(record: QuestionRecord) -> str | None:
    block = _trace_extra(record).get("generation")
    if isinstance(block, Mapping):
        value = block.get("final")
        return str(value) if value is not None else None
    return None


def _pool_teto(
    plans: Mapping[str, ReplayPlan],
    questions: Sequence[EvalQuestion],
    cfg: ReplayConfig,
) -> dict[str, float]:
    values: dict[str, list[float]] = {f"dense_{cfg.variant}": [], f"fts_{cfg.variant}": []}
    for question in questions:
        plan = plans.get(question.id)
        if plan is None or not plan.present:
            continue
        for name in values:
            ids = plan.pool.get(name) or []
            values[name].append(recall_at_k(ids, question.device_ids, 50))
    return {name: _mean(items) for name, items in values.items()}


def _gold_ausente(
    plans: Mapping[str, ReplayPlan],
    questions: Sequence[EvalQuestion],
) -> list[str]:
    missing: list[str] = []
    for question in questions:
        plan = plans.get(question.id)
        if plan is None or not plan.present:
            continue
        union: set[str] = set()
        for ids in plan.pool.values():
            union.update(ids)
        if not set(question.device_ids) & union:
            missing.append(question.id)
    return missing


def _recovery_block(
    plans: Mapping[str, ReplayPlan],
    questions: Sequence[EvalQuestion],
    cfg: ReplayConfig,
) -> dict[str, Any]:
    rows: list[dict[str, float]] = []
    hydrated = {"selecionados": 0, "direto": 0, "por_janela": 0, "faltando": 0}
    rendered: list[float] = []
    tokens: list[float] = []
    truncated = 0
    for question in questions:
        plan = plans.get(question.id)
        if plan is None or not plan.present:
            continue
        retrieved = plan.retrieved_ids
        gold = question.device_ids
        rows.append(
            {
                "recall_at_10": recall_at_k(retrieved, gold, 10),
                "article_recall_at_10": article_recall_at_k(retrieved, gold, 10),
                "recall_per_question": recall_per_question(retrieved, gold, 10),
                "mrr_at_10": mrr_at_k(retrieved, gold, 10),
                "ndcg_at_10": ndcg_at_k(retrieved, gold, 10),
            }
        )
        hydrated["selecionados"] += plan.after_cap_n
        hydrated["direto"] += plan.resolution.direct
        hydrated["por_janela"] += plan.resolution.by_window
        hydrated["faltando"] += len(plan.resolution.missing)
        rendered.append(float(len(plan.rendered)))
        tokens.append(float(plan.prompt_tokens))
        if plan.truncated:
            truncated += 1

    selected = hydrated["selecionados"]
    missing_ratio = hydrated["faltando"] / selected if selected else 0.0
    percentiles = _numbers(tokens)
    return {
        "variant": cfg.variant,
        "lexical_weight": cfg.lexical_weight,
        "rrf_k": cfg.rrf_k,
        "top_k": cfg.top_k,
        "cap": cfg.cap,
        "cap_mode": cfg.cap_mode,
        "recall_at_10": _mean([row["recall_at_10"] for row in rows]),
        "article_recall_at_10": _mean([row["article_recall_at_10"] for row in rows]),
        "mrr_at_10": _mean([row["mrr_at_10"] for row in rows]),
        "ndcg_at_10": _mean([row["ndcg_at_10"] for row in rows]),
        "recall_per_question": _mean([row["recall_per_question"] for row in rows]),
        "teto_pool_at_50": _pool_teto(plans, questions, cfg),
        "gold_ausente_em_todos_os_pools": _gold_ausente(plans, questions),
        "hidratacao": {
            **hydrated,
            "ratio_faltando": missing_ratio,
            "suspeita": bool(selected) and missing_ratio > MISSING_GUARD,
        },
        "contexto": {
            "renderizados_media": _mean(rendered),
            "truncados": truncated,
            "tokens_p50": percentiles["p50"],
            "tokens_p95": percentiles["p95"],
        },
        "n_perguntas": len(rows),
    }


def _geracao_block(
    cohort: Sequence[EvalQuestion],
    events: Mapping[str, GenEvent],
) -> dict[str, Any]:
    ordered = [question.id for question in cohort]
    ordered_events = {qid: events[qid] for qid in ordered if qid in events}
    calls = sum(event.calls for event in ordered_events.values())
    with_call = sum(1 for event in ordered_events.values() if event.calls > 0)
    events_total = sum(event.schema_errors for event in ordered_events.values())
    flagged = [qid for qid, event in ordered_events.items() if event.schema_errors > 0]
    second = [qid for qid, event in ordered_events.items() if event.second_call]
    by_type: Counter[str] = Counter()
    for event in ordered_events.values():
        for rejection in event.rejections:
            by_type[str(rejection.get("tipo", "outro"))] += 1
    errors: Counter[str] = Counter()
    for event in ordered_events.values():
        if event.error_kind in {"timeout", "rate_limit", "network", "http"}:
            errors[event.error_kind] += 1
        elif event.error_kind is not None and event.error_kind not in {
            "schema",
            "orcamento_esgotado",
            "citacao_invalida",
        }:
            errors["outros"] += 1
    gaps_questions = [qid for qid, event in ordered_events.items() if event.coverage_gaps > 0]
    return {
        "perguntas_com_chamada": with_call,
        "chamadas": calls,
        "segunda_chamada": {"n": len(second), "qids": second},
        "p13": {
            "disparou": events_total > 0,
            "eventos": events_total,
            "perguntas": len(flagged),
            "taxa_por_pergunta": (len(flagged) / with_call) if with_call else 0.0,
            "taxa_por_chamada": (events_total / calls) if calls else 0.0,
            "por_tipo": dict(sorted(by_type.items())),
        },
        "erros": {
            "timeout": errors["timeout"],
            "rate_limit": errors["rate_limit"],
            "network": errors["network"],
            "http": errors["http"],
            "outros": errors["outros"],
        },
        "desfechos": dict(
            sorted(Counter(event.final for event in ordered_events.values()).items())
        ),
        "gaps_de_cobertura": {
            "perguntas": len(gaps_questions),
            "regeneracoes": sum(event.gap_regenerations for event in ordered_events.values()),
            "aceitas_com_gap": sum(
                1
                for event in ordered_events.values()
                if event.coverage_gaps > 0 and event.final == "aceita"
            ),
        },
    }


def _report_metrics(
    report: Any,
    integrity: Mapping[str, Any],
) -> tuple[float, float | None, bool]:
    """Read the aggregate coverage with the names HEAD and E2.3 both accept.

    E2.3 renamed the aggregate to gold_citation_share and added
    citation_groundedness; at HEAD the only coverage name is citation_coverage and
    there is no citation groundedness at all.  A hard attribute read made the
    script fail in summarise -- after the paid calls and the sidecar/report were
    written, before the meta -- so both shapes are read with getattr and the shape
    is recorded in integridade.metricas_legado.
    """

    share = getattr(report, "gold_citation_share", None)
    legacy = share is None
    if share is None:
        share = getattr(report, "citation_coverage", None)
    if share is None:
        share = integrity.get("coverage_recalculada", 0.0)
    grounded = getattr(report, "citation_groundedness", None)
    return float(share), (None if grounded is None else float(grounded)), legacy


def _coverage_por_desfecho(records: Sequence[QuestionRecord]) -> dict[str, Any]:
    groups: dict[str, list[float]] = {"aceita": [], "absteve": [], "fallback": [], "outro": []}
    for record in records:
        if not record.respondivel or record.metricas is None:
            continue
        final = _record_final(record) or "outro"
        if final == "aceita":
            group = "aceita"
        elif final == "absteve_modelo":
            group = "absteve"
        elif final.startswith("fallback"):
            group = "fallback"
        else:
            group = "outro"
        groups[group].append(record.metricas.citation_coverage)
    return {name: (_mean(values) if values else None) for name, values in groups.items()}


def summarise(
    report: EvalReport,
    records: Sequence[QuestionRecord],
    plans: Mapping[str, ReplayPlan],
    events: Mapping[str, GenEvent],
    args: Any,
    *,
    ctx: RunContext,
    integrity: Mapping[str, Any],
    comparacao: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the meta from disk state and process counters; nothing is estimated."""

    answerable = [question for question in ctx.cohort if _is_answerable(question)]
    answerable_records = [record for record in records if record.respondivel]
    abstained = [record.geracao.abstencao for record in answerable_records]
    generate_ms = [event.latency_generate_ms for event in events.values() if event.calls > 0]
    verify_ms = [event.latency_verify_ms for event in events.values() if event.calls > 0]
    present_plans = [plans[question.id] for question in answerable if question.id in plans]
    categories = Counter(question.categoria for question in ctx.cohort)
    coverage, citation_groundedness, metricas_legado = _report_metrics(report, integrity)
    integrity = {**dict(integrity), "metricas_legado": metricas_legado}
    nao_medido = [dict(item) for item in NAO_MEDIDO]
    if citation_groundedness is None:
        nao_medido.append(
            {
                "campo": "medido.citation_groundedness",
                "efeito": (
                    "o run.py deste checkout não expõe citation_groundedness (HEAD, sem E2.3)"
                ),
                "como_medir": "aplicar E2.3/G3 ou recalcular do sidecar",
            }
        )
    origins = Counter(plan.on_date_origem for plan in present_plans)

    rede: dict[str, Any] = {
        "chamadas_http": None if ctx.modo != "replay" else ctx.stats.http_calls,
        "chamadas_logicas": sum(event.calls for event in events.values()) + ctx.stats.preflight,
        "preflight": ctx.stats.preflight,
        "orcamento": ctx.budget.limit if ctx.budget is not None else None,
        "orcamento_esgotado": ctx.budget.exhausted if ctx.budget is not None else None,
        "erros_transporte": dict(sorted(ctx.stats.errors.items())),
        "latencia_http_p50_ms": _numbers(ctx.stats.latency_ms)["p50"],
        "latencia_http_p95_ms": _numbers(ctx.stats.latency_ms)["p95"],
    }
    meta: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": ctx.run_id,
        "modo": ctx.modo,
        "gerado_em": datetime.now(UTC).isoformat(),
        "git_commit": _git_commit(),
        "comando": ctx.command,
        "entradas": {
            "questions": {"path": ctx.questions_path, "perguntas": len(plans)},
            "pools": {"path": ctx.pools_path, "qids": len(plans)},
            "corpus": {
                "paths": ctx.corpus_paths,
                "rows": ctx.corpus_rows,
                "deduped": ctx.corpus_deduped,
            },
        },
        "coorte": {
            "split": ctx.split,
            "limit": ctx.limit,
            "qids": [question.id for question in ctx.cohort],
            "por_categoria": dict(sorted(categories.items())),
            "respondiveis": len(answerable),
            "emergencia": categories.get("emergencia", 0),
            "fora_do_corpus": categories.get("fora_do_corpus", 0),
        },
        "recuperacao": {
            **_recovery_block(plans, answerable, ctx.cfg),
            "as_of": ctx.as_of.isoformat(),
            "as_of_origem": ctx.as_of_origem,
            "on_date_origem": dict(sorted(origins.items())),
            "fonte": f"replay:{Path(ctx.pools_path).name}",
            "data_fato_por_pergunta": {
                question.id: question.data_fato.isoformat()
                for question in answerable
                if question.data_fato is not None
            },
        },
        "llm": {
            "provider": ctx.settings.llm_provider,
            "model": ctx.model,
            "dry_run": ctx.dry_run,
            "prompt_version": PROMPT_VERSION,
            "max_attempts": ctx.max_attempts,
            "min_interval_s": ctx.min_interval,
            "max_tokens": ctx.max_tokens,
            "timeout_s": ctx.timeout,
            "http_retries": ctx.http_retries,
            "provider_only": ctx.provider_only,
            "max_devices": ctx.settings.max_devices,
            "max_devices_per_article": ctx.settings.max_devices_per_article,
            "max_context_tokens": ctx.settings.max_context_tokens,
            "max_subquestions": ctx.settings.max_subquestions,
            "query_expansion": ctx.settings.query_expansion,
            "preflight": dict(ctx.preflight) if ctx.preflight is not None else None,
        },
        "rede": rede,
        "geracao": _geracao_block(ctx.cohort, events),
        "medido": {
            "citation_coverage": coverage,
            "citation_coverage_por_desfecho": _coverage_por_desfecho(records),
            "gold_citation_share": coverage,
            "groundedness": report.groundedness,
            "citation_groundedness": citation_groundedness,
            "citation_precision": report.citation_precision,
            "abstencao_respondiveis": _mean([1.0 if value else 0.0 for value in abstained]),
            "abstention_accuracy": getattr(report, "abstention_accuracy", None),
            "emergency_routing": getattr(report, "emergency_routing", None),
            "latency_p50_ms": report.latency_p50_ms,
            "latency_p95_ms": report.latency_p95_ms,
            "latency_por_etapa": {
                "fuse": _mean([plan.fuse_ms for plan in present_plans]),
                "search": _mean([plan.search_ms for plan in present_plans]),
                "generate": _mean(generate_ms),
                "verify": _mean(verify_ms),
            },
        },
        "integridade": integrity,
        "nao_medido": nao_medido,
        "fail_on_threshold": bool(getattr(args, "fail_on_threshold", False)),
        "report_passed": bool(report.passed),
        "threshold_failures": list(report.threshold_failures),
    }
    if comparacao is not None:
        meta["comparacao"] = dict(comparacao)
    return meta


def _git_commit() -> str | None:
    head = ROOT / ".git" / "HEAD"
    try:
        text = head.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if text.startswith("ref: "):
        ref = text[5:].strip()
        try:
            return (ROOT / ".git" / ref).read_text(encoding="utf-8").strip()[:7] or None
        except OSError:
            return None
    return text[:7] or None


def _resolve_arm(payload: Any) -> tuple[dict[str, Any], str | None]:
    """Accept a flat EvalReport and the {arms: {name: report}} container.

    data/eval/arms_denso.json is the container ({"arms": {"rag_denso": {...}},
    "pure_log": [], "questions": 40}); reading it as a flat report yielded all
    None and the comparison looked empty instead of wrong.
    """

    if not isinstance(payload, Mapping):
        return {}, None
    container = payload.get("arms")
    if isinstance(container, Mapping) and container:
        name = "rag_denso" if "rag_denso" in container else str(next(iter(container)))
        arm = container.get(name)
        return (dict(arm) if isinstance(arm, Mapping) else {}), name
    return dict(payload), None


def compare_with_arms(meta: Mapping[str, Any], arms_path: str | Path) -> dict[str, Any]:
    """Compare aggregates with arms_denso.json without attributing the delta.

    It never raises: a comparison that cannot be built is reported as an error in
    the block, because losing the meta of a paid round over it would be worse.
    """

    source = Path(arms_path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "fonte": str(source),
            "pareado": False,
            "erro": f"{type(exc).__name__}: {exc}",
        }
    arms, arm_name = _resolve_arm(payload)
    if not arms:
        return {
            "fonte": str(source),
            "pareado": False,
            "erro": "formato não reconhecido: esperado EvalReport ou {'arms': {nome: report}}",
        }
    measured = meta.get("medido") or {}
    recovery = meta.get("recuperacao") or {}
    rows = {
        "recall_at_10": (recovery.get("recall_at_10"), arms.get("recall_at_10")),
        "citation_coverage": (
            measured.get("citation_coverage"),
            arms.get("citation_coverage", arms.get("gold_citation_share")),
        ),
        "groundedness": (measured.get("groundedness"), arms.get("groundedness")),
        "citation_precision": (measured.get("citation_precision"), arms.get("citation_precision")),
        "abstention_accuracy": (
            measured.get("abstention_accuracy"),
            arms.get("abstention_accuracy"),
        ),
        "latency_p50_ms": (measured.get("latency_p50_ms"), arms.get("latency_p50_ms")),
    }
    return {
        "fonte": str(source),
        "braco": arm_name,
        "pareado": False,
        "n_replay": (meta.get("coorte") or {}).get("respondiveis"),
        "n_braco": arms.get("n_questions"),
        "linhas": {name: {"replay": left, "braco": right} for name, (left, right) in rows.items()},
        "leitura": [
            "recuperação replay != produção: a lista vem do snapshot de 09/11 "
            "(_pools_150.json, não versionado); o gold de q032/q036/q038 não está em nenhuma "
            "lista (teto medível 0.90, renderizado 0.7905) e nenhum ganho pode ser atribuído "
            "a elas.",
            "modelo diferente e não registrado no braço: arms_denso.json não guarda o modelo, "
            f"a rodada usa {(meta.get('llm') or {}).get('model')}; a diferença de cobertura não "
            "isola prompt: mistura modelo, prompt e recuperação.",
            "a métrica do harness não é só do modelo: quando a geração falha e cai em "
            "build_safe_answer, as citações do fallback são os dispositivos recuperados e "
            "entram em citation_coverage; ler junto de cobertura_por_desfecho.",
            "citação de ancestral: _render_answer acrescenta o artigo-pai; a cobertura é sobre o "
            "conjunto pós-acréscimo (constante entre braço e replay) e não é 'o que o modelo "
            "escolheu'.",
            "comparação agregada, não pareada: arms_denso.json não tem par por pergunta.",
        ],
    }


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay benchmark: geração sobre recuperação congelada (E2.0)."
    )
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    parser.add_argument("--pools", default=str(DEFAULT_POOLS))
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    parser.add_argument("--seed", default=str(DEFAULT_SEED))
    parser.add_argument("--split", default="test")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--qids", default=None)
    parser.add_argument("--pools-variant", choices=("raw", "expanded"), default="expanded")
    parser.add_argument("--lexical-weight", type=float, default=0.2)
    parser.add_argument("--rrf-k", type=int, default=60)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--cap", type=int, default=3)
    parser.add_argument("--cap-mode", choices=("item", "production"), default="item")
    parser.add_argument(
        "--as-of", default=None, help="AAAA-MM-DD quando a pergunta não tem data_fato"
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument(
        "--min-interval",
        type=float,
        default=None,
        help=f"segundos entre chamadas; default {FREE_MIN_INTERVAL:g} para modelos free",
    )
    parser.add_argument("--max-tokens", type=int, default=900)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--http-retries", type=int, default=2)
    parser.add_argument("--provider-only", default="")
    parser.add_argument("--max-calls", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preflight", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--runs-dir", default=str(DEFAULT_RUNS_DIR))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--progress", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--compare-arms", default=None)
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--fail-on-threshold", action="store_true")
    return parser


def _resolve_qids(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _corpus_paths(corpus: str | Path, seed: str | Path | None) -> list[Path]:
    base = Path(corpus)
    if base.is_dir():
        paths = sorted(base.glob("*.jsonl"))
    elif base.is_file():
        paths = [base]
    else:
        raise ValueError(f"corpus ausente: {base}")
    if not paths:
        raise ValueError(f"nenhum *.jsonl em {base}")
    if seed is not None:
        seed_path = Path(seed)
        if seed_path.is_file():
            if seed_path not in paths:
                paths.append(seed_path)
        else:
            print(f"aviso: seed ausente, ignorada: {seed_path}", file=sys.stderr)
    return paths


#: Disables the .env file: pydantic-settings reads it at runtime but mypy does not
#: know the private init keyword, so it goes through a typed mapping.
NO_ENV_FILE: dict[str, Any] = {"_env_file": None}


def _settings_for(args: argparse.Namespace, min_interval: float) -> Settings:
    base = Settings(**NO_ENV_FILE) if args.dry_run else Settings()
    cap = args.cap if args.cap and args.cap > 0 else base.max_devices_per_article
    update: dict[str, Any] = {
        "max_devices": args.top_k,
        "max_devices_per_article": cap,
        "llm_max_tokens": args.max_tokens,
        "llm_timeout": args.timeout,
        "llm_min_interval_seconds": min_interval,
        "openrouter_max_retries": args.http_retries,
        "openrouter_provider_only": args.provider_only,
    }
    if args.dry_run:
        update["llm_provider"] = "mock"
    return base.model_copy(update=update)


def _replay_config(args: argparse.Namespace, pools_path: str | Path) -> ReplayConfig:
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    return ReplayConfig(
        variant=args.pools_variant,
        lexical_weight=args.lexical_weight,
        rrf_k=args.rrf_k,
        top_k=args.top_k,
        cap=args.cap or None,
        cap_mode=args.cap_mode,
        as_of=as_of,
        profile_stem=Path(pools_path).stem,
    )


def _default_run_id(args: argparse.Namespace, count: int) -> str:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%S")
    split = args.split or "all"
    return f"replay-{args.pools_variant}-{split}-{count}q-{stamp}"


def _write_progress(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False))
        handle.write("\n")


def _load_pools(path: str | Path) -> dict[str, dict[str, Any]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: pool deve ser um objeto qid -> entrada")
    pools: dict[str, dict[str, Any]] = {}
    for key, value in payload.items():
        if not isinstance(value, Mapping):
            raise ValueError(f"{path}: entrada {key!r} não é um objeto")
        pools[str(key)] = dict(value)
    return pools


def load_corpus_rows(
    paths: Sequence[str | Path],
    *,
    stats: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Read the corpus files and apply the in-memory dedupe rule."""

    rows = load_corpus(paths)
    if stats is not None:
        stats["rows"] = len(rows)
    return dedupe_corpus_rows(rows)


def _preflight(
    llm: LLMClient,
    settings: Settings,
    stats: RunStats,
    budget: CallBudget,
) -> tuple[bool, float]:
    if not budget.take():
        print("preflight impossível: orçamento de chamadas esgotado", file=sys.stderr)
        return False, 0.0
    stats.preflight = 1
    started = time.perf_counter()
    try:
        llm.complete(
            "Responda apenas com a palavra ok.",
            "ok",
            timeout=settings.llm_timeout,
        )
    except Exception as exc:
        print(f"preflight falhou ({classify_llm_error(exc)}): {exc}", file=sys.stderr)
        return False, (time.perf_counter() - started) * 1000.0
    return True, (time.perf_counter() - started) * 1000.0


def _integrity(
    report: EvalReport,
    records: Sequence[QuestionRecord],
) -> dict[str, Any]:
    coverage: list[float] = []
    for record in records:
        if record.respondivel and record.metricas is not None:
            coverage.append(record.metricas.citation_coverage)
    recomputed = _mean(coverage)
    # citation_coverage exists at HEAD and with E2.3; gold_citation_share only
    # with E2.3.  The recomputed mean is the last resort, never a fabrication.
    aggregate: float = float(recomputed)
    for name in ("citation_coverage", "gold_citation_share"):
        value = getattr(report, name, None)
        if value is not None:
            aggregate = float(value)
            break
    return {
        "registros": len(records),
        "recarregados": len(records),
        "respondiveis": len(coverage),
        "coverage_recalculada": recomputed,
        "bate_com_agregado": math.isclose(recomputed, aggregate, rel_tol=0.0, abs_tol=1e-12),
        "agregado": {
            "recall_at_10": report.recall_at_10,
            "citation_coverage": aggregate,
            "groundedness": report.groundedness,
            "n_questions": report.n_questions,
        },
    }


def _print_summary(
    report: EvalReport,
    records: Sequence[QuestionRecord],
    events: Mapping[str, GenEvent],
    meta: Mapping[str, Any],
    *,
    stream: Any = None,
) -> None:
    out = stream or sys.stdout
    for record in records:
        event = events.get(record.qid)
        final = event.final if event is not None else "?"
        calls = event.calls if event is not None else 0
        print(
            f"{record.qid}\tresp={record.respondivel}\tfinal={final}"
            f"\tcalls={calls}\tretrieved={len(record.retrieved)}"
            f"\tabstencao={record.geracao.abstencao}",
            file=out,
        )
    print(
        "-" * 40 + "\n"
        f"run_id={meta.get('run_id')} registros={len(records)}"
        f" respondiveis={(meta.get('coorte') or {}).get('respondiveis')}\n"
        f"recall@10={report.recall_at_10:.6f}"
        f" cobertura={report.citation_coverage:.6f}"
        f" groundedness={report.groundedness:.6f}"
        f" precisao={report.citation_precision:.6f}\n"
        f"chamadas={(meta.get('geracao') or {}).get('chamadas')}"
        f" http={(meta.get('rede') or {}).get('chamadas_http')}"
        f" p13={json.dumps((meta.get('geracao') or {}).get('p13'), ensure_ascii=False)}",
        file=out,
    )


# --------------------------------------------------------------------------- run


def _reuse_as_of(meta_path: Path, requested: date | None) -> tuple[date, str]:
    """The reference date for a reconstruction: --as-of, else the previous meta.

    Recomputing with date.today() would change which version is hydrated on a
    later day, so a reconstruction without either source is a setup error.
    """

    if requested is not None:
        return requested, "argumento"
    previous: Any = {}
    try:
        previous = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    block = previous.get("recuperacao") if isinstance(previous, Mapping) else None
    raw = block.get("as_of") if isinstance(block, Mapping) else None
    if raw:
        try:
            return date.fromisoformat(str(raw)[:10]), "meta"
        except ValueError:
            pass
    raise ValueError(
        "--report-only precisa de --as-of ou de um meta anterior com recuperacao.as_of; "
        "a data nunca é recalculada com today()"
    )


def report_only(
    run_id: str,
    runs_dir: str | Path,
    *,
    questions_path: str | Path = DEFAULT_QUESTIONS,
    pools_path: str | Path = DEFAULT_POOLS,
    corpus: str | Path = DEFAULT_CORPUS,
    seed: str | Path | None = DEFAULT_SEED,
    split: str | None = "test",
    limit: int | None = 40,
    qids: Sequence[str] | None = None,
    cfg: ReplayConfig | None = None,
    arms_path: str | Path | None = None,
) -> dict[str, Any]:
    """Rebuild the meta from the sidecar + report, with no LLM and no network."""

    runs = Path(runs_dir)
    jsonl_path = runs / f"{run_id}.jsonl"
    report_path = runs / f"{run_id}.json"
    if not jsonl_path.is_file():
        raise ValueError(f"sidecar ausente: {jsonl_path}")
    if not report_path.is_file():
        raise ValueError(f"agregado ausente: {report_path}")

    questions = load_questions(questions_path)
    pools = _load_pools(pools_path)
    corpus_paths = _corpus_paths(corpus, seed)
    stats_counts: dict[str, int] = {}
    rows = load_corpus_rows(corpus_paths, stats=stats_counts)
    cohort = select_cohort(questions, split=split, limit=limit, qids=qids)
    as_of, as_of_origem = _reuse_as_of(runs / f"{run_id}.meta.json", cfg.as_of if cfg else None)
    config = replace(cfg or ReplayConfig(profile_stem=Path(pools_path).stem), as_of=as_of)
    settings = Settings(**NO_ENV_FILE)
    repo = InMemoryRepo(rows)
    planner = LegalRAGPipeline(repo=repo, settings=settings)
    plans = {question.id: build_plan(repo, planner, question, pools, config) for question in cohort}
    report = EvalReport.model_validate(json.loads(report_path.read_text(encoding="utf-8")))
    records = read_records(jsonl_path)

    events: dict[str, GenEvent] = {}
    for record in records:
        block = _trace_extra(record).get("generation")
        event = GenEvent()
        if isinstance(block, Mapping):
            event.attempts = int(block.get("attempts") or 0)
            event.calls = int(block.get("calls") or 0)
            event.schema_errors = int(block.get("schema_errors") or 0)
            rejections = block.get("rejections")
            event.rejections = list(rejections) if isinstance(rejections, list) else []
            event.coverage_gaps = int(block.get("coverage_gaps") or 0)
            event.final = str(block.get("final") or "pendente")
            motivo = block.get("abstain_reason")
            event.abstain_reason = str(motivo) if motivo is not None else None
            kind = block.get("error_kind")
            event.error_kind = str(kind) if kind is not None else None
        events[record.qid] = event

    ctx = RunContext(
        run_id=run_id,
        command=["--report-only", f"--run-id={run_id}"],
        questions_path=str(questions_path),
        pools_path=str(pools_path),
        corpus_paths=[str(path) for path in corpus_paths],
        corpus_rows=int(stats_counts.get("rows", 0)),
        corpus_deduped=len(rows),
        split=split,
        limit=limit,
        qids=list(qids) if qids else None,
        as_of=as_of,
        as_of_origem=as_of_origem,
        cfg=config,
        settings=settings,
        dry_run=False,
        max_attempts=2,
        min_interval=0.0,
        max_tokens=settings.llm_max_tokens,
        timeout=settings.llm_timeout,
        http_retries=settings.openrouter_max_retries,
        provider_only="",
        model=_recorded_model(records),
        stats=RunStats(),
        budget=None,
        preflight=None,
        cohort=cohort,
        modo="report_only",
    )
    meta = summarise(
        report,
        records,
        plans,
        events,
        argparse.Namespace(fail_on_threshold=False),
        ctx=ctx,
        integrity=_integrity(report, records),
    )
    if arms_path is not None:
        try:
            meta["comparacao"] = compare_with_arms(meta, arms_path)
        except Exception as exc:
            print(f"aviso: comparação com o braço falhou: {exc}", file=sys.stderr)
            meta["comparacao"] = {
                "fonte": str(arms_path),
                "pareado": False,
                "erro": f"{type(exc).__name__}: {exc}",
            }
    return meta


def _recorded_model(records: Sequence[QuestionRecord]) -> str:
    """The model recorded in the sidecar trace, when there is one.

    Trace.model is a declared field (src/eval/records.py), so the value our own
    writer puts there never reaches model_extra: reading only the extras made
    --report-only record llm.model="".
    """

    for record in records:
        trace = record.trace
        declared = getattr(trace, "model", None) if trace is not None else None
        if declared:
            return str(declared)
        model = _trace_extra(record).get("model")
        if model:
            return str(model)
    return ""


def _run(args: argparse.Namespace, llm_factory: Any) -> int:
    split = args.split or None
    qids = _resolve_qids(args.qids)
    runs_dir = Path(args.runs_dir)
    dry_run = bool(args.dry_run)
    min_interval = (
        args.min_interval
        if args.min_interval is not None
        else (FREE_MIN_INTERVAL if "free" in str(args.model) else 0.0)
    )
    max_attempts = max(1, int(args.max_attempts))
    # CLI values that only fail deep inside the run are setup errors: they must be
    # exit 2 with a message, never a traceback (and never a silent widening).
    try:
        cfg = _replay_config(args, args.pools)
    except ValueError as exc:
        print(f"erro de setup: {exc}", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit <= 0:
        print(
            "erro de setup: --limit deve ser positivo (0/negativo não vira 'sem limite')",
            file=sys.stderr,
        )
        return 2
    as_of = cfg.as_of or date.today()
    as_of_origem = "argumento" if cfg.as_of is not None else "hoje"

    if args.report_only:
        return _run_report_only(args, runs_dir, split, qids, cfg)

    try:
        questions = load_questions(args.questions)
        pools = _load_pools(args.pools)
        corpus_paths = _corpus_paths(args.corpus, args.seed)
        corpus_counts: dict[str, int] = {}
        rows = load_corpus_rows(corpus_paths, stats=corpus_counts)
    except (OSError, ValueError) as exc:
        print(f"erro de setup: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print("erro de setup: corpus vazio", file=sys.stderr)
        return 2

    cohort = select_cohort(questions, split=split, limit=args.limit, qids=qids)
    if not cohort:
        print("erro de setup: coorte vazia", file=sys.stderr)
        return 2

    answerable = sum(1 for question in cohort if _is_answerable(question))
    max_calls = args.max_calls
    if max_calls is None:
        max_calls = answerable * DEFAULT_MAX_CALLS_PER_ANSWERABLE + DEFAULT_MAX_CALLS_MARGIN
    max_calls = max(0, int(max_calls))
    settings = _settings_for(args, min_interval)
    run_id = args.run_id or _default_run_id(args, len(cohort))

    stats = RunStats()
    try:
        if dry_run:
            llm: LLMClient = MockLLM(model_name="mock")
        elif llm_factory is not None:
            llm = CountingLLM(llm_factory(), stats)
        else:
            llm = CountingLLM(get_llm(settings, model=args.model), stats)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    repo = InMemoryRepo(rows)
    planner = LegalRAGPipeline(repo=repo, settings=settings)
    plans = {question.id: build_plan(repo, planner, question, pools, cfg) for question in cohort}
    budget = CallBudget(limit=int(max_calls))
    events = {question.id: GenEvent() for question in cohort}
    pipeline = ReplayPipeline(
        repo=repo,
        settings=settings,
        llm=llm,
        plans=plans,
        max_attempts=max_attempts,
        budget=budget,
        events=events,
    )
    pipeline.config = cfg

    preflight: dict[str, Any] | None = None
    if not dry_run and args.preflight:
        ok, latency = _preflight(llm, settings, stats, budget)
        preflight = {"ok": ok, "latency_ms": latency}
        if not ok:
            return 2

    suspicious = 0
    for plan in plans.values():
        if plan.present and plan.after_cap_n:
            ratio = len(plan.resolution.missing) / plan.after_cap_n
            if ratio > MISSING_GUARD:
                suspicious += 1
                print(
                    f"aviso: hidratação suspeita em {plan.qid}:"
                    f" {len(plan.resolution.missing)}/{plan.after_cap_n} sem versão local",
                    file=sys.stderr,
                )
    if suspicious:
        print(f"aviso: {suspicious} pergunta(s) com hidratação suspeita", file=sys.stderr)

    progress = args.progress if args.progress is not None else not dry_run
    progress_path = runs_dir / f"{run_id}.progress.jsonl"
    if progress and progress_path.is_file():
        progress_path.unlink()

    precomputed: dict[str, EvalResult] = {}
    for question in cohort:
        evaluation = pipeline.run(question.model_dump(mode="json"))
        precomputed[question.id] = evaluation
        if progress:
            event = events[question.id]
            _write_progress(
                progress_path,
                {
                    "qid": question.id,
                    "final": event.final,
                    "calls": event.calls,
                    "abstained": evaluation.abstained,
                    "latency_ms": evaluation.latency_ms,
                },
            )

    jsonl_path = runs_dir / f"{run_id}.jsonl"
    report_path = runs_dir / f"{run_id}.json"
    try:
        report = run_eval(
            cohort,
            pipeline=lambda payload: precomputed[str(payload.get("id"))],
            out_path=report_path,
            run_id=run_id,
            jsonl_path=jsonl_path,
        )
    except (OSError, TypeError, ValueError) as exc:
        print(f"erro ao agregar a rodada: {exc}", file=sys.stderr)
        return 2

    records = read_records(jsonl_path)
    integrity = _integrity(report, records)
    ctx = RunContext(
        run_id=run_id,
        command=list(sys.argv),
        questions_path=str(args.questions),
        pools_path=str(args.pools),
        corpus_paths=[str(path) for path in corpus_paths],
        corpus_rows=int(corpus_counts.get("rows", 0)),
        corpus_deduped=len(rows),
        split=split,
        limit=args.limit,
        qids=qids,
        as_of=as_of,
        as_of_origem=as_of_origem,
        cfg=cfg,
        settings=settings,
        dry_run=dry_run,
        max_attempts=max_attempts,
        min_interval=min_interval,
        max_tokens=args.max_tokens,
        timeout=args.timeout,
        http_retries=args.http_retries,
        provider_only=args.provider_only,
        model=str(args.model),
        stats=stats,
        budget=budget,
        preflight=preflight,
        cohort=cohort,
    )
    meta = summarise(report, records, plans, events, args, ctx=ctx, integrity=integrity)
    if args.compare_arms:
        try:
            meta["comparacao"] = compare_with_arms(meta, args.compare_arms)
        except Exception as exc:  # a comparação não pode custar a rodada
            print(f"aviso: comparação com o braço falhou: {exc}", file=sys.stderr)
            meta["comparacao"] = {
                "fonte": str(args.compare_arms),
                "pareado": False,
                "erro": f"{type(exc).__name__}: {exc}",
            }
    meta_path = runs_dir / f"{run_id}.meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    _print_summary(report, records, events, meta)
    print(f"artefatos: {jsonl_path} | {report_path} | {meta_path}", file=sys.stderr)

    others = (meta["geracao"]["erros"] or {}).get("outros", 0)
    fallbacks = (meta["geracao"]["desfechos"] or {}).get("fallback_llm", 0)
    if others or fallbacks:
        print(
            f"AVISO: {fallbacks} pergunta(s) em fallback_llm e {others} com erro 'outro' "
            "(HTTP 200 sem conteúdo). Se o modelo for de raciocínio, --max-tokens "
            f"{args.max_tokens} pode ter sido consumido pelo reasoning: rode com "
            "--max-tokens 0 para reproduzir produção.",
            file=sys.stderr,
        )

    if not any(plan.present for plan in plans.values()):
        print("nenhuma pergunta da coorte tem pool: nada foi avaliado", file=sys.stderr)
    if (meta["recuperacao"]["hidratacao"] or {}).get("suspeita"):
        print("AVISO: hidratação suspeita (>20% de missing); ver meta.recuperacao", file=sys.stderr)

    if args.fail_on_threshold and not report.passed:
        return 1
    return 0


def _run_report_only(
    args: argparse.Namespace,
    runs_dir: Path,
    split: str | None,
    qids: list[str] | None,
    cfg: ReplayConfig,
) -> int:
    run_id = args.run_id
    if not run_id:
        print("--report-only exige --run-id", file=sys.stderr)
        return 2
    try:
        meta = report_only(
            run_id,
            runs_dir,
            questions_path=args.questions,
            pools_path=args.pools,
            corpus=args.corpus,
            seed=args.seed,
            split=split,
            limit=args.limit,
            qids=qids,
            cfg=cfg,
            arms_path=args.compare_arms,
        )
    except (OSError, ValueError) as exc:
        print(f"erro de setup: {exc}", file=sys.stderr)
        return 2
    meta_path = runs_dir / f"{run_id}.meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(f"meta reconstruído: {meta_path}")
    return 0


def main(argv: Sequence[str] | None = None, *, llm_factory: Any = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return _run(args, llm_factory)


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
