import json
import logging
from datetime import date
from pathlib import Path

import pytest

from src.contracts import QueryFacts
from src.retrieve.query import (
    QUERY_UNDERSTANDING_PROMPT_V1,
    expand_legal_query,
    extract_data_fato,
    understand_query,
)

VALID_PAYLOAD = {
    "fatos": {
        "relacao": "ex-companheiro",
        "tipo_violencia": ["fisica", "psicologica"],
        "urgencia": "recente",
        "data_fato": "2026-01-02",
        "uf": "SP",
    },
    "consulta_juridica": "Quais medidas protetivas cabem?",
    "subperguntas": ["medidas protetivas", "prazo para denunciar", "registro de ocorrência"],
}


def make_facts(**overrides: object) -> QueryFacts:
    data = {
        "relacao": "companheiro",
        "tipo_violencia": ["fisica"],
        "urgencia": "imediata",
        "data_fato": date(2025, 5, 4),
        "uf": "RJ",
    }
    data.update(overrides)
    return QueryFacts(**data)


def test_extract_data_fato_accepts_brazilian_and_iso_dates() -> None:
    assert extract_data_fato("O fato ocorreu em 05/03/2023.") == date(2023, 3, 5)
    assert extract_data_fato("O fato ocorreu em 2023-03-05.") == date(2023, 3, 5)


def test_extract_data_fato_accepts_a_year_reference() -> None:
    assert extract_data_fato("Ele me agrediu em 2023.") == date(2023, 1, 1)


def test_extract_data_fato_accepts_relative_years() -> None:
    assert extract_data_fato("Ele me agrediu há 2 anos.", today=date(2026, 11, 6)) == date(
        2024, 11, 6
    )


def test_extract_data_fato_accepts_relative_months() -> None:
    assert extract_data_fato("A ameaça foi há 6 meses.", today=date(2026, 11, 6)) == date(
        2026, 5, 6
    )


def test_extract_data_fato_never_invents_when_ambiguous() -> None:
    assert extract_data_fato("Foi em 05/03/2023 ou 06/03/2023.") is None
    assert extract_data_fato("Foi em 2023 e há 2 anos.", today=date(2026, 11, 6)) is None
    assert extract_data_fato("Como pedir medida protetiva?") is None
    assert extract_data_fato("Foi em 31/02/2023.") is None


def test_prompt_is_versioned_and_contains_schema() -> None:
    assert "query_understanding_v1" in QUERY_UNDERSTANDING_PROMPT_V1
    for key in (
        "fatos",
        "relacao",
        "tipo_violencia",
        "urgencia",
        "data_fato",
        "uf",
        "consulta_juridica",
        "subperguntas",
    ):
        assert key in QUERY_UNDERSTANDING_PROMPT_V1


def test_deterministic_fallback_without_llm() -> None:
    plan = understand_query("Ele me empurrou")
    assert plan.consulta_juridica == "Ele me empurrou"
    assert plan.subperguntas == ["Ele me empurrou"]
    assert plan.fatos.relacao == "desconhecido"
    assert plan.fatos.tipo_violencia == []
    assert plan.fatos.urgencia == "desconhecida"
    assert plan.fatos.data_fato is None
    assert plan.fatos.uf is None


def test_fallback_expands_denuncia_into_legal_language() -> None:
    plan = understand_query("Se eu não fizer a denúncia, o processo não anda?")

    assert "ação penal pública incondicionada" in plan.consulta_juridica
    assert "prazo 12 meses" in plan.consulta_juridica
    assert plan.subperguntas == [plan.consulta_juridica]


def test_fallback_expands_boletim_and_risk_language() -> None:
    plan = understand_query("Preciso registrar boletim de ocorrência para pedir medida protetiva?")

    assert "independente de boletim de ocorrência" in plan.consulta_juridica
    assert "vigora enquanto persistir o risco" in plan.consulta_juridica


def test_fallback_expands_legal_aid_question() -> None:
    plan = understand_query("Onde procuro ajuda se não tenho dinheiro para advogado?")

    assert "assistência jurídica gratuita" in plan.consulta_juridica
    assert "Defensoria Pública" in plan.consulta_juridica


def test_fallback_expansion_does_not_duplicate_terms() -> None:
    plan = understand_query("Ele me ameaçou; a ameaça é crime?")

    assert plan.consulta_juridica.count("crime de ameaça artigo 147") == 1


def test_llm_valid_json_is_parsed() -> None:
    prompts: list[str] = []

    def fake_llm(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(VALID_PAYLOAD)

    plan = understand_query("Ele me empurrou", llm_call=fake_llm)

    assert "Ele me empurrou" in prompts[0]
    assert "query_understanding_v1" in prompts[0]
    assert plan.fatos.relacao == "ex-companheiro"
    assert plan.fatos.tipo_violencia == ["fisica", "psicologica"]
    assert plan.fatos.urgencia == "recente"
    assert plan.fatos.data_fato == date(2026, 1, 2)
    assert plan.fatos.uf == "SP"
    assert plan.consulta_juridica == "Quais medidas protetivas cabem?"
    assert plan.subperguntas == [
        "medidas protetivas",
        "prazo para denunciar",
        "registro de ocorrência",
    ]


def test_invalid_json_falls_back_to_raw_question(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        plan = understand_query("Preciso de ajuda", llm_call=lambda _: "isto não é json")

    assert plan.consulta_juridica == "Preciso de ajuda"
    assert plan.subperguntas == ["Preciso de ajuda"]
    assert plan.fatos.relacao == "desconhecido"
    assert plan.fatos.data_fato is None
    assert "invalid" in caplog.text.lower() or "fallback" in caplog.text.lower()


def test_schema_failure_falls_back() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["fatos"]["relacao"] = "amigo"
    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload))
    assert plan.subperguntas == ["Pergunta"]
    assert plan.fatos.relacao == "desconhecido"


def test_llm_exception_falls_back() -> None:
    def failing(_: str) -> str:
        raise TimeoutError("llm timed out")

    plan = understand_query("Pergunta original", llm_call=failing)
    assert plan.consulta_juridica == "Pergunta original"
    assert plan.subperguntas == ["Pergunta original"]
    assert plan.fatos.data_fato is None


def test_subquestions_are_truncated() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["subperguntas"] = ["a", "b", "c", "d", "e"]

    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload))
    assert plan.subperguntas == ["a", "b", "c"]


def test_max_subquestions_parameter_is_respected() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["subperguntas"] = ["a", "b", "c"]

    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload), max_subquestions=2)
    assert plan.subperguntas == ["a", "b"]


def test_empty_subquestions_fall_back_to_original_question() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["subperguntas"] = []

    plan = understand_query("Pergunta original", llm_call=lambda _: json.dumps(payload))
    assert plan.subperguntas == ["Pergunta original"]


def test_caller_facts_are_preserved() -> None:
    provided = make_facts()

    def fake_llm(_: str) -> str:
        payload = json.loads(json.dumps(VALID_PAYLOAD))
        payload["fatos"]["data_fato"] = "2020-01-01"
        payload["fatos"]["uf"] = "AM"
        return json.dumps(payload)

    plan = understand_query("Pergunta", facts=provided, llm_call=fake_llm)
    assert plan.fatos == provided


def test_date_is_never_invented() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["fatos"]["data_fato"] = None
    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload))
    assert plan.fatos.data_fato is None

    payload_without_date = json.loads(json.dumps(VALID_PAYLOAD))
    del payload_without_date["fatos"]["data_fato"]
    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload_without_date))
    assert plan.fatos.data_fato is None


def test_invalid_date_falls_back_without_inventing() -> None:
    payload = json.loads(json.dumps(VALID_PAYLOAD))
    payload["fatos"]["data_fato"] = "2026-13-40"

    plan = understand_query("Pergunta", llm_call=lambda _: json.dumps(payload))
    assert plan.subperguntas == ["Pergunta"]
    assert plan.fatos.data_fato is None


def test_fenced_json_is_accepted() -> None:
    fenced = "```json\n" + json.dumps(VALID_PAYLOAD) + "\n```"
    plan = understand_query("Pergunta", llm_call=lambda _: fenced)
    assert plan.fatos.relacao == "ex-companheiro"
    assert len(plan.subperguntas) == 3


def test_understanding_can_disable_expansion_for_ablation() -> None:
    question = "Ele me ameaçou; ainda dá tempo de denunciar?"

    expanded = understand_query(question)
    plain = understand_query(question, expand=False)

    assert expanded.subperguntas[0] != question
    assert plain.subperguntas == [question]
    assert plain.consulta_juridica == question


# ---------------------------------------------------------------------------
# Item 1.3b -- cobertura da expansao deterministica em acao_penal
#
# A RCA de stj-sum-542 (docs/reviews/rca-stj-sum-542.md, §5.4 e §10) mediu que
# a regra 1 de src/retrieve/query.py:177-182 so dispara em denunci*, e que 11
# perguntas do dataset tem stj-sum-542 como ouro unico.  Delas, q032, q036 e
# q038 dizem o que a regra ja cobre com outro vocabulario: representar, queixa
# e autorizar.  Decisao do lead: cobrir os tres anexando o MESMO texto da regra
# de denunci*; boletim (q039) fica de fora porque a palavra aparece em 9
# perguntas, 7 delas de medida_protetiva, onde o texto correto e outro (RCA §8).
# ---------------------------------------------------------------------------

RAIZ = Path(__file__).resolve().parents[2]
PERGUNTAS_150 = RAIZ / "data" / "eval" / "questions_150.jsonl"

#: Texto que a regra de denunci* ja anexa (src/retrieve/query.py:180-181).
#: Fixado de proposito: a correcao reusa ESTE texto, nao escreve outro.
EXPANSAO_DA_DENUNCIA = (
    "ação penal pública incondicionada representação prazo 12 meses "
    "lesão corporal violência doméstica"
)

#: Perguntas-alvo: q032 diz "representar", q036 "queixa", q038 "autorizar".
ALVOS = ("q032", "q036", "q038")

#: As 14 perguntas do dataset que casam com a regra de denunci*, medidas em
#: 2026-11-25 com a regex de src/retrieve/query.py:179.
JA_EXPANDIAM_POR_DENUNCIA = (
    "q001",
    "q002",
    "q021",
    "q023",
    "q025",
    "q027",
    "q031",
    "q033",
    "q034",
    "q035",
    "q037",
    "q050",
    "q112",
    "q119",
)

#: Das 14, as duas que tambem casam a regra de ameaca: o texto da denuncia
#: continua sendo o primeiro anexado, mas nao e o unico.
DENUNCIA_COM_OUTRA_REGRA = frozenset({"q112", "q119"})

#: Perguntas que ja expandiam antes deste item (43 de 150), medidas em
#: 2026-11-25 com expand_legal_query sobre data/eval/questions_150.jsonl.
EXPANDIAM_ANTES = frozenset(
    {
        "q001",
        "q002",
        "q003",
        "q005",
        "q008",
        "q009",
        "q010",
        "q021",
        "q022",
        "q023",
        "q024",
        "q025",
        "q027",
        "q030",
        "q031",
        "q033",
        "q034",
        "q035",
        "q037",
        "q042",
        "q050",
        "q061",
        "q070",
        "q091",
        "q093",
        "q094",
        "q096",
        "q097",
        "q100",
        "q101",
        "q103",
        "q106",
        "q108",
        "q111",
        "q112",
        "q115",
        "q117",
        "q118",
        "q119",
        "q120",
        "q137",
        "q144",
        "q150",
    }
)

#: Frases com a palavra dos gatilhos em outro sentido: queixa medica, autorizacao
#: de exame e representacao processual de si mesmo (pro se) ou por advogado.
#: Terceiro campo: True quando uma regra PREEXISTENTE tambem dispara (advogado ->
#: assistencia juridica gratuita); nelas o texto final nao volta a ser igual a
#: frase, e a guarda exige so a ausencia do vocabulario da 542.
FORA_DO_SENTIDO_DE_ACAO_PENAL = (
    ("queixa_medica", "Estou com queixa de dor nas costas", False),
    # Bateria do avaliador (checagem 3, 2026-11-25): a familia clinica sem "de".
    ("queixa_medica_sem_de", "Estou com queixa médica", False),
    ("queixa_clinica", "A queixa clínica é dor lombar", False),
    ("queixa_dermatologica", "queixa dermatológica", False),
    ("autorizar_exame", "Preciso autorizar o exame", False),
    ("representar_se", "Ele vai se representar sozinho no processo", False),
    # Probe do lead (2026-11-25), fora do dataset de avaliacao: pronome reflexivo
    # imediatamente antes do verbo = representacao em causa propria ou por
    # advogado; "representante legal" e a mesma familia de sentido.
    ("representar_me", "Vou me representar sozinho no processo", False),
    ("representar_me_sem_advogado", "Posso me representar sem advogado", True),
    ("representar_por_advogado", "Meu advogado vai me representar", True),
    ("representante_legal", "Meu representante legal vai me acompanhar", False),
    # Bateria do reavaliador (checagem 5, 2026-11-26): nos/lhe, dois espacos e tab --
    # o que estava so no comentario passa a estar pinado.
    ("representar_nos", "Nós vamos nos representar sozinhos", False),
    ("representar_lhe", "Vou lhe representar no tribunal", False),
    ("representar_me_2espacos", "Vou me  representar sozinho no processo", False),
    ("representar_me_tab", "me\trepresentar", False),
)


def _perguntas_150() -> dict[str, dict[str, object]]:
    registros = [
        json.loads(linha)
        for linha in PERGUNTAS_150.read_text(encoding="utf-8").splitlines()
        if linha.strip()
    ]
    return {str(registro["id"]): registro for registro in registros}


def _sufixo(texto: str) -> str:
    """Texto que a expansao anexa; string vazia quando a pergunta nao expande."""
    expandido = expand_legal_query(texto)
    limpo = texto.strip()
    assert expandido.startswith(limpo)
    return expandido[len(limpo) :]


@pytest.mark.parametrize("qid", ALVOS)
def test_pergunta_alvo_de_acao_penal_passa_a_expandir(qid: str) -> None:
    """q032/q036/q038 dizem com outras palavras o que a regra 1 ja cobre."""
    pergunta = str(_perguntas_150()[qid]["pergunta"])

    expandida = expand_legal_query(pergunta)

    assert expandida != pergunta.strip(), qid
    assert expandida.startswith(pergunta.strip()), qid


def test_texto_novo_e_identico_ao_da_regra_de_denuncia() -> None:
    """Paridade de texto: nenhum vocabulario novo e inventado para os alvos.

    q035 e q037 sao a ancora: ja expandem so pela regra de denunci*, entao o
    sufixo delas E o texto que as tres perguntas-alvo tem de receber.
    """
    perguntas = _perguntas_150()
    referencia = _sufixo(str(perguntas["q035"]["pergunta"]))

    assert referencia == " " + EXPANSAO_DA_DENUNCIA
    assert _sufixo(str(perguntas["q037"]["pergunta"])) == referencia

    sufixos = {qid: _sufixo(str(perguntas[qid]["pergunta"])) for qid in ALVOS}
    assert sufixos == {qid: referencia for qid in ALVOS}

    for qid in ALVOS:
        texto = str(perguntas[qid]["pergunta"]).strip()
        assert expand_legal_query(texto) == texto + referencia, qid


@pytest.mark.parametrize(
    ("frase", "outra_regra"),
    [(frase, outra) for _, frase, outra in FORA_DO_SENTIDO_DE_ACAO_PENAL],
    ids=[nome for nome, _, _ in FORA_DO_SENTIDO_DE_ACAO_PENAL],
)
def test_gatilho_nao_dispara_fora_do_sentido_de_acao_penal(frase: str, outra_regra: bool) -> None:
    """A palavra-gatilho sozinha nao basta: o sentido tem de ser o da acao penal.

    Nenhuma das frases abaixo fala da representacao/queixa/autorizacao que
    condiciona a persecucao penal; anexar o vocabulario da 542 ali seria ruido.
    Este teste e o que impede o gatilho de virar busca por substring.

    Em "Posso me representar sem advogado" e "Meu advogado vai me representar"
    a regra preexistente de "advogado" tambem dispara (assistencia juridica
    gratuita, src/retrieve/query.py); o que a guarda proibe nelas e o
    vocabulario da 542.
    """
    expandida = expand_legal_query(frase)

    assert EXPANSAO_DA_DENUNCIA not in expandida
    if not outra_regra:
        assert expandida == frase


def test_delta_no_dataset_e_exatamente_as_tres_perguntas_alvo() -> None:
    """Alcance medido nas 150 perguntas: +3 e nenhuma outra muda de status.

    E o teste que impede vazamento para outras categorias: qualquer pergunta
    que passe a expandir (ou deixe de expandir) fora dos tres alvos reprova.
    """
    perguntas = _perguntas_150()
    textos = {qid: str(pergunta["pergunta"]) for qid, pergunta in perguntas.items()}
    expandem = {qid for qid, texto in textos.items() if expand_legal_query(texto) != texto.strip()}

    assert len(perguntas) == 150
    assert len(EXPANDIAM_ANTES) == 43

    novas = expandem - EXPANDIAM_ANTES
    assert novas == set(ALVOS), f"passaram a expandir: {sorted(novas)}"
    perdidas = EXPANDIAM_ANTES - expandem
    assert perdidas == set(), f"deixaram de expandir: {sorted(perdidas)}"
    assert expandem == EXPANDIAM_ANTES | set(ALVOS)
    assert len(expandem) == 46

    for qid in ALVOS:
        assert perguntas[qid]["categoria"] == "acao_penal", qid
        assert perguntas[qid]["device_ids"] == ["stj-sum-542"], qid


def test_perguntas_com_denuncia_continuam_expandindo_com_o_mesmo_texto() -> None:
    """Preservacao: a regra 1 nao pode mudar de alcance nem de texto."""
    perguntas = _perguntas_150()
    assert len(JA_EXPANDIAM_POR_DENUNCIA) == 14

    puras = [qid for qid in JA_EXPANDIAM_POR_DENUNCIA if qid not in DENUNCIA_COM_OUTRA_REGRA]
    esperado = {
        qid: str(perguntas[qid]["pergunta"]).strip() + " " + EXPANSAO_DA_DENUNCIA for qid in puras
    }
    obtido = {qid: expand_legal_query(str(perguntas[qid]["pergunta"])) for qid in puras}
    assert obtido == esperado

    for qid in sorted(DENUNCIA_COM_OUTRA_REGRA):
        texto = str(perguntas[qid]["pergunta"]).strip()
        expandido = expand_legal_query(str(perguntas[qid]["pergunta"]))
        assert expandido.startswith(texto + " " + EXPANSAO_DA_DENUNCIA), qid


def test_boletim_sozinho_continua_fora_da_expansao() -> None:
    """q039 tem ouro stj-sum-542 e fica de fora por decisao do lead (RCA §8)."""
    pergunta = str(_perguntas_150()["q039"]["pergunta"])

    assert expand_legal_query(pergunta) == pergunta.strip()
