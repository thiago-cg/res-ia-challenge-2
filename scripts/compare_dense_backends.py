"""pgvector × Qdrant na mesma pergunta (E5.2b, Etapa 5).

Roda a recuperação de produção duas vezes — a perna densa em pgvector e no Qdrant — com os
MESMOS vetores de consulta (cache em processo) e a mesma perna lexical.  Assim a diferença
medida é do índice, não do encoder.

Mede, nas 150 perguntas: recall@10 e por categoria (com o gold do gabarito), quantas top-10 e
quantos pools densos de 50 são idênticos, e a Jaccard média do pool denso.  A latência de busca
é medida à parte, com os vetores já em cache (50 consultas), para comparar o custo de cada
índice sem a chamada de embedding no meio.

Pré-requisito: `python -m src.index.run --path qdrant-copy` já populou a coleção.

Uso:
    python scripts/compare_dense_backends.py --limit 150
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sweep_depth import agregado, comparar  # noqa: E402
from src.api.main import LegalRAGPipeline, PgDenseSearcher, PgFtsSearcher, PostgresRepo  # noqa: E402
from src.config import Settings  # noqa: E402
from src.eval.pipeline import facts_from_question  # noqa: E402
from src.index.embed import get_encoder  # noqa: E402
from src.index.qdrant import QdrantDenseSearcher  # noqa: E402

QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"


class CachedEncoder:
    """Reaproveita o vetor de consulta entre braços (e entre as repetições do microbench)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self._cache: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def encode_query(self, text: str) -> Any:
        if text not in self._cache:
            self._cache[text] = self.inner.encode_query(text)
        return self._cache[text]

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        return self.inner.encode_documents(texts)


def run_arm(
    pipeline: LegalRAGPipeline, questions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, question in enumerate(questions, start=1):
        started = time.perf_counter()
        evidence = pipeline.retrieve(
            question["pergunta"], facts_from_question(question), coletar_pools=True
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        pools = dict(evidence.pools or {})
        rows.append(
            {
                "qid": question["id"],
                "categoria": question["categoria"],
                "gold": list(question.get("device_ids") or []),
                "retrieved": list(evidence.retrieved_ids),
                "pool_dense": list(pools.get("dense", ())),
                "pool_fused": list(pools.get("fused", ())),
                "latency_ms": elapsed,
            }
        )
        if index % 25 == 0:
            print(f"  {index}/{len(questions)}", flush=True)
    return rows


def jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a[:50]), set(b[:50])
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / len(sa | sb)


def sobreposicao(base_rows: list[dict], novo_rows: list[dict]) -> dict[str, Any]:
    base = {row["qid"]: row for row in base_rows}
    iguais_10 = iguais_50 = pares = 0
    jaccards: list[float] = []
    for row in novo_rows:
        velho = base.get(row["qid"])
        if velho is None:
            continue
        pares += 1
        if list(row["retrieved"])[:10] == list(velho["retrieved"])[:10]:
            iguais_10 += 1
        if list(row["pool_dense"])[:50] == list(velho["pool_dense"])[:50]:
            iguais_50 += 1
        jaccards.append(jaccard(row["pool_dense"], velho["pool_dense"]))
    return {
        "pares": pares,
        "top10_identicos": iguais_10,
        "pool50_identicos": iguais_50,
        "jaccard_pool50_media": sum(jaccards) / len(jaccards) if jaccards else None,
    }


def microbench(
    queries: list[str], pg: Any, qdrant: Any, *, limit: int = 200, repeats: int = 2
) -> dict[str, Any]:
    def medir(searcher: Any) -> list[float]:
        amostras: list[float] = []
        for _ in range(repeats):
            for query in queries:
                started = time.perf_counter()
                searcher.search(query, limit)
                amostras.append((time.perf_counter() - started) * 1000.0)
        return amostras

    pg_amostras = medir(pg)
    qdrant_amostras = medir(qdrant)
    return {
        "n": len(pg_amostras),
        "pgvector_p50_ms": statistics.median(pg_amostras),
        "qdrant_p50_ms": statistics.median(qdrant_amostras),
        "pgvector_p95_ms": sorted(pg_amostras)[int(0.95 * len(pg_amostras)) - 1],
        "qdrant_p95_ms": sorted(qdrant_amostras)[int(0.95 * len(qdrant_amostras)) - 1],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--limit", type=int, default=150)
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "data" / "eval" / "runs" / "backends-live.json",
        help="artefato JSON",
    )
    args = parser.parse_args(argv)

    questions = [
        json.loads(line)
        for line in QUESTIONS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][: args.limit]

    settings = Settings().model_copy(
        update={
            "retrieval_path": "fallback",
            "dense_backend": "pgvector",
            "openrouter_embedding_dimensions": 1024,
            "openrouter_provider_only": "",
            "openrouter_zdr": False,
            "max_devices_per_article": 3,
            "search_depth": 200,
        }
    )
    encoder = CachedEncoder(get_encoder(settings))
    repo = PostgresRepo(settings.database_url)
    pipeline = LegalRAGPipeline(
        repo=repo,
        settings=settings,
        dense=PgDenseSearcher(settings.database_url, encoder),
        fts=PgFtsSearcher(settings.database_url),
        encoder=encoder,  # type: ignore[arg-type]
    )

    print("arm pgvector", flush=True)
    pg_searcher = pipeline.dense
    rows_pg = run_arm(pipeline, questions)
    print("arm qdrant", flush=True)
    qdrant_searcher = QdrantDenseSearcher(settings.qdrant_url, encoder)
    pipeline.dense = qdrant_searcher
    rows_qd = run_arm(pipeline, questions)

    queries = [question["pergunta"] for question in questions[:50]]
    resultado: dict[str, Any] = {
        "n_perguntas": len(questions),
        "pgvector": {"agregado": agregado(200, rows_pg), "rows": rows_pg},
        "qdrant": {"agregado": agregado(200, rows_qd), "rows": rows_qd},
        "comparacao": comparar(rows_pg, rows_qd),
        "sobreposicao": sobreposicao(rows_pg, rows_qd),
        "microbench": microbench(queries, pg_searcher, qdrant_searcher),
    }
    print(json.dumps(resultado["sobreposicao"], ensure_ascii=False), flush=True)
    print(json.dumps(resultado["microbench"], ensure_ascii=False), flush=True)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(resultado, ensure_ascii=False, indent=1) + "\n"
    args.out.write_text(payload, encoding="utf-8")
    print(f"artefato: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
