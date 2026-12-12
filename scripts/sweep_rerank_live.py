"""Rerank por LLM no caminho de produção (E5.3, Etapa 5).

Compara, nas mesmas perguntas e com a profundidade de produção, o caminho sem rerank e o
caminho com `rerank_provider="llm"` (o reordenador que já existe, sem regra de vocabulário).
A pergunta que este instrumento responde: o buraco da categoria `servicos` é de ordenação
ou de recuperação?  Se o artigo certo está no pool e o LLM o sobe, é ordenação; se não está,
nenhum reranker resolve.

O braço com rerank instrumenta o cliente do reordenador (chamadas, erros, respostas sem id) e
usa `Recuperacao.timings["rerank"]` para o custo por pergunta.  Nada é silencioso: falha do
reranker mantém a ordem original, e é contada.

Uso:
    python scripts/sweep_rerank.py --limit 55 --model baidu/ernie-5.5-flash-preview:free
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sweep_depth import (  # noqa: E402
    NAO_RESPONDE,
    agregado,
    comparar,
)
from src.api.main import build_default_pipeline  # noqa: E402
from src.config import Settings  # noqa: E402
from src.eval.pipeline import facts_from_question  # noqa: E402
from src.retrieve.llm_rerank import _extract_ids  # noqa: E402

QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"


class RecordingLLM:
    """Envolve o cliente do reranker e conta chamadas, erros e respostas sem id."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = 0
        self.errors = 0
        self.sem_id = 0

    def set_max_tokens(self, value: int) -> None:
        setter = getattr(self.inner, "set_max_tokens", None)
        if callable(setter):
            setter(value)

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        self.calls += 1
        try:
            raw = self.inner.complete(system, user, timeout=timeout)
        except Exception:
            self.errors += 1
            raise
        if not _extract_ids(str(raw)):
            self.sem_id += 1
        return str(raw)


def run_arm(
    provider: str, base: Settings, questions: list[dict[str, Any]], model: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    settings = base.model_copy(
        update={
            "rerank_provider": provider,
            "rerank_model": model if provider == "llm" else "",
            "search_depth": 200,
        }
    )
    pipeline = build_default_pipeline(settings, None)
    recorder: RecordingLLM | None = None
    if provider == "llm":
        recorder = RecordingLLM(pipeline.rescore._llm)  # type: ignore[union-attr]
        pipeline.rescore._llm = recorder  # type: ignore[union-attr]

    rows: list[dict[str, Any]] = []
    for index, question in enumerate(questions, start=1):
        started = time.perf_counter()
        evidence = pipeline.retrieve(
            question["pergunta"], facts_from_question(question), coletar_pools=True
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        pools = dict(evidence.pools or {})
        timings = dict(evidence.timings or {})
        rows.append(
            {
                "qid": question["id"],
                "categoria": question["categoria"],
                "gold": list(question.get("device_ids") or []),
                "retrieved": list(evidence.retrieved_ids),
                "pool_dense": list(pools.get("dense", ())),
                "pool_fused": list(pools.get("fused", ())),
                "latency_ms": elapsed,
                "rerank_ms": timings.get("rerank"),
            }
        )
        if index % 10 == 0:
            print(f"  rerank={provider} {index}/{len(questions)}", flush=True)

    stats = {
        "chamadas": recorder.calls if recorder else 0,
        "erros": recorder.errors if recorder else 0,
        "respostas_sem_id": recorder.sem_id if recorder else 0,
        "rerank_ms_p50": _percentil([r["rerank_ms"] for r in rows if r["rerank_ms"]], 50),
    }
    return rows, stats


def _percentil(valores: list[float], p: int) -> float | None:
    if not valores:
        return None
    ordered = sorted(valores)
    index = max(0, min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1)))))
    return ordered[index]


def top10_mudou(base_rows: list[dict[str, Any]], novo_rows: list[dict[str, Any]]) -> dict[str, Any]:
    base = {row["qid"]: row for row in base_rows}
    mudou = same = sem_par = 0
    for row in novo_rows:
        velho = base.get(row["qid"])
        if velho is None:
            sem_par += 1
            continue
        if list(row["retrieved"])[:10] == list(velho["retrieved"])[:10]:
            same += 1
        else:
            mudou += 1
    return {"mudou": mudou, "igual": same, "sem_par": sem_par}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--split", default="test", help="dev, test ou all (default: test)")
    parser.add_argument(
        "--limit", type=int, default=55, help="perguntas do split, no início do arquivo"
    )
    parser.add_argument(
        "--model",
        default="baidu/ernie-5.5-flash-preview:free",
        help="modelo do reordenador (OpenRouter)",
    )
    parser.add_argument("--pool", type=int, default=30, help="candidatos vistos pelo reranker")
    parser.add_argument("--min-interval", type=float, default=10.0, help="segundos entre chamadas")
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "data" / "eval" / "runs" / "rerank-live.json",
        help="artefato JSON",
    )
    args = parser.parse_args(argv)

    carregadas = [
        json.loads(line)
        for line in QUESTIONS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.split != "all":
        carregadas = [q for q in carregadas if q.get("split") == args.split]
    questions = carregadas[: args.limit]
    respondiveis = [
        q for q in questions if q.get("device_ids") and q["categoria"] not in NAO_RESPONDE
    ]

    base = Settings().model_copy(
        update={
            "retrieval_path": "fallback",
            "dense_backend": "pgvector",
            "openrouter_embedding_dimensions": 1024,
            "openrouter_provider_only": "",
            "openrouter_zdr": False,
            "openrouter_data_collection": "deny",
            "max_devices_per_article": 3,
            "rerank_pool": args.pool,
            "llm_min_interval_seconds": args.min_interval,
        }
    )

    resultados: dict[str, Any] = {"n_perguntas": len(questions), "respondiveis": len(respondiveis)}
    for provider in ("none", "llm"):
        print(f"arm rerank={provider}", flush=True)
        rows, stats = run_arm(provider, base, questions, args.model)
        resultados[provider] = {"stats": stats, "agregado": agregado(200, rows), "rows": rows}
        print(json.dumps(resultados[provider]["agregado"], ensure_ascii=False), flush=True)
        print(json.dumps(stats, ensure_ascii=False), flush=True)

    resultados["comparacao"] = comparar(resultados["none"]["rows"], resultados["llm"]["rows"])
    resultados["top10"] = top10_mudou(resultados["none"]["rows"], resultados["llm"]["rows"])
    print("comparacao " + json.dumps(resultados["comparacao"], ensure_ascii=False), flush=True)
    print("top10 " + json.dumps(resultados["top10"], ensure_ascii=False), flush=True)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(resultados, ensure_ascii=False, indent=1) + "\n"
    args.out.write_text(payload, encoding="utf-8")
    print(f"artefato: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
