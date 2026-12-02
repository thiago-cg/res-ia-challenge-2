#!/bin/sh
# Entrada da imagem: espera o banco, aplica as migrações pendentes e sobe o comando pedido.
# Reexecutar é seguro: apply_migrations.py pula o que já foi aplicado (schema_migrations).
set -eu

if [ "${SKIP_MIGRATIONS:-0}" != "1" ]; then
    python scripts/wait_for_db.py
    python scripts/apply_migrations.py
fi

exec "$@"
