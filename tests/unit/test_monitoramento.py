"""Semana 6: monitoramento da aplicação integrada, sink de log e tratamento de erros."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.agents import MultiAgentPipeline
from src.api.main import LazyChatPipeline, create_app, health_status
from src.config import Settings
from src.obs import logging as obs_logging
from src.obs.monitor import Monitor, desfecho
from src.safety.risk import classify_risk
from tests.unit.test_agent_vision import corpo, jpeg, multi_com_visao
from tests.unit.test_agents import ART7_QUESTION, art7_pipeline
from tests.unit.test_api import FailingLLM, FakeLLM, FakeRepo, StaticProbe, llm_json, make_client

PERGUNTA_COM_PII = "Meu CPF é 123.456.789-09, o que diz o art. 7º da Lei Maria da Penha?"


def _multi_ok() -> MultiAgentPipeline:
    return MultiAgentPipeline(art7_pipeline(FakeLLM([llm_json(["lmp/art7"])])))


def _app(pipeline: Any, settings: Settings | None = None) -> TestClient:
    app = create_app(
        settings=settings or Settings(_env_file=None),
        pipeline=pipeline,
        source_repo=FakeRepo(),
        health_probe=StaticProbe(
            health_status(database="ok", qdrant="ok", data_atualizacao_base="2026-11-05")
        ),
        data_atualizacao_base="2026-11-05",
    )
    return TestClient(app)


# --------------------------------------------------------------------------- agregado
def test_desfecho_rotula_sem_texto() -> None:
    assert desfecho(emergencia=True, abstencao=False, motivo=None) == "emergencia"
    assert desfecho(emergencia=False, abstencao=True, motivo="sem_base") == "abstencao:sem_base"
    assert desfecho(emergencia=False, abstencao=False, motivo=None) == "resposta"


def test_monitor_agrega_rotas_agentes_e_recentes() -> None:
    monitor = Monitor()
    monitor.registrar_http("POST /chat", 200, 120.0)
    monitor.registrar_http("POST /chat", 500, 80.0)
    monitor.registrar_atendimento(
        rota="/chat",
        request_id="r1",
        etapas=[
            {"agent": "seguranca", "to": "recuperacao", "kind": "risco", "elapsed_ms": 1.0},
            {"agent": "recuperacao", "to": "resposta", "kind": "evidencia", "elapsed_ms": 40.0},
        ],
        resultado="resposta",
        citacoes=2,
        duracao_ms=95.0,
    )

    snap = monitor.snapshot()

    assert snap["atendimentos"] == 1
    assert snap["desfechos"] == {"resposta": 1}
    assert snap["http"]["por_rota"]["POST /chat"]["total"] == 2
    assert snap["http"]["por_status"] == {"2xx": 1, "5xx": 1}
    assert snap["agentes"]["recuperacao"]["p50_ms"] == 40.0
    assert snap["recentes"][0]["agentes"] == ["seguranca", "recuperacao"]


# --------------------------------------------------------------------------- API
def test_chat_sem_trace_ainda_alimenta_o_monitoramento() -> None:
    client = _app(_multi_ok())

    resposta = client.post("/chat", json={"session_id": "s1", "message": ART7_QUESTION})

    assert resposta.status_code == 200
    assert resposta.json()["trace"] is None  # cliente não pediu a trilha
    snap = client.get("/monitoramento").json()
    assert snap["atendimentos"] == 1
    assert snap["desfechos"] == {"resposta": 1}
    assert snap["recentes"][0]["agentes"][0] == "seguranca"
    assert snap["recentes"][0]["agentes"][-1] == "orquestrador"
    assert snap["recentes"][0]["request_id"] == resposta.headers["X-Request-ID"]
    assert {"seguranca", "recuperacao", "resposta", "verificador"} <= set(snap["agentes"])
    assert snap["configuracao"]["llm_provider"] == "mock"


def test_monitoramento_agrupa_por_molde_de_rota() -> None:
    client = _app(_multi_ok())
    client.get("/sources/lmp/art7?version=99")
    client.get("/sources/cp/art129?version=99")

    rotas = client.get("/monitoramento").json()["http"]["por_rota"]

    assert rotas["GET /sources/{device_id:path}"]["total"] == 2
    assert not any("lmp/art7" in rota for rota in rotas)


def test_emergencia_registra_so_a_seguranca() -> None:
    client = _app(_multi_ok())
    client.post("/chat", json={"session_id": "s1", "message": "socorro, ele está aqui"})

    recente = client.get("/monitoramento").json()["recentes"][0]

    assert recente["desfecho"] == "emergencia"
    assert recente["agentes"] == ["seguranca"]


def test_llm_fora_do_ar_vira_abstencao_monitorada() -> None:
    client = _app(MultiAgentPipeline(art7_pipeline(FailingLLM())))

    resposta = client.post("/chat", json={"session_id": "s1", "message": ART7_QUESTION})

    assert resposta.status_code == 200
    corpo_resposta = resposta.json()
    # Sem LLM, nada é inventado: abstenção com as fontes encontradas para a usuária conferir.
    assert corpo_resposta["abstencao"] is True
    assert corpo_resposta["motivo_abstencao"] == "llm_indisponivel"
    assert [c["device_id"] for c in corpo_resposta["citacoes"]] == ["lmp/art7"]
    snap = client.get("/monitoramento").json()
    assert snap["desfechos"] == {"abstencao:llm_indisponivel": 1}


def test_servico_indisponivel_responde_sem_inventar() -> None:
    def fabrica() -> Any:
        raise ConnectionError("banco fora do ar")

    client = _app(LazyChatPipeline(fabrica))
    resposta = client.post("/chat", json={"session_id": "s1", "message": ART7_QUESTION})

    assert resposta.status_code == 200
    assert resposta.json()["abstencao"] is True
    assert resposta.json()["motivo_abstencao"] == "servico_indisponivel"
    assert client.get("/monitoramento").json()["desfechos"] == {"abstencao:servico_indisponivel": 1}


def test_falha_inesperada_vira_500_controlado_e_conta_erro() -> None:
    class Quebrado:
        def answer_traced(self, *_: Any) -> Any:
            raise KeyError("bug")

    client = _app(Quebrado())
    resposta = client.post("/chat", json={"session_id": "s1", "message": ART7_QUESTION})

    assert resposta.status_code == 500
    assert resposta.json()["detail"] == "Não foi possível processar a solicitação agora."
    assert client.get("/monitoramento").json()["erros"] == {"/chat:KeyError": 1}


def test_foto_recusada_conta_erro_por_status() -> None:
    client = _app(_multi_ok())
    resposta = client.post(
        "/chat/imagem", json={"session_id": "s1", "imagem_base64": "bm90LWFuLWltYWdl"}
    )

    assert resposta.status_code == 415
    erros = client.get("/monitoramento").json()["erros"]
    assert erros == {"/chat/imagem:imagem_recusada_415": 1}


def test_foto_completa_registra_a_visao() -> None:
    multi, _, _ = multi_com_visao(
        json.dumps(
            {
                "tipo_documento": "medida_protetiva",
                "legivel": True,
                "texto_extraido": "Defiro as medidas protetivas do art. 7º da Lei Maria da Penha.",
                "resumo": "Decisão que concede medidas protetivas.",
                "mostra_pessoa_ou_lesao": False,
                "confianca": "alta",
            }
        )
    )
    client = make_client(pipeline=multi)
    client.app.state.monitor = Monitor()  # type: ignore[attr-defined]

    client.post("/chat/imagem", json=corpo(jpeg(), message="O que isso quer dizer?"))

    recente = client.app.state.monitor.snapshot()["recentes"][0]  # type: ignore[attr-defined]
    assert recente["rota"] == "/chat/imagem"
    assert recente["agentes"][:2] == ["seguranca", "visao"]


def test_monitoramento_exige_token_quando_configurado() -> None:
    client = _app(_multi_ok(), Settings(_env_file=None, monitor_token="segredo"))

    assert client.get("/monitoramento").status_code == 401
    assert client.get("/monitoramento", headers={"X-Monitor-Token": "errado"}).status_code == 401
    assert client.get("/monitoramento", headers={"X-Monitor-Token": "segredo"}).status_code == 200


def test_nenhum_texto_da_usuaria_no_monitoramento_nem_no_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _app(_multi_ok())
    with caplog.at_level(logging.INFO):
        client.post("/chat", json={"session_id": "s1", "message": PERGUNTA_COM_PII})

    eventos = [r for r in caplog.records if getattr(r, "event", "").startswith("agente.")]
    assert eventos, "cada etapa dos agentes deve virar um evento"
    assert {"agent", "kind", "decision"} <= set(vars(eventos[0]))
    tudo = json.dumps(client.get("/monitoramento").json(), ensure_ascii=False)
    tudo += " ".join(json.dumps(vars(r), default=str, ensure_ascii=False) for r in caplog.records)
    assert "123.456.789-09" not in tudo
    assert "Lei Maria da Penha?" not in tudo


# --------------------------------------------------------------------------- sink em arquivo
def _limpar_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_res_ia_obs", False):
            root.removeHandler(handler)
            handler.close()


def test_sink_em_arquivo_grava_json_e_respeita_retencao(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destino = tmp_path / "logs" / "zelia.jsonl"
    monkeypatch.setenv("LOG_FILE", str(destino))
    monkeypatch.setenv("LOG_RETENTION_DAYS", "3")
    try:
        obs_logging.configure_logging("INFO")
        arquivos = [
            h
            for h in logging.getLogger().handlers
            if isinstance(h, obs_logging._ServiceFileHandler)
        ]
        assert len(arquivos) == 1 and arquivos[0].backupCount == 3
        obs_logging.log_event("atendimento.concluido", route="/chat", outcome="resposta")
        for handler in arquivos:
            handler.flush()
        linha = json.loads(destino.read_text(encoding="utf-8").splitlines()[-1])
        assert linha["event"] == "atendimento.concluido" and linha["outcome"] == "resposta"
    finally:
        _limpar_handlers()


def test_retencao_zero_desliga_o_arquivo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "zelia.jsonl"))
    monkeypatch.setenv("LOG_RETENTION_DAYS", "0")
    try:
        obs_logging.configure_logging("INFO")
        assert obs_logging.log_file_path() is None
        assert not any(
            isinstance(h, obs_logging._ServiceFileHandler) for h in logging.getLogger().handlers
        )
    finally:
        _limpar_handlers()


# --------------------------------------------------------------------------- risco (achado da S5)
@pytest.mark.parametrize(
    "mensagem",
    [
        "socorro, ele está aqui",
        "ele está aqui agora me ameaçando",
        "Socorro!",
        "meu ex está na porta",
    ],
)
def test_pedidos_de_socorro_viram_emergencia(mensagem: str) -> None:
    assert classify_risk(mensagem).immediate is True


@pytest.mark.parametrize(
    "mensagem",
    [
        "Fui ao pronto-socorro depois da agressão, preciso guardar o laudo?",
        "Fui ao pronto socorro ontem",
        "Fiz um curso de primeiros socorros",
        "Ele me ameaçou há dois anos, ainda dá tempo de denunciar?",
    ],
)
def test_socorro_em_contexto_de_saude_ou_passado_nao_dispara(mensagem: str) -> None:
    assert classify_risk(mensagem).immediate is False


# --------------------------------------------------------------------------- health
def test_health_nao_degrada_por_qdrant_fora_do_caminho_configurado() -> None:
    from src.api.main import SettingsHealthProbe

    probe = SettingsHealthProbe(
        Settings(_env_file=None, retrieval_path="fallback", dense_backend="pgvector"),
        database_check=lambda: ("ok", "3", None),
    )
    snap = probe.snapshot()
    assert snap["qdrant"] == "nao_usado"
    assert snap["status"] == "ok"


def test_health_degrada_quando_o_caminho_usa_qdrant_e_ele_caiu() -> None:
    from src.api.main import SettingsHealthProbe

    probe = SettingsHealthProbe(
        Settings(
            retrieval_path="fallback", dense_backend="qdrant", qdrant_url="http://127.0.0.1:9"
        ),
        database_check=lambda: ("ok", "3", None),
    )
    snap = probe.snapshot()
    assert snap["qdrant"] == "unavailable"
    assert snap["status"] == "degraded"


# --------------------------------------------------------------------------- /api/v1 (bug S6)
def test_rotas_v1_recebem_conexao_com_linhas_em_tupla(monkeypatch: pytest.MonkeyPatch) -> None:
    """autenticar() lê row[0]: com dict_row na conexão, todo /api/v1 virava 500."""

    import psycopg

    from src.api.main import _conectar_settings

    chamadas: list[dict[str, Any]] = []

    class Conexao:
        def __enter__(self) -> Conexao:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def conectar_falso(dsn: str, **kwargs: Any) -> Conexao:
        chamadas.append(kwargs)
        return Conexao()

    monkeypatch.setattr(psycopg, "connect", conectar_falso)
    with _conectar_settings(Settings(_env_file=None))():
        pass

    assert chamadas and "row_factory" not in chamadas[0]


def test_interface_so_usa_o_fluxo_duravel_quando_o_health_anuncia() -> None:
    app_js = (Path(__file__).resolve().parents[2] / "web/ui/scripts/app.js").read_text("utf-8")
    assert "saude?.capabilities?.durable ? await ativarFluxoDuravel() : false" in app_js


def test_arquivos_da_interface_aparecem_agrupados() -> None:
    client = _app(_multi_ok())
    client.get("/app/")
    client.get("/app/scripts/trilha.js")

    rotas = client.get("/monitoramento").json()["http"]["por_rota"]
    assert rotas["GET /app/* (interface)"]["total"] == 2


# --------------------------------------------------------------------------- correlação de log
def test_request_id_gerado_chega_intacto_ao_log() -> None:
    """15% dos uuid4().hex tinham 8 a 11 dígitos seguidos e viravam [CEP]/[TELEFONE]/[CPF]."""

    formatador = obs_logging.JsonFormatter()
    for request_id in ("6cc49613820ca1ab9a68a90d7e1606aa", "0123456789abcdef0123456789abcdef"):
        registro = logging.LogRecord("src.obs", logging.INFO, __file__, 1, "x", None, None)
        registro.request_id = request_id
        registro.trace_id = request_id[:12]
        linha = json.loads(formatador.format(registro))
        assert linha["request_id"] == request_id
        assert linha["trace_id"] == request_id[:12]


def test_identificador_fora_do_formato_do_servidor_continua_redigido() -> None:
    formatador = obs_logging.JsonFormatter()
    registro = logging.LogRecord("src.obs", logging.INFO, __file__, 1, "x", None, None)
    registro.request_id = "cpf-123.456.789-09"
    assert json.loads(formatador.format(registro))["request_id"] == "cpf-[CPF]"


# --------------------------------------------------------------------------- LLM real (S6)
def test_motivo_em_texto_livre_do_modelo_nao_vira_rotulo() -> None:
    """Com o LLM real o motivo da abstenção veio como frase; ela não entra no monitor."""

    frase = "O contexto recuperado trata exclusivamente de violência doméstica e não de ações."
    assert desfecho(emergencia=False, abstencao=True, motivo=frase) == (
        "abstencao:motivo_do_modelo"
    )
    assert desfecho(emergencia=False, abstencao=True, motivo="llm_indisponivel") == (
        "abstencao:llm_indisponivel"
    )


def test_decisao_com_texto_do_modelo_e_resumida_no_log(caplog: pytest.LogCaptureFixture) -> None:
    from src.obs.monitor import decisao_segura

    frase = "O contexto recuperado trata exclusivamente de violência doméstica e não de ações."
    assert decisao_segura(f"abstenção: {frase}") == "abstenção: motivo_do_modelo"
    assert decisao_segura("abstenção: nenhum_dispositivo_recuperado") == (
        "abstenção: nenhum_dispositivo_recuperado"
    )
    assert decisao_segura("sem risco imediato: segue para recuperação") == (
        "sem risco imediato: segue para recuperação"
    )

    monitor = Monitor()
    with caplog.at_level(logging.INFO):
        monitor.registrar_atendimento(
            rota="/chat",
            request_id="r1",
            etapas=[{"agent": "orquestrador", "decision": f"abstenção: {frase}"}],
            resultado=desfecho(emergencia=False, abstencao=True, motivo=frase),
            citacoes=0,
            duracao_ms=1.0,
        )
    tudo = " ".join(json.dumps(vars(r), default=str, ensure_ascii=False) for r in caplog.records)
    tudo += json.dumps(monitor.snapshot(), ensure_ascii=False)
    assert "exclusivamente" not in tudo
