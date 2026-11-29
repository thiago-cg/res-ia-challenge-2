"""Rodada de avaliacao ao vivo (E4.2): full e retrieval, sem depender de Qdrant.

Dois modos, dois contratos:

- full: run_eval com make_eval_pipeline(build_default_pipeline(settings, None)),
  sidecar v1 (eval/question/v1) e meta de procedencia.  A geracao chama o LLM
  remoto; --dry-run troca o cliente por MockLLM e nenhuma chamada de chat sai.
- retrieval: sem LLM; pipeline.retrieve(..., coletar_pools=True) por pergunta,
  JSONL proprio (live-retrieval/v1) e um JSON de agregados.  Nao ha geracao,
  entao nada aqui pode ser gravado como registro v1.

O runner roda o sistema como ele esta hoje: RETRIEVAL_PATH=fallback com
Postgres FTS + pgvector (DENSE_BACKEND=pgvector).  Os overrides sao aplicados
em processo via model_copy e registrados no meta; o .env nunca e editado.

Uso:
  python scripts/run_live_eval.py --mode retrieval --limit 3 \\
      --out .agwork/e42/live-retrieval.json --jsonl .agwork/e42/live-retrieval.jsonl
  python scripts/run_live_eval.py --mode full --limit 40 --model openrouter/free

Exit codes: 0 medido (mesmo com threshold_failures no relatorio), 1 rodada
abortada pela guarda de falhas consecutivas, 2 erro de setup/argumento.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.eval.metrics import (  # noqa: E402
    article_recall_at_k,
    latency_percentiles,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.eval.pipeline import facts_from_question, make_eval_pipeline  # noqa: E402
from src.eval.run import (  # noqa: E402
    EvalQuestion,
    PipelineResult,
    load_questions,
    run_eval,
)
from src.generate.llm import LLMUnavailable, MockLLM  # noqa: E402
from src.generate.prompt import PROMPT_VERSION  # noqa: E402

DEFAULT_QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
DEFAULT_RUNS_DIR = ROOT / "data" / "eval" / "runs"
DEFAULT_MODEL = "openrouter/free"
DEFAULT_MIN_INTERVAL = 15.0
DEFAULT_MAX_FALHAS = 5
DEFAULT_LIMIT = 40
K = 10
POOL_K = 50

META_SCHEMA = "live-eval/v1"
RETRIEVAL_SCHEMA = "live-retrieval/v1"
AGGREGATES_SCHEMA = "live-retrieval-aggregates/v1"
RUNNER = "scripts/run_live_eval.py"

#: Prefixo literal de build_safe_answer (src/generate/fallback.py:166): a
#: geracao nao produziu resposta e caiu no fallback.  Abstencoes legitimas usam
#: outro texto, entao o prefixo (e nao o booleano abstencao) separa os dois.
FALLBACK_PREFIX = "Não consegui gerar uma resposta com segurança"

PROTECTED_DIR = (ROOT / "data" / "eval").resolve()
PROTECTED_GLOB = "benchmark_*.json"

#: Variaveis de ambiente que mudam o que a rodada mede.  So as presentes entram
#: no meta: ausente nao e override, e listar null falsearia a procedencia.
ENV_KEYS = (
    "RETRIEVAL_PATH",
    "DENSE_BACKEND",
    "EMBEDDING_PROVIDER",
    "LLM_PROVIDER",
    "OPENROUTER_MODEL",
    "OPENROUTER_PROVIDER_ONLY",
    "OPENROUTER_ZDR",
    "OPENROUTER_DATA_COLLECTION",
    "OPENROUTER_EMBEDDING_DIMENSIONS",
    "LLM_MIN_INTERVAL_SECONDS",
    "MAX_DEVICES",
    "MAX_DEVICES_PER_ARTICLE",
    "QUERY_EXPANSION",
    "QUERY_REWRITE",
)


class SetupError(RuntimeError):
    """Erro de setup: sempre exit 2, sem traceback."""


class RunAborted(LLMUnavailable):
    """Guarda de falhas consecutivas disparou; a rodada para antes de queimar horas."""

    def __init__(self, failures: int, qid: str) -> None:
        self.failures = failures
        self.qid = qid
        super().__init__(
            f"abortado: {failures} falhas consecutivas de geracao (ultima pergunta: {qid})"
        )


@dataclass(frozen=True)
class Artifacts:
    out: Path
    jsonl: Path
    meta: Path
    run_id: str


@dataclass(frozen=True)
class Cohort:
    split: str
    limit: int
    questions: tuple[EvalQuestion, ...]


# --------------------------------------------------------------------------- coorte/artefatos


def select_cohort(
    questions: Sequence[EvalQuestion],
    *,
    split: str = "test",
    limit: int = 0,
    qids: Sequence[str] | None = None,
) -> list[EvalQuestion]:
    """Filtra split, depois qids, depois limit (0 = todas). Ordem do arquivo."""

    if split not in {"all", "dev", "test"}:
        raise SetupError(f"--split invalido: {split!r}; use dev, test ou all")
    selected = [question for question in questions if split == "all" or question.split == split]
    if qids:
        wanted = {item.strip() for item in qids if item.strip()}
        selected = [question for question in selected if question.id in wanted]
    if limit > 0:
        selected = selected[:limit]
    return selected


def resolve_artifacts(args: argparse.Namespace) -> Artifacts:
    """--out/--jsonl/--meta; default data/eval/runs/<run_id>.* por modo."""

    stem = "live-retrieval" if args.mode == "retrieval" else "live-eval"
    out = Path(args.out) if args.out is not None else DEFAULT_RUNS_DIR / f"{stem}.json"
    jsonl = Path(args.jsonl) if args.jsonl is not None else out.with_suffix(".jsonl")
    meta = Path(args.meta) if args.meta is not None else out.with_suffix(".meta.json")
    return Artifacts(out=out, jsonl=jsonl, meta=meta, run_id=out.stem)


def refuse_protected_artifacts(artifacts: Artifacts) -> None:
    """Artefatos versionados de outra rodada nunca sao sobrescritos."""

    for flag, path in (
        ("--out", artifacts.out),
        ("--jsonl", artifacts.jsonl),
        ("--meta", artifacts.meta),
    ):
        resolved = path.resolve()
        try:
            resolved.relative_to(PROTECTED_DIR)
        except ValueError:
            continue
        if resolved.match(PROTECTED_GLOB):
            raise SetupError(
                f"{flag}={path} e um artefato versionado de outra rodada "
                f"(data/eval/benchmark_*.json); escolha outro caminho"
            )


# --------------------------------------------------------------------------- settings


def resolve_settings(
    base: Settings, args: argparse.Namespace
) -> tuple[Settings, dict[str, Any], list[str]]:
    """Overrides em processo, com a lista dos que vieram explicitos do CLI.

    O modo retrieval nao toca em modelo/zdr/pin: sem LLM, mexer em zdr mudaria a
    privacidade das chamadas de embedding sem nenhum ganho de medicao.
    """

    dense_backend = args.dense_backend or "pgvector"
    dimensions = (
        args.embedding_dimensions if args.embedding_dimensions is not None else 1024
    )
    if dimensions <= 0:
        raise SetupError("--embedding-dimensions deve ser > 0")

    overrides: dict[str, Any] = {
        "retrieval_path": "fallback",
        "dense_backend": dense_backend,
        "openrouter_embedding_dimensions": dimensions,
    }
    if args.dry_run:
        # Sem rede de verdade: rewriter e reranker LLM tambem nao podem ser
        # construidos, senao "--dry-run nao chama chat" seria falso (achado A2).
        overrides["query_rewrite"] = "none"
        overrides["rerank_provider"] = "none"
    explicit: list[str] = []
    if args.dense_backend is not None:
        explicit.append("dense_backend")
    if args.embedding_dimensions is not None:
        explicit.append("openrouter_embedding_dimensions")

    if args.mode == "full":
        model = args.model or DEFAULT_MODEL
        if args.model is not None:
            explicit.append("openrouter_model")
        if args.zdr is None:
            # Sem flag, o zdr herdado dos settings vence: o default do projeto e
            # fail-closed (true) e desligar e decisao explicita do operador, nunca
            # um efeito colateral de escolher um modelo gratuito (achado A4/A9).
            zdr: bool | None = base.openrouter_zdr
        else:
            zdr = args.zdr
            explicit.append("openrouter_zdr")
        provider_only = args.provider_only if args.provider_only is not None else ""
        if args.provider_only is not None:
            explicit.append("openrouter_provider_only")
        min_interval = (
            args.min_interval if args.min_interval is not None else DEFAULT_MIN_INTERVAL
        )
        if min_interval < 0:
            raise SetupError("--min-interval deve ser >= 0")
        if args.min_interval is not None:
            explicit.append("llm_min_interval_seconds")
        overrides.update(
            {
                "openrouter_model": model,
                "openrouter_provider_only": provider_only,
                "openrouter_zdr": zdr,
                "llm_min_interval_seconds": min_interval,
            }
        )
    elif any(
        value is not None
        for value in (args.model, args.provider_only, args.zdr, args.min_interval)
    ):
        print(
            "aviso: --model/--provider-only/--zdr/--min-interval sao ignorados no "
            "modo retrieval (sem LLM)",
            file=sys.stderr,
        )

    return base.model_copy(update=overrides), overrides, sorted(explicit)


def settings_snapshot(settings: Settings) -> dict[str, Any]:
    """Settings efetivos que mudam o que a rodada mede (sem chaves de API)."""

    return {
        "retrieval_path": settings.retrieval_path,
        "dense_backend": settings.dense_backend,
        "database_url": _redact_dsn(settings.database_url),
        "qdrant_url": settings.qdrant_url,
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.openrouter_embedding_model,
        "embedding_dimensions": settings.openrouter_embedding_dimensions,
        "llm_provider": settings.llm_provider,
        "llm_model": settings.openrouter_model,
        "provider_only": settings.openrouter_provider_only,
        "zdr": settings.openrouter_zdr,
        "data_collection": settings.openrouter_data_collection,
        "prompt_version": PROMPT_VERSION,
        "min_interval_s": settings.llm_min_interval_seconds,
        "max_devices": settings.max_devices,
        "max_devices_per_article": settings.max_devices_per_article,
        "max_context_tokens": settings.max_context_tokens,
        "query_expansion": settings.query_expansion,
        "query_rewrite": settings.query_rewrite,
        "hybrid_lexical_weight": settings.hybrid_lexical_weight,
        "rerank_provider": settings.rerank_provider,
        "max_subquestions": settings.max_subquestions,
        "llm_timeout_s": settings.llm_timeout,
        "llm_max_tokens": settings.llm_max_tokens,
    }


def _redact_dsn(url: str) -> str:
    """Mesmo host/banco no meta, sem a senha da URL."""

    return re.sub(r"(?<=://)[^/@]+@", "***@", url)


# --------------------------------------------------------------------------- retrieval


def is_answerable(question: EvalQuestion) -> bool:
    """Mesmo criterio de src/eval/run.py (_is_answerable), sem importar o privado."""

    return bool(question.device_ids) and question.categoria not in {
        "emergencia",
        "fora_do_corpus",
    }


def run_retrieval(
    pipeline: Any,
    questions: Sequence[EvalQuestion],
    *,
    run_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Uma linha por pergunta; o pool coletado e evidencia, nao insumo."""

    retrieve = getattr(pipeline, "retrieve", None)
    if not callable(retrieve):
        raise SetupError(
            "modo retrieval exige pipeline.retrieve(message, facts, coletar_pools=True); "
            f"o pipeline recebido e {type(pipeline).__name__}"
        )

    rows: list[dict[str, Any]] = []
    for question in questions:
        facts = facts_from_question(question.model_dump(mode="json"))
        started = time.perf_counter()
        evidence = retrieve(question.pergunta, facts, coletar_pools=True)
        latency_ms = (time.perf_counter() - started) * 1000.0
        pools = getattr(evidence, "pools", None)
        rows.append(
            {
                "schema": RETRIEVAL_SCHEMA,
                "run_id": run_id,
                "qid": question.id,
                "categoria": question.categoria,
                "gold": list(question.device_ids),
                "retrieved": [str(item) for item in getattr(evidence, "retrieved_ids", ())],
                "abstain_reason": getattr(evidence, "abstain_reason", None),
                "pool": (
                    {str(name): [str(item) for item in ids] for name, ids in pools.items()}
                    if pools
                    else {}
                ),
                "latency_ms": latency_ms,
            }
        )
    return rows, aggregate_retrieval(questions, rows)


def aggregate_retrieval(
    questions: Sequence[EvalQuestion],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Agregados do retrieval; media sem denominador e null, nunca 0."""

    by_qid = {str(row["qid"]): row for row in rows}
    pairs = [(question, by_qid[question.id]) for question in questions if question.id in by_qid]
    answerable = [(question, row) for question, row in pairs if is_answerable(question)]

    recall_values = [
        recall_at_k(list(row["retrieved"]), question.device_ids, K)
        for question, row in answerable
    ]
    article_values = [
        article_recall_at_k(list(row["retrieved"]), question.device_ids, K)
        for question, row in answerable
    ]
    per_question_values = [
        recall_per_question(list(row["retrieved"]), question.device_ids, K)
        for question, row in answerable
    ]
    mrr_values = [
        mrr_at_k(list(row["retrieved"]), question.device_ids, K) for question, row in answerable
    ]
    ndcg_values = [
        ndcg_at_k(list(row["retrieved"]), question.device_ids, K) for question, row in answerable
    ]

    pool_recall: dict[str, float] = {}
    sources = sorted({source for _, row in answerable for source in row["pool"]})
    for source in sources:
        # Fonte nao consultada naquela pergunta nao entra no denominador: nao e
        # um miss medido, e uma pergunta onde aquela fonte nao foi usada.
        values = [
            recall_at_k(list(row["pool"][source])[:POOL_K], question.device_ids, POOL_K)
            for question, row in answerable
            if source in row["pool"]
        ]
        if values:
            pool_recall[source] = _mean(values)

    missing: list[str] = []
    for question, row in answerable:
        union: set[str] = set()
        for ids in row["pool"].values():
            union |= set(list(ids)[:POOL_K])
        for device_id in question.device_ids:
            if device_id not in union:
                missing.append(f"{question.id}:{device_id}")

    p50, p95 = _latency_percentiles([float(row["latency_ms"]) for row in rows])
    nao_medido: list[str] = []
    if not answerable:
        nao_medido.append(
            "recall/article_recall/recall_per_question/MRR/nDCG/gold_ausente_no_pool: "
            "nenhuma pergunta respondivel na coorte (device_ids vazio, emergencia ou "
            "fora_do_corpus)"
        )
    if not pool_recall:
        nao_medido.append(
            "pool_recall_at_50: nenhuma pergunta respondivel trouxe pool por fonte "
            "(coleta desligada ou pipeline sem retrieve com coletar_pools)"
        )
    if p50 is None or p95 is None:
        nao_medido.append("latency_ms_p50/p95: nenhuma linha medida")

    return {
        "schema": AGGREGATES_SCHEMA,
        "run_id": str(rows[0]["run_id"]) if rows else None,
        "n_perguntas": len(rows),
        "n_respondiveis": len(answerable),
        "recall_at_10": _mean_or_none(recall_values),
        "article_recall_at_10": _mean_or_none(article_values),
        "recall_per_question": _mean_or_none(per_question_values),
        "mrr_at_10": _mean_or_none(mrr_values),
        "ndcg_at_10": _mean_or_none(ndcg_values),
        "pool_recall_at_50": pool_recall,
        "latency_ms_p50": p50,
        "latency_ms_p95": p95,
        "n_com_pool": sum(1 for row in rows if row["pool"]),
        "gold_ausente_no_pool": missing,
        "nao_medido": nao_medido,
    }


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _mean_or_none(values: Sequence[float]) -> float | None:
    return _mean(values) if values else None


def _latency_percentiles(values: Sequence[float]) -> tuple[float | None, float | None]:
    """p50/p95 pelo mesmo nearest-rank do resto do projeto (achado A1 do avaliador).

    ``statistics.quantiles(n=100)`` e exclusive e extrapola: com n=3 o p95 sai
    acima do maximo observado (1810,87 ms > 1599,91 ms).  O harness usa
    ``src.eval.metrics.latency_percentiles`` (nearest-rank), e o runner tem de medir
    pelo mesmo protocolo para os numeros serem comparaveis.
    """

    if not values:
        return None, None
    percentis = latency_percentiles([float(value) for value in values])
    return percentis["p50"], percentis["p95"]


# --------------------------------------------------------------------------- full


def is_generation_failure(result: PipelineResult) -> bool:
    return result.answer.startswith(FALLBACK_PREFIX)


def guard_pipeline(
    pipeline: Callable[[Mapping[str, Any]], PipelineResult],
    max_failures: int,
) -> Callable[[Mapping[str, Any]], PipelineResult]:
    """Aborta com LLMUnavailable depois de N fallbacks consecutivos (0 desliga)."""

    consecutive = 0

    def guarded(question: Mapping[str, Any]) -> PipelineResult:
        nonlocal consecutive
        result = pipeline(question)
        if is_generation_failure(result):
            consecutive += 1
        else:
            consecutive = 0
        if max_failures > 0 and consecutive >= max_failures:
            qid = str(question.get("id") or "<sem-id>")
            raise RunAborted(consecutive, qid)
        return result

    return guarded


def install_mock_llm(pipeline: Any) -> Any:
    """Troca o cliente de chat por MockLLM antes de qualquer chamada (--dry-run)."""

    target = _llm_owner(pipeline)
    try:
        target._llm = MockLLM(context_ids=[])  # noqa: SLF001 - dry-run sem rede
    except (AttributeError, TypeError) as exc:
        raise SetupError(
            "--dry-run nao conseguiu substituir o LLM do pipeline por MockLLM"
        ) from exc
    return pipeline


def _llm_owner(pipeline: Any) -> Any:
    """O objeto que guarda _llm, atravessando ate dois embrulhos .pipeline/_pipeline."""

    current = pipeline
    seen: set[int] = set()
    for _ in range(3):
        if id(current) in seen:
            break
        seen.add(id(current))
        if "_llm" in getattr(current, "__dict__", {}):
            return current
        following = getattr(current, "pipeline", None) or getattr(current, "_pipeline", None)
        if following is None:
            break
        current = following
    return current


def run_full(
    pipeline: Any,
    cohort: Sequence[EvalQuestion],
    artifacts: Artifacts,
    *,
    max_failures: int,
) -> Any:
    adapter = make_eval_pipeline(pipeline)
    guarded = guard_pipeline(adapter, max_failures) if max_failures > 0 else adapter
    return run_eval(
        list(cohort),
        pipeline=guarded,
        out_path=artifacts.out,
        jsonl_path=artifacts.jsonl,
        run_id=artifacts.run_id,
    )


def report_summary(report: Any) -> dict[str, Any]:
    return {
        "passed": report.passed,
        "threshold_failures": list(report.threshold_failures),
        "n_questions": report.n_questions,
        "recall_at_10": report.recall_at_10,
        "article_recall_at_10": report.article_recall_at_10,
        "recall_per_question": report.recall_per_question,
        "mrr_at_10": report.mrr_at_10,
        "ndcg_at_10": report.ndcg_at_10,
        "gold_citation_share": report.gold_citation_share,
        "citation_groundedness": report.citation_groundedness,
        "citation_precision": report.citation_precision,
        "groundedness": report.groundedness,
        "abstention_accuracy": report.abstention_accuracy,
        "emergency_routing": report.emergency_routing,
        "latency_p50_ms": report.latency_p50_ms,
        "latency_p95_ms": report.latency_p95_ms,
        "failures": list(report.failures),
    }


# --------------------------------------------------------------------------- meta/IO


def build_meta(
    *,
    args: argparse.Namespace,
    artifacts: Artifacts,
    cohort: Cohort,
    settings: Settings,
    overrides: Mapping[str, Any],
    explicit: Sequence[str],
    duration_s: float,
    report: Any,
    extra_nao_medido: Sequence[str],
    argv: Sequence[str],
) -> dict[str, Any]:
    nao_medido = list(extra_nao_medido)
    artifacts_meta: dict[str, str] = {"meta": str(artifacts.meta)}
    if args.mode == "retrieval":
        artifacts_meta["agregados"] = str(artifacts.out)
        artifacts_meta["jsonl"] = str(artifacts.jsonl)
        nao_medido.append(
            "geracao/groundedness/citation_*: modo retrieval nao chama LLM; o schema "
            "live-retrieval/v1 nao carrega campo de geracao"
        )
        nao_medido.append("custos em USD: nenhuma chamada de LLM nesta rodada")
    else:
        artifacts_meta["relatorio"] = str(artifacts.out)
        artifacts_meta["sidecar"] = str(artifacts.jsonl)
        nao_medido.append(
            "custos em USD: openrouter/free nao devolve preco por token no caminho"
        )
        nao_medido.append(
            "efeito causal do prompt v3: a rodada nao tem braco alternativo"
        )
        nao_medido.append(
            "latencia por etapa: o harness agrega o total por pergunta; E4.3 mede por etapa"
        )
        categories = {question.categoria for question in cohort.questions}
        if "emergencia" not in categories:
            nao_medido.append(
                "emergency_routing: a coorte nao tem pergunta de emergencia; o harness "
                "grava 0.0 por convencao em EvalReport (src/eval/run.py), nao e medicao"
            )
        if all(question.categoria == "emergencia" for question in cohort.questions):
            nao_medido.append(
                "abstention_accuracy: a coorte so tem emergencia; o harness grava 0.0 por "
                "convencao, nao e medicao"
            )
        if args.dry_run:
            nao_medido.append(
                "qualidade de geracao: --dry-run usa MockLLM e mede o encanamento, nao o modelo"
            )

    if settings.dense_backend == "qdrant":
        nao_medido.append(
            "recuperacao densa: DENSE_BACKEND=qdrant; o runner repassa a escolha e nao "
            "valida nem mede o indice Qdrant (a aceitacao medida usa pgvector)"
        )

    return {
        "schema": META_SCHEMA,
        "run_id": artifacts.run_id,
        "modo": args.mode,
        "dry_run": bool(args.dry_run),
        "gerado_em": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": _git_commit(),
        "git_dirty": _git_dirty(),
        "comando": [RUNNER, *argv],
        "coorte": {
            "split": cohort.split,
            "limit": cohort.limit,
            "n": len(cohort.questions),
            "qids": [question.id for question in cohort.questions],
        },
        "settings_efetivos": settings_snapshot(settings),
        "overrides": dict(overrides),
        "overrides_explicitos": list(explicit),
        "ambiente": {
            "python": sys.version.split()[0],
            "env_overrides": {key: os.environ[key] for key in ENV_KEYS if key in os.environ},
        },
        "duracao_s": round(duration_s, 3),
        "artefatos": artifacts_meta,
        "relatorio": report_summary(report) if report is not None else None,
        "nao_medido": nao_medido,
    }


@lru_cache(maxsize=1)
def _git_commit() -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() or None


@lru_cache(maxsize=1)
def _git_dirty() -> bool | None:
    """Se a arvore tinha mudancas nao commitadas quando a rodada comecou.

    ``None`` quando o git nao respondeu: "nao medido" nao pode virar ``False``
    (achado A9: o meta precisa dizer que uma evidencia foi gerada sobre codigo
    nao commitado).
    """

    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(completed.stdout.strip())


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False))
            handle.write("\n")


def _default_pipeline(settings: Settings) -> Any:
    from src.api.main import build_default_pipeline

    return build_default_pipeline(settings, None)


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--mode",
        choices=("full", "retrieval"),
        default="full",
        help="full: harness + geracao; retrieval: so recuperacao, sem LLM (default: full)",
    )
    parser.add_argument(
        "--questions",
        type=Path,
        default=DEFAULT_QUESTIONS,
        help=f"JSONL de perguntas (default: {DEFAULT_QUESTIONS})",
    )
    parser.add_argument(
        "--split",
        default="test",
        help="dev, test ou all (default: test)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"tamanho da coorte; 0 = todas (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--qids",
        default=None,
        help="lista de ids separada por virgula, aplicada depois do split",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="relatorio (full) ou agregados (retrieval)",
    )
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=None,
        help="sidecar v1 (full) ou linhas live-retrieval/v1",
    )
    parser.add_argument("--meta", type=Path, default=None, help="meta de procedencia")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="full: troca o LLM por MockLLM, sem chamada de chat; retrieval: so marca o meta",
    )
    parser.add_argument(
        "--max-falhas",
        type=int,
        default=DEFAULT_MAX_FALHAS,
        help=(
            "full: fallbacks consecutivos antes de abortar; 0 desliga "
            f"(default: {DEFAULT_MAX_FALHAS})"
        ),
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=None,
        help="segundos entre chamadas de chat",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"modelo OpenRouter (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--provider-only",
        default=None,
        help="pin de provedor do OpenRouter; vazio limpa o pin (default: vazio)",
    )
    zdr = parser.add_mutually_exclusive_group()
    zdr.add_argument(
        "--zdr",
        dest="zdr",
        action="store_const",
        const=True,
        default=None,
        help="exige zero-retencao",
    )
    zdr.add_argument(
        "--no-zdr",
        dest="zdr",
        action="store_const",
        const=False,
        help="desliga zdr (openrouter/free)",
    )
    parser.add_argument(
        "--dense-backend",
        choices=("pgvector", "qdrant"),
        default=None,
        help="backend denso (default: pgvector; qdrant so repassa a escolha)",
    )
    parser.add_argument(
        "--embedding-dimensions",
        type=int,
        default=None,
        help="dimensoes do embedding (default: 1024, as do indice pgvector)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    pipeline_factory: Callable[[Settings], Any] | None = None,
    base_settings: Settings | None = None,
) -> int:
    raw = list(argv) if argv is not None else sys.argv[1:]
    args = build_parser().parse_args(raw)

    try:
        if args.limit < 0:
            raise SetupError("--limit nao pode ser negativo (0 = todas)")
        if args.max_falhas < 0:
            raise SetupError("--max-falhas nao pode ser negativo (0 desliga)")
        artifacts = resolve_artifacts(args)
        refuse_protected_artifacts(artifacts)
        base = base_settings if base_settings is not None else Settings()
        settings, overrides, explicit = resolve_settings(base, args)

        try:
            questions = load_questions(args.questions)
        except (OSError, ValueError) as exc:
            raise SetupError(f"nao foi possivel ler {args.questions}: {exc}") from exc
        qids = [item.strip() for item in args.qids.split(",")] if args.qids else None
        selected = select_cohort(questions, split=args.split, limit=args.limit, qids=qids)
        if not selected:
            raise SetupError(
                f"coorte vazia (split={args.split}, limit={args.limit}, qids={qids})"
            )
        cohort = Cohort(split=args.split, limit=args.limit, questions=tuple(selected))

        factory = pipeline_factory or _default_pipeline
        try:
            pipeline = factory(settings)
        except Exception as exc:
            raise SetupError(
                f"nao foi possivel montar o pipeline: {type(exc).__name__}: {exc}"
            ) from exc

        print(
            f"modo={args.mode} coorte={len(cohort.questions)} split={args.split} "
            f"dense={settings.dense_backend} dims={settings.openrouter_embedding_dimensions} "
            f"model={settings.openrouter_model} zdr={settings.openrouter_zdr} "
            f"pin={settings.openrouter_provider_only or '-'} dry_run={args.dry_run}",
            flush=True,
        )

        started = time.perf_counter()
        if args.mode == "retrieval":
            rows, aggregates = run_retrieval(
                pipeline, cohort.questions, run_id=artifacts.run_id
            )
            duration_s = time.perf_counter() - started
            _write_jsonl(artifacts.jsonl, rows)
            _write_json(artifacts.out, aggregates)
            meta = build_meta(
                args=args,
                artifacts=artifacts,
                cohort=cohort,
                settings=settings,
                overrides=overrides,
                explicit=explicit,
                duration_s=duration_s,
                report=None,
                extra_nao_medido=list(aggregates["nao_medido"]),
                argv=raw,
            )
            _write_json(artifacts.meta, meta)
            print(json.dumps(aggregates, ensure_ascii=False, indent=1), flush=True)
            print(f"artefatos: {artifacts.out} | {artifacts.jsonl} | {artifacts.meta}", flush=True)
            return 0

        if args.dry_run:
            pipeline = install_mock_llm(pipeline)
        try:
            report = run_full(
                pipeline,
                cohort.questions,
                artifacts,
                max_failures=args.max_falhas,
            )
        except RunAborted as exc:
            print(f"abortado: {exc}", file=sys.stderr, flush=True)
            return 1
        duration_s = time.perf_counter() - started
        meta = build_meta(
            args=args,
            artifacts=artifacts,
            cohort=cohort,
            settings=settings,
            overrides=overrides,
            explicit=explicit,
            duration_s=duration_s,
            report=report,
            extra_nao_medido=[],
            argv=raw,
        )
        _write_json(artifacts.meta, meta)
        print(json.dumps(report_summary(report), ensure_ascii=False, indent=1), flush=True)
        print(f"artefatos: {artifacts.out} | {artifacts.jsonl} | {artifacts.meta}", flush=True)
        return 0
    except SetupError as exc:
        print(f"erro: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
