"""RED tests for the G1 prompt rule (item 1.4, §3.2).

SYSTEM_PROMPT must carry both halves of the citation-coverage rule: cite every
context device that supports a claim, and never cite one that supports nothing.
PROMPT_VERSION must be bumped so the benchmark re-run is attributable.  The
rendered-context helper is tested against the real build_user_prompt output,
because the verifier must only charge devices the model actually saw.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from src.contracts import QueryFacts, RetrievedDevice
from src.generate.prompt import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt

AGWORK_DIR = Path(__file__).resolve().parents[2] / ".agwork" / "1.4"

# Normalized (accent-free, lowercase) anchors from the approved design (§5.1).
COMPLETENESS_ANCHOR = "cite todo dispositivo do contexto"
DECORATIVE_ANCHOR = "nao sustenta nenhuma afirmacao"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    without_accents = "".join(
        char for char in decomposed if not unicodedata.combining(char)
    )
    return " ".join(without_accents.lower().split())


def _coverage_rule_block(text: str) -> str:
    lines = text.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if line.strip().startswith("11.")),
        None,
    )
    assert start is not None, "SYSTEM_PROMPT has no numbered rule 11"
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.match(r"^\d+\.", lines[index].strip()):
            end = index
            break
    return "\n".join(lines[start:end])


def _facts() -> QueryFacts:
    return QueryFacts(
        relacao="companheiro",
        tipo_violencia=["fisica", "psicologica"],
        urgencia="recente",
        data_fato=None,
        uf="SP",
    )


def _budget_devices() -> list[RetrievedDevice]:
    return [
        RetrievedDevice(
            device_id=f"lmp/art{index}",
            norm_version_id=1,
            score=0.9 - index / 100,
            source="dense",
            texto_literal="palavra " * (20 * index),
            citacao=f"Lei nº 11.340/2006, art. {index}",
            vigencia="vigente",
        )
        for index in range(1, 13)
    ]


def test_system_prompt_requires_citing_every_supporting_device() -> None:
    folded = _fold(SYSTEM_PROMPT)

    assert COMPLETENESS_ANCHOR in folded
    assert "sustenta" in folded


def test_system_prompt_forbids_decorative_citation() -> None:
    assert DECORATIVE_ANCHOR in _fold(SYSTEM_PROMPT)


def test_coverage_rule_is_two_sided_and_single() -> None:
    block = _fold(_coverage_rule_block(SYSTEM_PROMPT))

    assert COMPLETENESS_ANCHOR in block
    assert DECORATIVE_ANCHOR in block


def test_prompt_version_is_v3() -> None:
    assert PROMPT_VERSION == "v3"


def test_rendered_device_ids_matches_built_prompt() -> None:
    # Imported here, not at module scope: a missing helper must fail this one
    # test instead of turning the whole module into a collection error that
    # would hide the independent failures of tests 11-14 and 16.
    from src.generate.prompt import rendered_device_ids

    devices = _budget_devices()
    prompt = build_user_prompt(
        pergunta="Quais prazos se aplicam ao afastamento do agressor?",
        fatos=_facts(),
        subperguntas=[],
        devices=devices,
        max_devices=10,
        max_context_tokens=1200,
    )

    prompt_ids = re.findall(r'<documento id="([^"]+)"', prompt)
    rendered = rendered_device_ids(
        devices,
        max_devices=10,
        max_context_tokens=1200,
    )

    assert prompt_ids
    assert prompt_ids == rendered


def test_system_prompt_evidence_written_under_agwork() -> None:
    AGWORK_DIR.mkdir(parents=True, exist_ok=True)
    path = AGWORK_DIR / f"system_prompt_{PROMPT_VERSION}.txt"
    path.write_text(SYSTEM_PROMPT, encoding="utf-8")
    written = path.read_text(encoding="utf-8")

    folded = _fold(written)
    assert COMPLETENESS_ANCHOR in folded
    assert DECORATIVE_ANCHOR in folded

# ---------------------------------------------------------------------------
# 1.4b (achado 1 do avaliador do 1.4): the rendered-context helper must know
# the REAL framing.
#
# The helper used to estimate the header with an empty question and empty
# facts, so it under-counted the framing tokens and kept devices that the real
# build_user_prompt had already trimmed for the token budget.  verify() then
# charged a citation for a device the model never saw: a false coverage gap
# that asks for an impossible regeneration (the evaluator measured ~100 s and
# feedback the model cannot satisfy).
#
# The contract pinned here is behavioural: for the same (pergunta, fatos,
# subperguntas, devices, max_devices, max_context_tokens), the ids the module
# reports for the rendered context must equal, exactly and in order, the ids of
# the <documento id="..."> tags in build_user_prompt.  The implementer chooses
# how to expose them; two shapes are accepted by _ids_from_module():
#   (a) rendered_device_ids(devices, pergunta=..., fatos=..., subperguntas=...)
#   (b) rendered_device_ids_for_prompt(pergunta, fatos, subperguntas, devices, ...)
# ---------------------------------------------------------------------------

FRAMING_DIR = Path(__file__).resolve().parents[2] / ".agwork" / "1.4b"

# The evaluator's counterexample (probes.py, probe 4b): a 480-character
# question is accepted by the UI and costs the header real tokens.
LONG_QUESTION = "prazo " * 80

# Ten subquestions are enough to push the sixth device out of the budget on
# their own (measured); the helper must account for them too.
SUB_QUESTIONS = [
    f"Subpergunta {index}: quais prazos e medidas protetivas de urgência se "
    "aplicam ao meu caso concreto?"
    for index in range(1, 11)
]


def _framing_facts() -> QueryFacts:
    # Same facts the evaluator probe fills in, so the header is not empty.
    return QueryFacts(
        relacao="companheiro",
        tipo_violencia=["fisica"],
        urgencia="recente",
        data_fato=None,
        uf="SP",
    )


def _long_devices(count: int = 6, words: int = 440) -> list[RetrievedDevice]:
    return [
        RetrievedDevice(
            device_id=f"lmp/art{index}",
            norm_version_id=1,
            score=0.9,
            source="maxsim",
            texto_literal="palavra " * words,
            citacao=f"Lei nº 11.340/2006, art. {index}",
            vigencia="vigente",
            contexto="",
            fonte_url="https://www.planalto.gov.br",
        )
        for index in range(1, count + 1)
    ]


def _prompt_ids(prompt: str) -> list[str]:
    return re.findall(r'<documento id="([^"]+)"', prompt)


def _ids_from_module(
    devices: list[RetrievedDevice],
    *,
    pergunta: str,
    fatos: QueryFacts,
    subperguntas: list[str],
    max_devices: int = 10,
    max_context_tokens: int = 6000,
) -> list[str]:
    """Ask the module which ids it renders for this exact framing.

    Shape (a) is a preference, shape (b) an alternative; when neither exists the
    framing-blind helper is called on purpose, so the parity assertion fails on
    the actual defect instead of on a missing symbol.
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


def _parity_snapshot(
    name: str,
    *,
    pergunta: str,
    fatos: QueryFacts,
    subperguntas: list[str],
    devices: list[RetrievedDevice],
    max_devices: int = 10,
    max_context_tokens: int = 6000,
) -> tuple[list[str], list[str]]:
    """Return (prompt ids, module ids) and keep the observation as evidence."""

    import json

    prompt = build_user_prompt(
        pergunta,
        fatos,
        subperguntas,
        devices,
        max_devices=max_devices,
        max_context_tokens=max_context_tokens,
    )
    prompt_ids = _prompt_ids(prompt)
    module_ids = _ids_from_module(
        devices,
        pergunta=pergunta,
        fatos=fatos,
        subperguntas=subperguntas,
        max_devices=max_devices,
        max_context_tokens=max_context_tokens,
    )
    FRAMING_DIR.mkdir(parents=True, exist_ok=True)
    (FRAMING_DIR / f"{name}.json").write_text(
        json.dumps(
            {
                "pergunta": pergunta,
                "pergunta_len": len(pergunta),
                "subperguntas": list(subperguntas),
                "device_ids": [device.device_id for device in devices],
                "max_devices": max_devices,
                "max_context_tokens": max_context_tokens,
                "prompt_ids": prompt_ids,
                "module_ids": module_ids,
                "parity": prompt_ids == module_ids,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return prompt_ids, module_ids


def _parity_message(prompt_ids: list[str], module_ids: list[str]) -> str:
    return (
        "the module reports device ids that differ from the ids the real prompt "
        "renders. The rendered-context ids must be computed with the same framing "
        "(pergunta, fatos, subperguntas): either rendered_device_ids() accepts "
        "these keywords or the module exposes rendered_device_ids_for_prompt(). "
        f"prompt ids={prompt_ids} module ids={module_ids}"
    )


def test_rendered_ids_match_the_prompt_with_a_long_question_and_filled_facts() -> None:
    devices = _long_devices()

    prompt_ids, module_ids = _parity_snapshot(
        "framing_long_question",
        pergunta=LONG_QUESTION,
        fatos=_framing_facts(),
        subperguntas=[],
        devices=devices,
    )

    # Scenario precondition, as measured by the evaluator: the real header costs
    # ~120 tokens more than the empty one, so the sixth device does not fit.
    assert len(LONG_QUESTION) == 480
    assert prompt_ids == ["lmp/art1", "lmp/art2", "lmp/art3", "lmp/art4", "lmp/art5"]
    assert "lmp/art6" not in prompt_ids

    assert module_ids == prompt_ids, _parity_message(prompt_ids, module_ids)


def test_rendered_ids_match_the_prompt_when_subquestions_spend_the_budget() -> None:
    devices = _long_devices(words=420)

    # Load-bearing check: with the same question, facts and devices, the sixth
    # device only falls out when the subquestions are counted.
    without_subquestions = _prompt_ids(
        build_user_prompt(
            LONG_QUESTION,
            _framing_facts(),
            [],
            devices,
            max_context_tokens=6000,
        )
    )
    assert len(without_subquestions) == 6

    prompt_ids, module_ids = _parity_snapshot(
        "framing_subquestions",
        pergunta=LONG_QUESTION,
        fatos=_framing_facts(),
        subperguntas=SUB_QUESTIONS,
        devices=devices,
    )

    assert prompt_ids == ["lmp/art1", "lmp/art2", "lmp/art3", "lmp/art4", "lmp/art5"]

    assert module_ids == prompt_ids, _parity_message(prompt_ids, module_ids)


def test_rendered_ids_are_deterministic_for_the_same_framing() -> None:
    import json

    devices = _long_devices()
    framing = {
        "pergunta": LONG_QUESTION,
        "fatos": _framing_facts(),
        "subperguntas": [],
        "max_context_tokens": 6000,
    }

    first = _ids_from_module(devices, **framing)
    second = _ids_from_module(devices, **framing)
    # Building the prompt in between must not change what the helper reports.
    build_user_prompt(
        LONG_QUESTION,
        _framing_facts(),
        [],
        devices,
        max_context_tokens=6000,
    )
    third = _ids_from_module(devices, **framing)

    FRAMING_DIR.mkdir(parents=True, exist_ok=True)
    (FRAMING_DIR / "framing_determinism.json").write_text(
        json.dumps(
            {"first": first, "second": second, "third": third},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    assert first == second == third


def test_rendered_ids_match_the_prompt_on_the_small_budget_case() -> None:
    # Framing-aware analogue of test_rendered_device_ids_matches_built_prompt:
    # 12 devices capped at max_devices=10 with a 1200-token budget, but the
    # prompt also carries a long question.  This case already agrees today and
    # must keep agreeing after the framing is threaded through.
    prompt_ids, module_ids = _parity_snapshot(
        "framing_small_budget",
        pergunta=LONG_QUESTION,
        fatos=_framing_facts(),
        subperguntas=[],
        devices=_budget_devices(),
        max_devices=10,
        max_context_tokens=1200,
    )

    assert len(prompt_ids) == 4
    assert module_ids == prompt_ids, _parity_message(prompt_ids, module_ids)

