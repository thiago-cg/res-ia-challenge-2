#!/usr/bin/env bash
# Início do serviço no Render (startCommand do render.yaml).
#
# 1. Aplica as migrações (idempotente).
# 2. Se CARREGAR_BANCO=1, carrega o banco EM SEGUNDO PLANO, de dentro do Render
#    (scripts/preparar_banco_render.sh). Serve para quando a rede de quem faz o deploy
#    bloqueia a porta 5432. O progresso aparece em Logs com o prefixo [carga].
#    Enquanto carrega, o serviço acessa o próprio /health a cada 4 min para não dormir
#    (o plano gratuito desliga após ~15 min sem acesso e mataria a carga no meio).
#    Ao ver "[carga] Banco pronto." nos Logs, remova a variável CARREGAR_BANCO.
# 3. Sobe a API + interface.
set -euo pipefail

PY=.venv/bin/python

"$PY" scripts/apply_migrations.py

if [ "${CARREGAR_BANCO:-}" = "1" ]; then
  echo "[carga] CARREGAR_BANCO=1: carregando o banco em segundo plano"
  (
    vigia=""
    if [ -n "${RENDER_EXTERNAL_URL:-}" ]; then
      (
        while sleep 240; do
          "$PY" -c "import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=30)" \
            "$RENDER_EXTERNAL_URL/health" >/dev/null 2>&1 || true
        done
      ) &
      vigia=$!
    fi
    PY="$PY" bash scripts/preparar_banco_render.sh 2>&1 | sed -u 's/^/[carga] /' || true
    if [ -n "$vigia" ]; then kill "$vigia" 2>/dev/null || true; fi
    echo "[carga] fim. Se apareceu 'Banco pronto.', remova CARREGAR_BANCO do Environment."
  ) &
fi

exec .venv/bin/uvicorn src.api.main:app --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log
