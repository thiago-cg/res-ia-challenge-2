"""Onde o ouro esta: top-10, pool ou lugar nenhum (diagnostico de categoria, E5.3).

Le um artefato de `sweep_depth.py` e classifica cada pergunta respondivel pelo destino do ouro:

- `tudo_no_top10`: todos os ids-ouro ja estao no top-10 entregue;
- `no_pool_fora_do_top10`: estao no pool coletado (fundido ou denso), mas fora do top-10 — e o
  sinal de que o gargalo e **ordenacao**, nao recuperacao;
- `ausente`: falta ao menos um id-ouro em todos os pools amostrados.

Serve para decidir se um reranker tem o que reordenar antes de gastar cota com ele.

Uso:
    python scripts/diagnose_pool.py --artefato data/eval/runs/e50-depth200-efsearch.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

NAO_RESPONDE = {"emergencia", "fora_do_corpus"}


def classificar(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    por_categoria: dict[str, dict[str, int]] = {}
    for row in rows:
        if not row["gold"] or row["categoria"] in NAO_RESPONDE:
            continue
        gold = row["gold"]
        top10 = set(list(dict.fromkeys(row["retrieved"]))[:10])
        pool = set(row["pool_fused"]) | set(row["pool_dense"])
        grupo = por_categoria.setdefault(
            row["categoria"],
            {"n": 0, "tudo_no_top10": 0, "no_pool_fora_do_top10": 0, "ausente": 0},
        )
        grupo["n"] += 1
        if set(gold) <= top10:
            grupo["tudo_no_top10"] += 1
        elif set(gold) <= pool:
            grupo["no_pool_fora_do_top10"] += 1
        else:
            grupo["ausente"] += 1
    return por_categoria


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--artefato",
        type=Path,
        default=Path("data/eval/runs/e50-depth200-efsearch.json"),
        help="JSON de sweep_depth.py com bracos/<nome>/rows",
    )
    parser.add_argument("--braco", default=None, help="nome do braco (default: o primeiro)")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    dados = json.loads(args.artefato.read_text(encoding="utf-8"))
    bracos = dados["bracos"]
    braco = args.braco or next(iter(bracos))
    por_categoria = classificar(bracos[braco]["rows"])

    for categoria, grupo in sorted(por_categoria.items()):
        print(
            f"{categoria:<18} n={grupo['n']:<3} top10={grupo['tudo_no_top10']:<3} "
            f"pool={grupo['no_pool_fora_do_top10']:<3} ausente={grupo['ausente']}"
        )
    if args.out:
        payload = json.dumps(por_categoria, ensure_ascii=False, indent=1) + "\n"
        args.out.write_text(payload, encoding="utf-8")
        print(f"artefato: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
