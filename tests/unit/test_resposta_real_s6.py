"""Semana 6, jornada com o LLM real: encaminhamentos, lista numerada e request_id no log."""

from __future__ import annotations

import json
import logging

from src.agents import MultiAgentPipeline
from src.generate.encaminhamentos import normalizar_encaminhamentos
from src.obs import logging as obs_logging
from tests.unit.test_agents import ART7_QUESTION, art7_pipeline
from tests.unit.test_api import FakeLLM


def test_formato_do_contrato_passa_igual() -> None:
    itens = [{"tipo": "defensoria", "descricao": "A Defensoria pode orientar o caso."}]
    assert normalizar_encaminhamentos(itens) == itens


def test_chaves_desconhecidas_viram_tipo_e_descricao() -> None:
    itens = [
        {"servico": "Central de Atendimento à Mulher", "telefone": "180", "motivo": "orientação"},
        {"orgao": "Defensoria Pública", "orientacao": "atendimento gratuito"},
        {"rede": "CRAS do seu bairro", "info": "apoio social"},
    ]
    assert normalizar_encaminhamentos(itens) == [
        {"tipo": "Central de Atendimento à Mulher", "descricao": "orientação", "contato": "180"},
        {"tipo": "Defensoria Pública", "descricao": "atendimento gratuito"},
        {"tipo": "CRAS do seu bairro", "descricao": "apoio social"},
    ]


def test_repetidos_e_vazios_saem() -> None:
    itens = [
        {"tipo": "defensoria", "descricao": "a"},
        {"tipo": "Defensoria", "descricao": "b"},
        {},
        {"tipo": ""},
        "texto solto",
    ]
    assert normalizar_encaminhamentos(itens) == [{"tipo": "defensoria", "descricao": "a"}]


def test_pipeline_entrega_encaminhamentos_normalizados() -> None:
    saida = json.dumps(
        {
            "resposta": "O art. 7º lista as formas de violência.",
            "citacoes": [{"device_id": "lmp/art7", "afirmacao": "Lista as formas."}],
            "encaminhamentos": [{"servico": "Central da Mulher", "telefone": "180"}] * 3,
            "nivel_confianca": "medio",
        }
    )
    resultado = MultiAgentPipeline(art7_pipeline(FakeLLM([saida]))).answer(ART7_QUESTION)
    assert resultado.answer.encaminhamentos == [
        {"tipo": "Central da Mulher", "descricao": "", "contato": "180"}
    ]


def test_request_id_citado_na_mensagem_chega_intacto() -> None:
    """Na jornada real: 'chat_response request_id=6f6317dfc2514aeab0e[CPF]cf'."""

    request_id = "6f6317dfc2514aeab0e98195988649cf"
    registro = logging.LogRecord(
        "src.api.main",
        logging.INFO,
        __file__,
        1,
        "chat_response request_id=%s session_id=%s",
        (request_id, "cpf 123.456.789-09"),
        None,
    )
    registro.request_id = request_id
    linha = json.loads(obs_logging.JsonFormatter().format(registro))
    assert f"request_id={request_id}" in linha["message"]
    assert "123.456.789-09" not in linha["message"]
