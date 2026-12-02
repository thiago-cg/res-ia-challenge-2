"""Aplicação completa em modo offline: Postgres real, sem chamadas a provedores externos.

Para demonstração sem chave de API e para o teste E2E do CI::

    uv run python scripts/preparar_demo_offline.py      # carrega e indexa a base
    uv run uvicorn src.api.offline:app --no-access-log  # interface em /app/

O que é real: Postgres e a busca lexical (FTS em português), API, interface, os seis
agentes, verificador, monitoramento e logs. O que é simulado: o LLM (``MockLLM``, que cita
os dispositivos recuperados) e a leitura de fotos (``MockVision``).

A perna vetorial fica desligada: sem um modelo de embeddings, vetores por hash só trariam
dispositivos aleatórios para a fusão (e uma pergunta fora da base deixaria de ser abstenção).
O banco vetorial entra no modo real (``src.api.main:app``), com pgvector ou Qdrant.
``EMBEDDING_PROVIDER`` continua recusando ``mock``; ``/monitoramento`` mostra ``modo: offline``.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI

from src.agents import MultiAgentPipeline
from src.agents.vision import MockVision
from src.api.main import (
    LazyChatPipeline,
    LegalRAGPipeline,
    PgFtsSearcher,
    PostgresRepo,
    create_app,
)
from src.config import Settings, get_settings

COMPONENTES_OFFLINE = {
    "modo": "offline",
    "dense_backend": "desligado (sem modelo de embeddings)",
    "embedding_provider": "nenhum",
    "llm_provider": "mock",
    "vision_provider": "mock",
}


def configuracao_offline(base: Settings | None = None) -> Settings:
    """As mesmas configurações do .env, com LLM e visão forçados para os simulados."""

    return (base or get_settings()).model_copy(
        update={"llm_provider": "mock", "vision_provider": "mock", "multiagent": True}
    )


class DensoDesligado:
    """Perna vetorial vazia: a fusão RRF fica só com a busca lexical."""

    def search(self, query: str, limit: int, data_fato: date | None = None) -> list[Any]:
        return []


def construir_pipeline_offline(settings: Settings) -> Any:
    # Mesma leitura simulada da demonstração da Semana 5 (decisão fictícia de medida
    # protetiva, art. 22 da LMP), para a jornada com foto ser igual nos dois roteiros.
    from scripts.demo_visao import LEITURA_DECISAO

    pipeline = LegalRAGPipeline(
        repo=PostgresRepo(settings.database_url),
        settings=settings,
        dense=DensoDesligado(),
        fts=PgFtsSearcher(settings.database_url),
    )
    return MultiAgentPipeline(
        pipeline, MockVision(LEITURA_DECISAO), vision_timeout=settings.vision_timeout
    )


def create_offline_app(settings: Settings | None = None) -> FastAPI:
    ativo = configuracao_offline(settings)
    app = create_app(
        settings=ativo,
        pipeline=LazyChatPipeline(lambda: construir_pipeline_offline(ativo)),
    )
    app.state.configuracao_extra = dict(COMPONENTES_OFFLINE)
    return app


app = create_offline_app()
