# ZELIA · imagem da aplicação (API FastAPI + interface web + agentes).
# Banco e Qdrant ficam em serviços próprios do docker-compose.yml.
#
#   docker compose up -d --build            # banco + aplicação em http://localhost:8000/app/
#   docker compose --profile target up -d   # + Qdrant
#
# Sem modelos locais (GPU/safetensors): a imagem usa os provedores configurados no .env
# (OpenRouter para LLM, embeddings e visão, ou "mock" para demonstração offline).

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /uvx /bin/

WORKDIR /app

# Dependências primeiro: a camada só muda quando o uv.lock muda.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY web ./web
COPY migrations ./migrations
COPY scripts ./scripts
COPY data/sources.yaml ./data/sources.yaml
COPY data/seed ./data/seed
RUN uv sync --frozen --no-dev

# A ingestão (docker compose exec api python -m src.ingest.run ...) grava em data/raw e
# data/processed: o usuário sem privilégio precisa poder escrever ali e em logs/.
RUN useradd --create-home --uid 10001 zelia \
    && mkdir -p /app/logs /app/data/raw /app/data/processed \
    && chown zelia /app/logs /app/data/raw /app/data/processed \
    && chmod +x /app/scripts/docker-entrypoint.sh
USER zelia

ENV PATH="/app/.venv/bin:$PATH" \
    LOG_FILE=/app/logs/zelia.jsonl

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
CMD ["uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers"]
