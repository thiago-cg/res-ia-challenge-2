"""Profundidade de busca no caminho de produção (E5.1b, Etapa 5).

Mede o efeito de `Settings.search_depth` no pipeline real — `build_default_pipeline`
com o índice pgvector — sobre as 150 perguntas do conjunto de avaliação, um braço por
profundidade.  Cada braço grava as linhas por pergunta (ids recuperados, pool denso e
fundido, latência) e o agregado; ao final, compara o primeiro e o último braço por
pergunta (bootstrap da diferença de recall@10 e McNemar exato).

O default de produção (200) foi escolhido no sweep da Etapa 4 (`.diag/etapa4/sweep_live.py`,
local/gitignored) sobre 55 respondíveis do split `test`, com `max_candidates=depth` em cada
braço.  Este script é a versão versionada e roda o pipeline de PRODUÇÃO: `max_candidates=150` e
`Settings.search_depth` — por isso ele não reproduz a tabela da decisão, ele mede a combinação
que roda de fato.

Coorte: `--split all` (default) lê as 150 perguntas (110 respondíveis); `--split test` lê 75
linhas e 55 respondíveis, as mesmas do sweep da Etapa 4.  Não mede geração: só recuperação, logo
não depende de cota de chat.

Uso:
    python scripts/sweep_depth.py --depths 50,200
    python scripts/sweep_depth.py --depths 50,200 --split test --limit 75
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.api.main import build_default_pipeline  # noqa: E402
from src.config import Settings  # noqa: E402
from src.eval.metrics import (  # noqa: E402
    article_recall_at_k,
    latency_percentiles,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.eval.pipeline import facts_from_question  # noqa: E402

QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
K = 10
SEED = 20261201
BOOTSTRAP = 10000
NAO_RESPONDE = {"emergencia", "fora_do_corpus"}


def media(valores: list[float]) -> float | None:
    return sum(valores) / len(valores) if valores else None


def ic_bootstrap(diffs: list[float], rng: random.Random) -> tuple[float, float]:
    """Intervalo de 95% da média das diferenças, por reamostragem com reposição."""

    n = len(diffs)
    medias = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAP))
    return medias[int(0.025 * BOOTSTRAP)], medias[int(0.975 * BOOTSTRAP) - 1]


def mcnemar(b: int, c: int) -> float:
    """Exato bilateral de McNemar para os pares discordantes (b, c)."""

    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / (2**n))


def run_arm(depth: int, base: Settings, questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Roda um braço no pipeline de produção e devolve uma linha por pergunta."""

    settings = base.model_copy(update={"search_depth": depth})
    pipeline = build_default_pipeline(settings, None)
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
            print(f"  depth={depth} {index}/{len(questions)}", flush=True)
    return rows


def agregado(depth: int, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Métricas do braço sobre as perguntas respondíveis, com recorte por categoria."""

    respondiveis = [row for row in rows if row["gold"] and row["categoria"] not in NAO_RESPONDE]
    resultado: dict[str, Any] = {
        "depth": depth,
        "respondiveis": len(respondiveis),
        "recall_at_10": media([recall_at_k(r["retrieved"], r["gold"], K) for r in respondiveis]),
        "article_recall_at_10": media(
            [article_recall_at_k(r["retrieved"], r["gold"], K) for r in respondiveis]
        ),
        "recall_per_question": media(
            [recall_per_question(r["retrieved"], r["gold"], K) for r in respondiveis]
        ),
        "mrr_at_10": media([mrr_at_k(r["retrieved"], r["gold"], K) for r in respondiveis]),
        "ndcg_at_10": media([ndcg_at_k(r["retrieved"], r["gold"], K) for r in respondiveis]),
        "latency_ms": latency_percentiles([row["latency_ms"] for row in rows]),
        "pool_dense_recall_at_50": media(
            [recall_at_k(r["pool_dense"], r["gold"], 50) for r in respondiveis]
        ),
        "pool_fused_recall_at_50": media(
            [recall_at_k(r["pool_fused"], r["gold"], 50) for r in respondiveis]
        ),
    }
    por_categoria: dict[str, Any] = {}
    for categoria in sorted({row["categoria"] for row in respondiveis}):
        grupo = [row for row in respondiveis if row["categoria"] == categoria]
        por_categoria[categoria] = {
            "n": len(grupo),
            "recall_at_10": media([recall_at_k(r["retrieved"], r["gold"], K) for r in grupo]),
            "recall_per_question": media(
                [recall_per_question(r["retrieved"], r["gold"], K) for r in grupo]
            ),
        }
    resultado["por_categoria"] = por_categoria
    return resultado


def comparar(base_rows: list[dict[str, Any]], novo_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Comparação pareada por pergunta entre o braço base e o novo."""

    base = {row["qid"]: row for row in base_rows}
    pares: list[tuple[float, float]] = []
    for row in novo_rows:
        velho = base.get(row["qid"])
        if velho is None or not row["gold"] or row["categoria"] in NAO_RESPONDE:
            continue
        pares.append(
            (
                recall_at_k(row["retrieved"], row["gold"], K),
                recall_at_k(velho["retrieved"], velho["gold"], K),
            )
        )
    if not pares:
        return {"n": 0, "motivo": "sem_pergunta_respondivel_em_comum"}
    diffs = [novo - velho for novo, velho in pares]
    lo, hi = ic_bootstrap(diffs, random.Random(SEED))
    ganhou = sum(1 for novo, velho in pares if novo > velho + 1e-12)
    perdeu = sum(1 for novo, velho in pares if novo < velho - 1e-12)
    return {
        "n": len(pares),
        "novo_media": sum(novo for novo, _ in pares) / len(pares),
        "base_media": sum(velho for _, velho in pares) / len(pares),
        "delta": sum(diffs) / len(diffs),
        "ic95": [lo, hi],
        "ganhou": ganhou,
        "perdeu": perdeu,
        "p_mcnemar": mcnemar(perdeu, ganhou),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--depths",
        default="50,200",
        help="profundidades a comparar, separadas por virgula (default: 50,200); "
        "o primeiro braco e a base da comparacao pareada",
    )
    parser.add_argument(
        "--split",
        default="all",
        help="dev, test ou all (default: all); test reproduz a coorte do sweep da Etapa 4",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=150,
        help="numero de perguntas do split, no inicio do arquivo (default: 150)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "data" / "eval" / "runs" / "depth-live.json",
        help="artefato JSON com rows dos bracos e a comparacao",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    carregadas = [
        json.loads(line)
        for line in QUESTIONS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.split != "all":
        carregadas = [q for q in carregadas if q.get("split") == args.split]
    questions = carregadas[: args.limit]
    if not questions:
        print(f"nenhuma pergunta em {QUESTIONS}", file=sys.stderr)
        return 2

    depths = [int(value) for value in args.depths.split(",") if value.strip()]
    if not depths:
        print("--depths vazio", file=sys.stderr)
        return 2

    base = Settings().model_copy(
        update={
            "retrieval_path": "fallback",
            "dense_backend": "pgvector",
            "openrouter_embedding_dimensions": 1024,
            "openrouter_provider_only": "",
            "max_devices_per_article": 3,
        }
    )

    resultados: dict[str, Any] = {"n_perguntas": len(questions), "bracos": {}}
    for depth in depths:
        print(f"arm depth={depth} n={len(questions)}", flush=True)
        rows = run_arm(depth, base, questions)
        resumo = agregado(depth, rows)
        resultados["bracos"][f"d{depth}"] = {"agregado": resumo, "rows": rows}
        print(json.dumps(resumo, ensure_ascii=False), flush=True)

    if len(depths) >= 2:
        chave_base, chave_nova = f"d{depths[0]}", f"d{depths[-1]}"
        resultados["comparacao"] = comparar(
            resultados["bracos"][chave_base]["rows"],
            resultados["bracos"][chave_nova]["rows"],
        )
        print("comparacao " + json.dumps(resultados["comparacao"], ensure_ascii=False), flush=True)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(resultados, ensure_ascii=False, indent=1) + "\n"
    args.out.write_text(payload, encoding="utf-8")
    print(f"artefato: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
