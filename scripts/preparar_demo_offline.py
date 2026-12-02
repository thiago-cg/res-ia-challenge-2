"""Prepara o banco para a aplicação em modo offline (``src.api.offline:app``).

1. aplica as migrações pendentes;
2. carrega a semente curada de súmulas do STJ e, se existirem, os JSONL de
   ``data/processed/`` (gerados por ``src.ingest.run --stage parse --out-jsonl``).

O modo offline usa só a busca lexical (FTS), então não há embeddings a indexar.

    uv run python scripts/preparar_demo_offline.py --database-url postgresql://app:app@localhost:5432/violencia

Reexecutar é seguro: migrações e carga são idempotentes. Para o modo real, indexe com
``src.index.run`` (pgvector) ou ``src.index.run --path qdrant-dense``.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SEMENTE = ROOT / "data" / "seed" / "stj-sumulas.jsonl"
PROCESSADOS = ROOT / "data" / "processed"
PADRAO_DB = "postgresql://app:app@localhost:5432/violencia"


def arquivos_da_base(processados: Path = PROCESSADOS, semente: Path = SEMENTE) -> list[Path]:
    arquivos = sorted(processados.glob("*.jsonl")) if processados.is_dir() else []
    if semente.is_file():
        arquivos.append(semente)
    return arquivos


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", PADRAO_DB))
    args = parser.parse_args(argv)

    import psycopg

    from scripts.apply_migrations import main as aplicar_migracoes
    from src.ingest.replay import load_jsonl_corpus

    if aplicar_migracoes(["--database-url", args.database_url]) != 0:
        print("falha ao aplicar as migrações", file=sys.stderr)
        return 1

    arquivos = arquivos_da_base()
    if not arquivos:
        print("nenhum arquivo de base encontrado", file=sys.stderr)
        return 1

    with psycopg.connect(args.database_url) as conn:
        for relatorio in load_jsonl_corpus(conn, arquivos):
            print(
                f"carga {relatorio.norm_id}: dispositivos={relatorio.devices_loaded} "
                f"versoes={relatorio.versions_loaded}"
            )
        conn.commit()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
