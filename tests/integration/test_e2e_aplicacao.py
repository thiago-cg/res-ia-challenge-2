"""Semana 6 — a aplicação integrada, de ponta a ponta, contra um Postgres de verdade.

Diferente dos testes de unidade, aqui nada é montado à mão: a aplicação é a mesma de
``src.api.offline:app`` (``create_app`` + repositório Postgres + busca lexical real +
agentes), e as rotas ``/api/v1`` usam a fábrica de conexão do servidor publicado. Foi esse
caminho que escondeu o ``KeyError: 0`` de ``autenticar()``: os testes antigos de ``/api/v1``
abriam a própria conexão e nunca passavam pela fábrica do servidor.

Só o LLM e a leitura de fotos são simulados (sem chave de API no CI).
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
FOTO = ROOT / "scripts" / "demo_assets" / "decisao_ficticia.png"


@pytest.fixture(scope="module")
def cliente() -> TestClient:
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Postgres not reachable; set TEST_DATABASE_URL")

    from scripts.preparar_demo_offline import main as preparar
    from src.api.offline import create_offline_app
    from src.config import Settings

    assert preparar(["--database-url", dsn]) == 0
    app = create_offline_app(Settings(_env_file=None, database_url=dsn))
    # O cookie de capacidade do /api/v1 é Secure: o cliente fala https, como em produção.
    return TestClient(app, base_url="https://testserver")


def _chat(cliente: TestClient, mensagem: str) -> dict:
    resposta = cliente.post("/chat", json={"session_id": "e2e", "message": mensagem, "trace": True})
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


@pytest.mark.integration
def test_health_mostra_banco_no_ar_e_qdrant_fora_do_caminho(cliente: TestClient) -> None:
    saude = cliente.get("/health").json()
    assert saude["database"] == "ok"
    assert saude["qdrant"] == "nao_usado"
    assert saude["status"] == "ok"


@pytest.mark.integration
def test_pergunta_percorre_os_agentes_e_cita_a_base(cliente: TestClient) -> None:
    corpo = _chat(
        cliente,
        "A ação penal por lesão corporal em violência doméstica é pública incondicionada?",
    )

    assert corpo["abstencao"] is False
    citada = next(c for c in corpo["citacoes"] if c["device_id"] == "stj-sum-542")
    agentes = [etapa["agent"] for etapa in corpo["trace"]]
    assert agentes == ["seguranca", "recuperacao", "resposta", "verificador", "orquestrador"]

    fonte = cliente.get("/sources/stj-sum-542", params={"version": citada["norm_version_id"]})
    assert fonte.status_code == 200
    assert "pública incondicionada" in fonte.json()["texto_literal"]


@pytest.mark.integration
def test_fora_da_base_vira_abstencao_sem_citacao(cliente: TestClient) -> None:
    corpo = _chat(cliente, "Qual o melhor investimento em ações para este ano?")
    assert corpo["abstencao"] is True
    assert corpo["citacoes"] == []


@pytest.mark.integration
def test_emergencia_nao_toca_a_base(cliente: TestClient) -> None:
    corpo = _chat(cliente, "socorro, ele está aqui")
    assert corpo["emergencia"] is True
    assert [etapa["agent"] for etapa in corpo["trace"]] == ["seguranca"]


@pytest.mark.integration
def test_foto_passa_pela_visao_e_oculta_dados_pessoais(cliente: TestClient) -> None:
    resposta = cliente.post(
        "/chat/imagem",
        json={
            "session_id": "e2e",
            "imagem_base64": base64.b64encode(FOTO.read_bytes()).decode(),
            "message": "Quanto tempo vale essa decisão?",
            "trace": True,
        },
    )
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert [etapa["agent"] for etapa in corpo["trace"]][:2] == ["seguranca", "visao"]
    assert corpo["entrada_entendida"]["tipo_documento"] == "medida_protetiva"
    assert "123.456.789-09" not in resposta.text


@pytest.mark.integration
def test_api_v1_com_a_conexao_do_servidor_aceita_mensagem(cliente: TestClient) -> None:
    criada = cliente.post("/api/v1/conversations")
    assert criada.status_code == 201
    conversa = criada.json()["conversation_id"]

    enviada = cliente.post(
        f"/api/v1/conversations/{conversa}/messages",
        json={"message": "O que é medida protetiva?", "client_message_id": str(uuid4())},
    )
    # Antes da correção: 500 (KeyError: 0 em autenticar, linhas dict_row).
    assert enviada.status_code == 202, enviada.text
    cliente.delete(f"/api/v1/conversations/{conversa}")


@pytest.mark.integration
def test_monitoramento_resume_a_jornada(cliente: TestClient) -> None:
    snap = cliente.get("/monitoramento").json()
    assert snap["atendimentos"] >= 4
    assert snap["desfechos"].get("emergencia", 0) >= 1
    assert {"seguranca", "visao", "recuperacao", "resposta", "verificador"} <= set(snap["agentes"])
    assert snap["configuracao"]["modo"] == "offline"
