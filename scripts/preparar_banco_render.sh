#!/usr/bin/env bash
# Prepara o banco do Render (ou qualquer Postgres remoto) para o deploy com OpenRouter:
# migrações -> ingestão das leis -> índice de embeddings -> delegacias.
#
# Rode do seu computador, na raiz do repositório:
#
#   export DATABASE_URL='postgresql://...'      # "External Database URL" do Render
#   export OPENROUTER_API_KEY='sk-or-...'
#   bash scripts/preparar_banco_render.sh
#
# Pode rodar de novo: cada etapa é idempotente (pula o que já foi carregado/indexado).
#
# Se a sua rede bloquear a porta 5432 (comum em redes de universidade), deixe o próprio Render
# rodar este script: variável CARREGAR_BANCO=1 no serviço (ver scripts/iniciar_render.sh).
set -uo pipefail

# No seu computador: "uv run python". No Render: o Python do .venv (PY=.venv/bin/python).
PY="${PY:-uv run python}"

: "${DATABASE_URL:?defina DATABASE_URL com a External Database URL do Render}"
: "${OPENROUTER_API_KEY:?defina OPENROUTER_API_KEY}"

# Mesma configuração do render.yaml: o índice tem de usar o mesmo modelo que a API vai consultar.
export RETRIEVAL_PATH=fallback
export DENSE_BACKEND=pgvector
export EMBEDDING_PROVIDER=openrouter
# Sobrepõe o .env local (que pode apontar para outro modelo/dimensão, ex.: Qdrant 4096d).
export OPENROUTER_EMBEDDING_MODEL="${OPENROUTER_EMBEDDING_MODEL_RENDER:-openai/text-embedding-3-small}"
export OPENROUTER_EMBEDDING_DIMENSIONS=1024

# O Postgres do Render exige SSL em conexões de fora (endereço externo *.render.com).
# A URL interna (dentro do Render) não passa por aqui.
case "$DATABASE_URL" in
  *sslmode=*) ;;
  *.render.com*\?*) export DATABASE_URL="${DATABASE_URL}&sslmode=require" ;;
  *.render.com*) export DATABASE_URL="${DATABASE_URL}?sslmode=require" ;;
esac

falhas=0
etapa() {
  echo
  echo "==> $1"
  shift
  if ! "$@"; then
    echo "!!  falhou: $*"
    falhas=$((falhas + 1))
  fi
}

etapa "1/4 migrações" $PY scripts/apply_migrations.py
etapa "2/4 ingestão (baixa e carrega as leis)" $PY -m src.ingest.run --all
etapa "3/4 índice de embeddings (OpenRouter)" $PY -m src.index.run --path fallback
for csv in services_df.csv services_df_pcdf.geocodificado.csv services_deam_cnj.csv; do
  etapa "4/4 delegacias: $csv" $PY scripts/load_services.py --csv "data/seed/$csv"
done

echo
if [ "$falhas" -eq 0 ]; then
  echo "Banco pronto."
else
  echo "Terminou com $falhas etapa(s) com erro. Leia as mensagens acima e rode de novo."
  exit 1
fi
