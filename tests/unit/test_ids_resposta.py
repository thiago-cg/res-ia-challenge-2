"""Semana 6: IDs de dispositivo não aparecem no texto da resposta."""

from __future__ import annotations

from src.agents import MultiAgentPipeline
from src.generate.ids import remover_ids_do_texto
from tests.unit.test_agents import ART7_QUESTION, art7_pipeline
from tests.unit.test_api import FakeLLM, llm_json

ROTULOS = {
    "lmp/art1/cpt": "Lei nº 11.340/2006 (Lei Maria da Penha), art. 1, caput",
    "lmp/art5/cpt": "Lei nº 11.340/2006 (Lei Maria da Penha), art. 5, caput",
    "lmp/art6": "Lei nº 11.340/2006 (Lei Maria da Penha), art. 6",
    "stj-sum-542": "Súmula nº 542 do STJ",
}


def test_parenteses_com_id_somem_como_na_jornada_real() -> None:
    texto = "A lei cria mecanismos para coibir a violência (lmp/art1/cpt). O art. 5º explica."
    assert remover_ids_do_texto(texto, ROTULOS) == (
        "A lei cria mecanismos para coibir a violência. O art. 5º explica."
    )


def test_varios_ids_no_mesmo_parentese() -> None:
    texto = "Isso é violência (lmp/art5/cpt; lmp/art6) e (stj-sum-542, lmp/art6)."
    assert remover_ids_do_texto(texto, ROTULOS) == "Isso é violência e."


def test_parentese_comum_fica() -> None:
    texto = "A Lei Maria da Penha (Lei nº 11.340/2006) protege (veja o art. 5º)."
    assert remover_ids_do_texto(texto, ROTULOS) == texto


def test_id_desconhecido_nao_e_tocado() -> None:
    texto = "Consulte (cp/art129) e e/ou a Defensoria."
    assert remover_ids_do_texto(texto, ROTULOS) == texto


def test_id_solto_vira_o_nome_do_dispositivo() -> None:
    texto = "Segundo lmp/art5/cpt, a violência pode ser psicológica."
    assert remover_ids_do_texto(texto, ROTULOS) == (
        "Segundo Lei nº 11.340/2006 (Lei Maria da Penha), art. 5, caput, "
        "a violência pode ser psicológica."
    )


def test_resposta_do_pipeline_sai_sem_id_e_mantem_a_citacao() -> None:
    llm = FakeLLM(
        [llm_json(["lmp/art7"], resposta="O art. 7º lista as formas de violência (lmp/art7).")]
    )
    resultado = MultiAgentPipeline(art7_pipeline(llm)).answer(ART7_QUESTION)

    assert resultado.answer.resposta == "O art. 7º lista as formas de violência."
    assert [c.device_id for c in resultado.answer.citacoes] == ["lmp/art7"]
