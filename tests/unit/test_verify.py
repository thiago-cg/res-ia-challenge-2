from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from src.contracts import Answer, Citation, RetrievedDevice, VerificationResult
from src.generate.schemas import parse_llm_output
from src.generate.verify import verify


class FakeRepo:
    def __init__(self, rows: dict[tuple[str, int], dict] | None = None) -> None:
        self.rows = rows or {}

    def get_device_version(self, device_id: str, norm_version_id: int) -> dict | None:
        return self.rows.get((device_id, norm_version_id))


def row(texto: str = "contato com a ofendida", citacao: str | None = None) -> dict:
    return {
        "norm_version_id": 1,
        "texto_literal": texto,
        "citacao": citacao or "Lei nº 11.340/2006, art. 22, inciso III",
        "contexto": "Art. 22",
        "vigencia_status": "vigente",
        "fonte_url": "https://www.planalto.gov.br",
    }


def retrieved(
    device_id: str = "lmp/art22",
    version: int = 1,
    texto: str = "contato com a ofendida",
) -> RetrievedDevice:
    return RetrievedDevice(
        device_id=device_id,
        norm_version_id=version,
        score=0.9,
        source="maxsim",
        texto_literal=texto,
        citacao="Lei nº 11.340/2006, art. 22, inciso III",
        vigencia="vigente",
    )


def citation(
    device_id: str = "lmp/art22",
    version: int = 1,
    citacao: str = "Lei nº 11.340/2006, art. 22, inciso III",
    texto: str = "contato com a ofendida",
    afirmacao: str | None = "A lei permite requerer medida protetiva.",
) -> Citation:
    return Citation(
        device_id=device_id,
        norm_version_id=version,
        citacao=citacao,
        texto=texto,
        contexto="Art. 22",
        vigencia="vigente",
        fonte_url="https://www.planalto.gov.br",
        afirmacao="" if afirmacao is None else afirmacao,
    )


def answer(
    resposta: str = "A lei permite requerer medida protetiva.",
    citacoes: list[Citation] | None = None,
    *,
    abstencao: bool = False,
) -> Answer:
    return Answer(
        resposta=resposta,
        citacoes=citacoes if citacoes is not None else [citation()],
        proximos_passos=["Procurar a Defensoria Pública."],
        encaminhamentos=[],
        premissas=[],
        nivel_confianca="medio",
        abstencao=abstencao,
        motivo_abstencao=None,
    )


def test_clean_answer_is_accepted() -> None:
    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is True
    assert result.deterministic_ok is True
    assert result.semantic_ok is None
    assert result.issues == []
    assert result.action == "accept"
    assert result.claims_supported == [True]


def test_unknown_citation_id_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(device_id="lmp/inventado")]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert result.deterministic_ok is False
    assert result.action == "regenerate"
    assert any("inventado" in issue for issue in result.issues)


def test_citation_not_in_retrieved_set_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(device_id="lmp/art24")]),
        [retrieved()],
        repo=FakeRepo(
            {
                ("lmp/art22", 1): row(),
                ("lmp/art24", 1): row(texto="outro texto"),
            }
        ),
    )

    assert result.ok is False
    assert any("not retrieved" in issue for issue in result.issues)


def test_version_mismatch_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(version=2)]),
        [retrieved()],
        repo=FakeRepo(
            {
                ("lmp/art22", 1): row(),
                ("lmp/art22", 2): row(texto="texto da versão 2"),
            }
        ),
    )

    assert result.ok is False
    assert any("version" in issue for issue in result.issues)


def test_citation_metadata_mismatch_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(citacao="Lei nº 11.340/2006, art. 99")]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert any("metadata" in issue for issue in result.issues)


def test_quoted_text_outside_literal_is_rejected() -> None:
    result = verify(
        answer(resposta='A lei diz que "o agressor será preso em 24 horas" sempre.'),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert any("quoted" in issue for issue in result.issues)


def test_quote_inside_literal_is_accepted() -> None:
    result = verify(
        answer(resposta='O texto fala em "contato com a ofendida".'),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is True


def test_legal_claim_without_citation_is_rejected() -> None:
    result = verify(
        answer(resposta="A lei garante medida protetiva em todos os casos.", citacoes=[]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert any("citation" in issue for issue in result.issues)


def test_abstention_without_citation_is_accepted() -> None:
    result = verify(
        answer(resposta="Não há base suficiente.", citacoes=[], abstencao=True),
        [],
    )

    assert result.ok is True


def test_judge_unsupported_claim_triggers_regenerate() -> None:
    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=lambda answer, retrieved: ["claim not supported by device"],
    )

    assert result.ok is False
    assert result.deterministic_ok is True
    assert result.semantic_ok is False
    assert result.action == "regenerate"


def test_persistent_failure_leads_to_abstain() -> None:
    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=lambda answer, retrieved: ["promise of result"],
        attempt=2,
    )

    assert result.ok is False
    assert result.action == "abstain"


def test_judge_boolean_result_is_supported() -> None:
    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=lambda answer, retrieved: True,
    )

    assert result.ok is True
    assert result.semantic_ok is True


def test_fabricated_citation_text_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(texto="texto inventado")]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert any("not inside the hydrated literal" in issue for issue in result.issues)
    assert result.claims_supported == [False]


def test_citation_without_afirmacao_is_rejected() -> None:
    result = verify(
        answer(citacoes=[citation(afirmacao=None)]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is False
    assert any("afirmacao" in issue for issue in result.issues)
    assert result.claims_supported == [False]


def test_semantic_judge_failure_marks_claims_unsupported() -> None:
    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=lambda answer, retrieved: False,
    )

    assert result.ok is False
    assert result.semantic_ok is False
    assert result.claims_supported == [False]


def test_citation_text_matches_literal_after_whitespace_normalization() -> None:
    result = verify(
        answer(citacoes=[citation(texto="  contato   com a ofendida  ")]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is True


def test_judge_body_type_error_propagates_without_retry() -> None:
    calls: list[int] = []

    def judge(answer: Answer, retrieved: list[RetrievedDevice]) -> list[str]:
        calls.append(1)
        raise TypeError("boom inside judge")

    with pytest.raises(TypeError, match="boom inside judge"):
        verify(
            answer(),
            [retrieved()],
            repo=FakeRepo({("lmp/art22", 1): row()}),
            judge=judge,
        )

    assert calls == [1]


def test_bracketed_citation_matches_hydrated_metadata() -> None:
    bracketed = "[Lei nº 11.340/2006, art. 22, inciso III]"
    result = verify(
        answer(citacoes=[citation(citacao=bracketed)]),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
    )

    assert result.ok is True


def test_judge_with_text_signature_receives_response_string() -> None:
    seen: dict[str, object] = {}

    def judge(resposta: str, retrieved: list[RetrievedDevice]) -> list[str]:
        seen["resposta"] = resposta
        return []

    result = verify(
        answer(resposta="A lei permite requerer medida protetiva."),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=judge,
    )

    assert result.ok is True
    assert seen["resposta"] == "A lei permite requerer medida protetiva."


def test_judge_with_answer_signature_receives_answer_object() -> None:
    seen: dict[str, object] = {}

    def judge(answer: Answer, retrieved: list[RetrievedDevice]) -> list[str]:
        seen["answer"] = answer
        return []

    result = verify(
        answer(),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=judge,
    )

    assert result.ok is True
    assert isinstance(seen["answer"], Answer)


def test_judge_with_one_text_parameter_receives_response_string() -> None:
    seen: dict[str, object] = {}

    def judge(resposta: str) -> list[str]:
        seen["resposta"] = resposta
        return []

    result = verify(
        answer(resposta="Texto da resposta."),
        [retrieved()],
        repo=FakeRepo({("lmp/art22", 1): row()}),
        judge=judge,
    )

    assert result.ok is True
    assert seen["resposta"] == "Texto da resposta."


def test_ambiguous_judge_signature_raises_before_calling() -> None:
    calls: list[int] = []

    def judge(thing: object, retrieved: list[RetrievedDevice]) -> list[str]:
        calls.append(1)
        return []

    with pytest.raises(TypeError, match="ambiguous judge signature"):
        verify(
            answer(),
            [retrieved()],
            repo=FakeRepo({("lmp/art22", 1): row()}),
            judge=judge,
        )

    assert calls == []

# ---------------------------------------------------------------------------
# G1 (citação completa): citation coverage gap
#
# Fixtures are written and read back under .agwork/1.4/ (never tmp_path: the
# host ACL denies listdir on pytest's temp dirs).  The LLM output goes through
# the real parse_llm_output and the Answer is mounted the way _render_answer
# mounts it (citation metadata comes from the retrieved row), so the
# deterministic checks run exactly as in production.
# ---------------------------------------------------------------------------

AGWORK_DIR = Path(__file__).resolve().parents[2] / ".agwork" / "1.4"


@dataclass(frozen=True)
class CoverageCase:
    answer: Answer
    devices: list[RetrievedDevice]
    expect: dict


def _write_case(name: str, payload: dict) -> dict:
    AGWORK_DIR.mkdir(parents=True, exist_ok=True)
    path = AGWORK_DIR / f"{name}.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _citation_for(device: RetrievedDevice, afirmacao: str) -> Citation:
    assert device.vigencia is not None
    return Citation(
        device_id=device.device_id,
        norm_version_id=device.norm_version_id,
        citacao=device.citacao,
        texto=device.texto_literal,
        contexto=device.contexto or "",
        vigencia=device.vigencia,
        fonte_url=device.fonte_url or "",
        afirmacao=afirmacao,
    )


def _coverage_case(name: str, payload: dict) -> CoverageCase:
    case = _write_case(name, payload)
    devices = [
        RetrievedDevice(
            device_id=item["id"],
            norm_version_id=1,
            score=0.9,
            source="maxsim",
            texto_literal=item["texto_literal"],
            citacao=item["citacao"],
            vigencia=item["vigencia"],
            contexto=item.get("contexto", ""),
            fonte_url="https://www.planalto.gov.br",
        )
        for item in case["context"]
    ]
    by_id = {device.device_id: device for device in devices}
    output = parse_llm_output(
        json.dumps(case["llm_output"], ensure_ascii=False),
        allowed_ids=set(by_id),
    )
    answer = Answer(
        resposta=output.resposta,
        citacoes=[
            _citation_for(by_id[cited.device_id], cited.afirmacao)
            for cited in output.citacoes
        ],
        proximos_passos=list(output.proximos_passos),
        encaminhamentos=[dict(item) for item in output.encaminhamentos],
        premissas=list(output.premissas),
        nivel_confianca=output.nivel_confianca,
        abstencao=output.abstencao,
        motivo_abstencao=output.motivo_abstencao,
    )
    return CoverageCase(answer=answer, devices=devices, expect=case["expect"])


def _gap_issues(result: VerificationResult) -> list[str]:
    return [issue for issue in result.issues if issue.startswith("citation coverage gap:")]


_LMP_ART16_A = {
    "id": "lmp/art16-a",
    "citacao": "Lei nº 11.340/2006, art. 16-A",
    "texto_literal": (
        "O juiz poderá determinar o afastamento do agressor do lar pelo prazo "
        "de doze meses."
    ),
    "vigencia": "vigente",
}

_CPP_ART38_PAR2 = {
    "id": "cpp/art38/par2",
    "citacao": "Código de Processo Penal, art. 38, § 2º",
    "texto_literal": (
        "O prazo para a prática do ato processual será contado na forma deste "
        "parágrafo."
    ),
    "vigencia": "vigente",
}

_CP_ART103_PAR_UNICO = {
    "id": "cp/art103/par-unico",
    "citacao": "Código Penal, art. 103, parágrafo único",
    "texto_literal": (
        "O prazo da prescrição é reduzido quando o agente é menor de vinte e "
        "um anos."
    ),
    "vigencia": "vigente",
}

# Tests 1-4: the answer names "art. 16-A" and "art. 38" but cites only the
# first device; cpp/art38/par2 is in the rendered context and is not cited.
GAP_PRAZO = {
    "context": [_LMP_ART16_A, _CPP_ART38_PAR2, _CP_ART103_PAR_UNICO],
    "llm_output": {
        "resposta": (
            "O afastamento do agressor do lar pode ser determinado pelo prazo de "
            "doze meses, conforme o art. 16-A. O art. 38 fixa o prazo processual "
            "aplicável."
        ),
        "citacoes": [
            {
                "device_id": "lmp/art16-a",
                "afirmacao": (
                    "O afastamento do agressor do lar pode ser determinado pelo "
                    "prazo de doze meses."
                ),
            }
        ],
        "proximos_passos": ["Procurar a Defensoria Pública."],
        "nivel_confianca": "medio",
    },
    "expect": {"gap_devices": ["cpp/art38/par2"]},
}

# Test 5: same context, every named device is cited.
ALL_NAMED_CITED = {
    "context": [_LMP_ART16_A, _CPP_ART38_PAR2, _CP_ART103_PAR_UNICO],
    "llm_output": {
        "resposta": "O art. 16-A e o art. 38 fixam os prazos aplicáveis ao caso.",
        "citacoes": [
            {
                "device_id": "lmp/art16-a",
                "afirmacao": "O art. 16-A fixa o prazo do afastamento.",
            },
            {
                "device_id": "cpp/art38/par2",
                "afirmacao": "O art. 38 fixa o prazo processual aplicável.",
            },
        ],
        "nivel_confianca": "medio",
    },
    "expect": {"gap_devices": []},
}

# Test 6: an abstention may mention a device without citing it.
ABSTENTION_MENTION = {
    "context": [_CPP_ART38_PAR2],
    "llm_output": {
        "resposta": "Não há base suficiente no contexto para responder sobre o art. 38.",
        "citacoes": [],
        "abstencao": True,
        "motivo_abstencao": "contexto_insuficiente",
        "nivel_confianca": "baixo",
    },
    "expect": {"gap_devices": []},
}

# Test 7: naming a norm without an article number is not a device mention.
BARE_NORM_MENTION = {
    "context": [_LMP_ART16_A, _CP_ART103_PAR_UNICO],
    "llm_output": {
        "resposta": (
            "A Lei Maria da Penha e o Código Penal protegem a mulher em situação "
            "de violência doméstica."
        ),
        "citacoes": [
            {
                "device_id": "lmp/art16-a",
                "afirmacao": (
                    "A Lei Maria da Penha protege a mulher em situação de "
                    "violência doméstica."
                ),
            }
        ],
        "nivel_confianca": "medio",
    },
    "expect": {"gap_devices": []},
}

# Test 8: citing any device of the article family satisfies "art. 22".
ARTICLE_FAMILY_CITED = {
    "context": [
        {
            "id": "lmp/art22",
            "citacao": "Lei nº 11.340/2006, art. 22",
            "texto_literal": (
                "Constituem medidas protetivas de urgência as previstas nos "
                "incisos deste artigo."
            ),
            "vigencia": "vigente",
        },
        {
            "id": "lmp/art22/cpt/inc3",
            "citacao": "Lei nº 11.340/2006, art. 22, inciso III",
            "texto_literal": (
                "Proibir o agressor de entrar em contato com a ofendida por "
                "qualquer meio."
            ),
            "vigencia": "vigente",
        },
    ],
    "llm_output": {
        "resposta": "O art. 22, inciso III, prevê a proibição de contato com a ofendida.",
        "citacoes": [
            {
                "device_id": "lmp/art22/cpt/inc3",
                "afirmacao": (
                    "O art. 22, inciso III, prevê a proibição de contato com a "
                    "ofendida."
                ),
            }
        ],
        "nivel_confianca": "alto",
    },
    "expect": {"gap_devices": []},
}

# Test 9: the same article number in two norms is satisfied by one citation.
SAME_NUMBER_TWO_NORMS = {
    "context": [
        {
            "id": "cp/art22",
            "citacao": "Código Penal, art. 22",
            "texto_literal": "O art. 22 do Código Penal trata do concurso de pessoas.",
            "vigencia": "vigente",
        },
        {
            "id": "lmp/art22",
            "citacao": "Lei nº 11.340/2006, art. 22",
            "texto_literal": (
                "Constituem medidas protetivas de urgência as previstas nos "
                "incisos deste artigo."
            ),
            "vigencia": "vigente",
        },
    ],
    "llm_output": {
        "resposta": "O art. 22 prevê medidas protetivas de urgência para a ofendida.",
        "citacoes": [
            {
                "device_id": "lmp/art22",
                "afirmacao": "O art. 22 prevê medidas protetivas de urgência.",
            }
        ],
        "nivel_confianca": "medio",
    },
    "expect": {"gap_devices": []},
}

# Test 10: the 11th device is cut by build_user_prompt (max_devices=10), so a
# response that names it must never be charged as a coverage gap.
TRIMMED_BY_CONTEXT_BUDGET = {
    "context": [
        {
            "id": f"lmp/art{index}",
            "citacao": f"Lei nº 11.340/2006, art. {index}",
            "texto_literal": f"Texto curto do art. {index} sobre o prazo aplicável.",
            "vigencia": "vigente",
        }
        for index in range(1, 12)
    ],
    "llm_output": {
        "resposta": "O art. 11 fixa o prazo de doze meses para a medida.",
        "citacoes": [
            {
                "device_id": "lmp/art1",
                "afirmacao": "O art. 1 disciplina a aplicação da lei.",
            }
        ],
        "nivel_confianca": "medio",
    },
    "expect": {"gap_devices": []},
}


def test_named_device_without_citation_is_reported_as_coverage_gap() -> None:
    case = _coverage_case("gap_prazo", GAP_PRAZO)

    result = verify(case.answer, case.devices)

    gaps = _gap_issues(result)
    assert gaps, "verify() accepted a response that names a device without citing it"
    for device_id in case.expect["gap_devices"]:
        assert any(device_id in issue for issue in gaps)
    assert not any("lmp/art16-a" in issue for issue in gaps)


def test_coverage_gap_triggers_regeneration_on_first_attempt() -> None:
    case = _coverage_case("gap_prazo", GAP_PRAZO)

    result = verify(case.answer, case.devices, attempt=1, max_attempts=2)

    assert result.action == "regenerate"
    assert result.ok is True
    assert result.deterministic_ok is True
    assert _gap_issues(result)


def test_coverage_gap_on_last_attempt_accepts_instead_of_abstaining() -> None:
    case = _coverage_case("gap_prazo", GAP_PRAZO)

    result = verify(case.answer, case.devices, attempt=2, max_attempts=2)

    assert result.action == "accept"
    assert result.ok is True
    assert _gap_issues(result), "the coverage gap must stay in issues as an audit trail"


def test_coverage_gap_issue_is_actionable_feedback() -> None:
    case = _coverage_case("gap_prazo", GAP_PRAZO)

    result = verify(case.answer, case.devices)

    gaps = _gap_issues(result)
    assert gaps, "no citation coverage gap was reported"
    issue = gaps[0]
    assert "cpp/art38/par2" in issue
    assert "art. 38" in issue.lower()


def test_every_named_device_cited_is_accepted() -> None:
    case = _coverage_case("all_named_cited", ALL_NAMED_CITED)

    result = verify(case.answer, case.devices)

    assert result.issues == []
    assert result.action == "accept"


def test_abstention_is_never_penalized_for_coverage() -> None:
    case = _coverage_case("abstention_mention", ABSTENTION_MENTION)

    result = verify(case.answer, case.devices)

    assert result.ok is True
    assert result.action == "accept"
    assert _gap_issues(result) == []


def test_bare_norm_mention_is_not_a_coverage_gap() -> None:
    case = _coverage_case("bare_norm_mention", BARE_NORM_MENTION)

    result = verify(case.answer, case.devices)

    assert _gap_issues(result) == []
    assert result.action == "accept"


def test_article_family_citation_satisfies_child_mention() -> None:
    case = _coverage_case("article_family_cited", ARTICLE_FAMILY_CITED)

    result = verify(case.answer, case.devices)

    assert _gap_issues(result) == []
    assert result.action == "accept"


def test_same_article_number_in_two_norms_is_satisfied_by_one_citation() -> None:
    case = _coverage_case("same_number_two_norms", SAME_NUMBER_TWO_NORMS)

    result = verify(case.answer, case.devices)

    assert _gap_issues(result) == []
    assert result.action == "accept"


def test_device_trimmed_from_context_never_triggers_gap() -> None:
    case = _coverage_case("trimmed_by_context_budget", TRIMMED_BY_CONTEXT_BUDGET)

    result = verify(case.answer, case.devices)

    assert _gap_issues(result) == []
    assert result.action == "accept"

# ---------------------------------------------------------------------------
# 1.4b (achado 1 do avaliador do 1.4): no false coverage gap for a device the
# real prompt trimmed by the token budget.
#
# Production builds the prompt once and must hand verify() the ids that prompt
# actually rendered.  The evaluator's counterexample: a 480-character question,
# filled facts, six 440-word devices and the default 6000-token budget make the
# real prompt keep five devices.  A response that names "art. 6" (a device the
# model never saw) must not be charged, otherwise verify() asks for an
# impossible regeneration.
# ---------------------------------------------------------------------------

FRAMING_DIR = Path(__file__).resolve().parents[2] / ".agwork" / "1.4b"
LONG_QUESTION = "prazo " * 80


def _prompt_ids(prompt: str) -> list[str]:
    import re

    return re.findall(r'<documento id="([^"]+)"', prompt)


def _ids_from_module(
    devices: list[RetrievedDevice],
    *,
    pergunta: str,
    fatos: object,
    subperguntas: list[str],
    max_devices: int = 10,
    max_context_tokens: int = 6000,
) -> list[str]:
    """Ids the module itself renders for this framing (wiring source).

    Keep in sync with tests/unit/test_prompt_grounding.py::_ids_from_module:
    shape (a) is framing keywords on rendered_device_ids, shape (b) is
    rendered_device_ids_for_prompt().  Neither present means the framing-blind
    helper is used, which is exactly the defect this test reproduces.
    """

    import inspect

    from src.generate import prompt as prompt_module

    helper = prompt_module.rendered_device_ids
    parameters = inspect.signature(helper).parameters
    accepts_framing = (
        {"pergunta", "fatos", "subperguntas"} <= set(parameters)
        or any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())
    )
    if accepts_framing:
        return helper(
            devices,
            pergunta=pergunta,
            fatos=fatos,
            subperguntas=subperguntas,
            max_devices=max_devices,
            max_context_tokens=max_context_tokens,
        )

    dedicated = getattr(prompt_module, "rendered_device_ids_for_prompt", None)
    if callable(dedicated):
        return dedicated(
            pergunta,
            fatos,
            subperguntas,
            devices,
            max_devices=max_devices,
            max_context_tokens=max_context_tokens,
        )

    return helper(devices, max_devices=max_devices, max_context_tokens=max_context_tokens)


def test_budget_trimmed_device_is_not_charged_when_ids_come_from_the_prompt() -> None:
    from src.contracts import QueryFacts
    from src.generate.prompt import build_user_prompt

    facts = QueryFacts(
        relacao="companheiro",
        tipo_violencia=["fisica"],
        urgencia="recente",
        data_fato=None,
        uf="SP",
    )
    devices = [
        RetrievedDevice(
            device_id=f"lmp/art{index}",
            norm_version_id=1,
            score=0.9,
            source="maxsim",
            texto_literal="palavra " * 440,
            citacao=f"Lei nº 11.340/2006, art. {index}",
            vigencia="vigente",
            contexto="",
            fonte_url="https://www.planalto.gov.br",
        )
        for index in range(1, 7)
    ]

    prompt = build_user_prompt(
        LONG_QUESTION,
        facts,
        [],
        devices,
        max_context_tokens=6000,
    )
    prompt_ids = _prompt_ids(prompt)
    assert len(LONG_QUESTION) == 480
    assert prompt_ids == ["lmp/art1", "lmp/art2", "lmp/art3", "lmp/art4", "lmp/art5"]
    assert "lmp/art6" not in prompt_ids

    # The ids production forwards to verify() come from the module helper.
    context_ids = _ids_from_module(
        devices,
        pergunta=LONG_QUESTION,
        fatos=facts,
        subperguntas=[],
    )

    drafted = answer(
        resposta="O art. 6 fixa o prazo de doze meses para a medida.",
        citacoes=[_citation_for(devices[0], "O art. 1 disciplina a aplicação da lei.")],
    )

    result = verify(drafted, devices, context_ids=context_ids)
    gaps = _gap_issues(result)

    FRAMING_DIR.mkdir(parents=True, exist_ok=True)
    (FRAMING_DIR / "false_gap.json").write_text(
        json.dumps(
            {
                "pergunta": LONG_QUESTION,
                "prompt_ids": prompt_ids,
                "context_ids": context_ids,
                "gaps": gaps,
                "action": result.action,
                "issues": list(result.issues),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    assert gaps == [], (
        "verify() charged a citation for a device the real prompt never rendered: "
        f"{gaps}; context_ids={context_ids} prompt_ids={prompt_ids}"
    )
    assert context_ids == prompt_ids
    assert result.action == "accept"

    # Sanity: given the ids the prompt really rendered, the verifier is right.
    direct = verify(drafted, devices, context_ids=prompt_ids)
    assert _gap_issues(direct) == []
    assert direct.action == "accept"
