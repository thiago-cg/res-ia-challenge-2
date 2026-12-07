"""Citation verifier (RET-07): deterministic checks plus an optional judge.

A deterministic failure rejects the citation and asks for one regeneration; a
semantic failure from the judge does the same.  After a persistent failure the
safe action is to abstain and show only the retrieved devices.  The verifier
never accepts an invented device ID or a version that was not retrieved.

A citation coverage gap -- the answer names an article of the rendered context
without citing any device of that article family -- is a soft issue.  It is
recorded in issues but it is not a hard failure: it does not fail
deterministic_ok, does not lower ok and does not change claims_supported.
ok=True means "no hard failure" (every citation is valid and grounded, every
legal claim has a citation and the judge, when present, did not reject the
answer); a coverage gap may still appear in issues.  A gap asks for one
regeneration and never causes abstention: on the last attempt the answer is
accepted with the gap preserved as an audit trail.

The rendered context is whatever build_user_prompt put in front of the model.
Callers that built a prompt must forward its device ids as context_ids; a caller
that knows the framing but did not capture the ids may pass pergunta/fatos/
subperguntas instead.  With neither, the verifier falls back to a framing-blind
estimate and may charge a citation for a device the token budget trimmed.
"""

from __future__ import annotations

import inspect
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from src.contracts import (
    Answer,
    Citation,
    InvalidCitation,
    QueryFacts,
    RetrievedDevice,
    VerificationResult,
)
from src.generate.prompt import rendered_device_ids
from src.retrieve.expand import artigo_id
from src.retrieve.hydrate import resolve_citation

Judge = Callable[..., Any]

_QUOTE_RE = re.compile(r'"([^"]{4,})"|“([^”]{4,})”')

_ARTICLE_TOKEN_RE = re.compile(r"/art([a-z0-9-]+)$")
_SUMULA_TOKEN_RE = re.compile(r"sum-(\d+)$")
_NORMATIVE_MENTION_RE = re.compile(
    r"(?P<article>\b(?:artigos?|arts?)\.?\s*)"
    r"(?P<article_number>\d{1,5})"
    r"(?:\s*[-–—]\s*(?P<article_suffix>[a-z])(?![a-z]))?"
    r"|"
    r"(?P<sumula>\bsumulas?\b(?:\s+vinculante)?(?:\s+(?:n|numero)\.?)?\s*)"
    r"(?P<sumula_number>\d{1,4})"
)
_ARTICLE_LIST_SEP_RE = re.compile(r"(?:\s*[,;/]\s*|\s+(?:e|ou|a)\s+)(?=\d)")
_ARTICLE_LIST_NUMBER_RE = re.compile(r"(\d{1,5})(?:\s*[-–—]\s*([a-z])(?![a-z]))?")
_MAX_MENTIONS = 50


def verify(
    answer: Answer,
    retrieved: Sequence[RetrievedDevice],
    *,
    repo: Any | None = None,
    judge: Judge | None = None,
    attempt: int = 1,
    max_attempts: int = 2,
    context_ids: Sequence[str] | None = None,
    pergunta: str = "",
    fatos: QueryFacts | dict | None = None,
    subperguntas: Sequence[str] = (),
) -> VerificationResult:
    devices = list(retrieved)
    by_pair = {(item.device_id, item.norm_version_id): item for item in devices}
    devices_by_id: dict[str, list[RetrievedDevice]] = {}
    for item in devices:
        devices_by_id.setdefault(item.device_id, []).append(item)

    issues: list[str] = []
    claims_supported: list[bool] = []

    for citation in answer.citacoes:
        citation_issues = _check_citation(citation, by_pair, devices_by_id, repo)
        issues.extend(citation_issues)
        afirmacao_issue = _check_afirmacao(citation)
        if afirmacao_issue is not None:
            issues.append(afirmacao_issue)
        claims_supported.append(not citation_issues and afirmacao_issue is None)

    issues.extend(_check_quotes(answer.resposta, devices, repo))
    issues.extend(_check_claim_has_citation(answer))
    coverage_issues = _check_citation_coverage(
        answer,
        _context_devices(
            devices,
            context_ids,
            pergunta=pergunta,
            fatos=fatos,
            subperguntas=subperguntas,
        ),
    )

    semantic_issues: list[str] = []
    if judge is not None:
        semantic_issues = _run_judge(judge, answer, devices)
        if semantic_issues:
            claims_supported = [False] * len(claims_supported)

    deterministic_ok = not issues
    semantic_ok = None if judge is None else not semantic_issues
    hard_ok = deterministic_ok and semantic_ok is not False
    all_issues = _dedupe(issues + semantic_issues + coverage_issues)
    ok = hard_ok

    action: Literal["accept", "regenerate", "abstain"]
    if not hard_ok:
        action = "abstain" if attempt >= max_attempts else "regenerate"
    elif coverage_issues and attempt < max_attempts:
        action = "regenerate"
    else:
        action = "accept"

    return VerificationResult(
        ok=ok,
        deterministic_ok=deterministic_ok,
        semantic_ok=semantic_ok,
        issues=all_issues,
        action=action,
        claims_supported=claims_supported,
    )


def _check_citation(
    citation: Citation,
    by_pair: Mapping[tuple[str, int], RetrievedDevice],
    devices_by_id: Mapping[str, list[RetrievedDevice]],
    repo: Any | None,
) -> list[str]:
    issues: list[str] = []
    pair = (citation.device_id, citation.norm_version_id)
    hydrated_literal: str | None = None

    if pair not in by_pair:
        if citation.device_id in devices_by_id:
            issues.append(
                f"citation version mismatch: {citation.device_id}@{citation.norm_version_id} "
                "was not retrieved"
            )
        else:
            issues.append(f"citation device not retrieved: {citation.device_id}")
    else:
        retrieved_device = by_pair[pair]
        if retrieved_device.citacao and not _same_citation(
            retrieved_device.citacao, citation.citacao
        ):
            issues.append(
                f"citation metadata mismatch for {citation.device_id}: "
                "rendered citation does not match retrieved metadata"
            )
        if retrieved_device.texto_literal:
            hydrated_literal = retrieved_device.texto_literal

    if repo is not None:
        try:
            resolved = resolve_citation(citation.device_id, citation.norm_version_id, repo=repo)
        except InvalidCitation:
            issues.append(
                f"citation device not found: {citation.device_id}@{citation.norm_version_id}"
            )
        else:
            if not _same_citation(resolved.citacao, citation.citacao):
                issues.append(
                    f"citation metadata mismatch for {citation.device_id}: "
                    "rendered citation does not match stored metadata"
                )
            if resolved.texto:
                hydrated_literal = resolved.texto

    issues.extend(_check_citation_text(citation, hydrated_literal))
    return issues


def _check_citation_text(citation: Citation, hydrated_literal: str | None) -> list[str]:
    if not citation.texto.strip():
        return [f"citation text is empty for {citation.device_id}"]
    if hydrated_literal is None:
        return [f"citation literal unavailable for {citation.device_id}"]
    if _normalize_space(citation.texto) not in _normalize_space(hydrated_literal):
        return [f"citation text is not inside the hydrated literal for {citation.device_id}"]
    return []


def _check_quotes(
    resposta: str,
    retrieved: Sequence[RetrievedDevice],
    repo: Any | None,
) -> list[str]:
    quotes = [
        straight or curly
        for straight, curly in _QUOTE_RE.findall(resposta or "")
        if straight or curly
    ]
    if not quotes:
        return []

    literals = [_normalize_space(item.texto_literal) for item in retrieved]
    if repo is not None:
        for item in retrieved:
            row = _get_row(repo, item.device_id, item.norm_version_id)
            text = _row_field(row, "texto_literal")
            if text:
                literals.append(_normalize_space(text))

    issues: list[str] = []
    for quote in quotes:
        normalized = _normalize_space(quote)
        if not any(normalized in literal for literal in literals):
            issues.append(f'quoted text is outside the literal: "{quote}"')
    return issues


def _check_claim_has_citation(answer: Answer) -> list[str]:
    if answer.abstencao:
        return []
    if answer.resposta.strip() and not answer.citacoes:
        return ["legal claim without citation"]
    return []


def _context_devices(
    devices: Sequence[RetrievedDevice],
    context_ids: Sequence[str] | None,
    *,
    pergunta: str = "",
    fatos: QueryFacts | dict | None = None,
    subperguntas: Sequence[str] = (),
) -> list[RetrievedDevice]:
    """Devices the prompt rendered, as declared by the caller or estimated.

    context_ids is authoritative: they are the ids the caller extracted from the
    prompt it built, so they win when present.  Without them the helper replays
    the budget with the framing the caller knows; the empty defaults reproduce
    the legacy conservative estimate (it can over-charge a trimmed device, never
    under-charge).  Production call sites pass context_ids.
    """

    if context_ids is None:
        rendered = set(
            rendered_device_ids(
                devices,
                pergunta=pergunta,
                fatos=fatos,
                subperguntas=subperguntas,
            )
        )
        return [device for device in devices if device.device_id in rendered]
    wanted = set(context_ids)
    return [device for device in devices if device.device_id in wanted]


def _check_citation_coverage(
    answer: Answer,
    context: Sequence[RetrievedDevice],
) -> list[str]:
    if answer.abstencao:
        return []
    mentions = _normative_mentions(answer.resposta)
    if not mentions:
        return []

    cited = {
        token
        for citation in answer.citacoes
        if (token := _article_token(citation.device_id)) is not None
    }
    by_token: dict[str, list[str]] = {}
    for device in context:
        token = _article_token(device.device_id)
        if token is not None:
            by_token.setdefault(token, []).append(device.device_id)

    issues: list[str] = []
    for token, label in mentions:
        device_ids = by_token.get(token)
        if device_ids and token not in cited:
            also = f" (also: {', '.join(device_ids[1:3])})" if len(device_ids) > 1 else ""
            issues.append(
                f"citation coverage gap: the answer names {label} but the "
                f"retrieved device {device_ids[0]} is not cited{also}"
            )
    return issues


def _article_token(device_id: str) -> str | None:
    artigo = artigo_id(device_id)
    match = _ARTICLE_TOKEN_RE.search(artigo)
    if match is not None:
        return match.group(1)
    sumula = _SUMULA_TOKEN_RE.search(device_id)
    return f"sum-{sumula.group(1)}" if sumula is not None else None


def _normative_mentions(text: str) -> list[tuple[str, str]]:
    normalized = _normalize_normative(text)
    mentions: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _NORMATIVE_MENTION_RE.finditer(normalized):
        if len(mentions) >= _MAX_MENTIONS:
            break
        article_number = match.group("article_number")
        if article_number is not None:
            suffix = match.group("article_suffix")
            _append_mention(
                mentions,
                seen,
                _article_mention_token(article_number, suffix),
                _article_mention_label(article_number, suffix),
            )
            cursor = match.end()
            while len(mentions) < _MAX_MENTIONS:
                separator = _ARTICLE_LIST_SEP_RE.match(normalized, cursor)
                if separator is None:
                    break
                extra = _ARTICLE_LIST_NUMBER_RE.match(normalized, separator.end())
                if extra is None:
                    break
                _append_mention(
                    mentions,
                    seen,
                    _article_mention_token(extra.group(1), extra.group(2)),
                    _article_mention_label(extra.group(1), extra.group(2)),
                )
                cursor = extra.end()
        else:
            sumula_number = match.group("sumula_number")
            _append_mention(mentions, seen, f"sum-{sumula_number}", f"súmula {sumula_number}")
    return mentions


def _article_mention_token(number: str, suffix: str | None) -> str:
    return f"{number}-{suffix}" if suffix else number


def _article_mention_label(number: str, suffix: str | None) -> str:
    return f"art. {number}-{suffix.upper()}" if suffix else f"art. {number}"


def _append_mention(
    mentions: list[tuple[str, str]],
    seen: set[str],
    token: str,
    label: str,
) -> None:
    if token in seen:
        return
    seen.add(token)
    mentions.append((token, label))


def _normalize_normative(text: str) -> str:
    # Strip ordinal markers before NFKD: NFKD turns "º" into "o", which would
    # glue the number to the next token and hide list continuations ("5º e 6º").
    cleaned = (text or "").translate({ord("º"): None, ord("°"): None, ord("ª"): None})
    decomposed = unicodedata.normalize("NFKD", cleaned)
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    lowered = without_accents.lower()
    lowered = re.sub(r"(?<=\d)\.(?=\d)", "", lowered)
    return re.sub(r"\s+", " ", lowered)


def _check_afirmacao(citation: Citation) -> str | None:
    """Every citation must declare the claim it supports; never infer one."""

    if not citation.afirmacao.strip():
        return f"citation has no afirmacao for {citation.device_id}"
    return None


_JUDGE_TEXT_PARAMS = frozenset({"resposta", "text", "texto", "claim", "afirmacao", "statement"})
_JUDGE_ANSWER_PARAMS = frozenset({"answer", "resposta_obj", "answer_obj"})


def _run_judge(
    judge: Judge,
    answer: Answer,
    retrieved: list[RetrievedDevice],
) -> list[str]:
    # Inspect once and dispatch by parameter name: ``TypeError`` raised inside
    # the judge propagates, and an ambiguous shape fails before any call.
    names, varargs = _signature_shape(judge)
    if names is None:
        raise TypeError(
            "cannot inspect judge signature; declare it as judge(answer, retrieved) "
            "or judge(resposta, retrieved)"
        )
    if varargs:
        raise TypeError(
            "ambiguous judge signature: variadic judges are not supported; declare "
            "judge(answer, retrieved) or judge(resposta, retrieved)"
        )

    if not names:
        result = judge()
    elif len(names) == 1:
        if names[0] in _JUDGE_TEXT_PARAMS:
            result = judge(answer.resposta)
        elif names[0] in _JUDGE_ANSWER_PARAMS:
            result = judge(answer)
        else:
            raise _ambiguous_judge(names[0])
    elif len(names) == 2:
        if names[0] in _JUDGE_TEXT_PARAMS:
            result = judge(answer.resposta, retrieved)
        elif names[0] in _JUDGE_ANSWER_PARAMS:
            result = judge(answer, retrieved)
        else:
            raise _ambiguous_judge(names[0])
    else:
        raise TypeError(
            f"ambiguous judge signature: expected at most 2 positional arguments, got {len(names)}"
        )
    return _normalize_judge_result(result)


def _ambiguous_judge(first_parameter: str) -> TypeError:
    return TypeError(
        "ambiguous judge signature: first parameter is "
        f"{first_parameter!r}; name it 'answer' to receive the Answer object or "
        "'resposta'/'text'/'claim' to receive the response text"
    )


def _signature_shape(func: Any) -> tuple[list[str] | None, bool]:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return None, False
    names: list[str] = []
    varargs = False
    for parameter in signature.parameters.values():
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            names.append(parameter.name)
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            varargs = True
    return names, varargs


def _normalize_judge_result(result: Any) -> list[str]:
    if result is None:
        return []
    if isinstance(result, bool):
        return [] if result else ["unsupported claim"]
    if isinstance(result, str):
        verdict = result.strip().lower()
        if verdict in {"sim", "s", "yes", "true", "ok", "aprovado", "suportado"}:
            return []
        if verdict in {"nao", "não", "no", "false", "rejeitado", "insuficiente"}:
            return ["unsupported claim"]
        return [result] if result.strip() else []
    if isinstance(result, Mapping):
        issues = result.get("issues")
        normalized = [str(item) for item in issues] if isinstance(issues, Sequence) else []
        rejected = any(
            result.get(key) is False for key in ("ok", "supported", "suportado", "aprovado")
        )
        if rejected and not normalized:
            normalized = ["unsupported claim"]
        return normalized
    if isinstance(result, Sequence):
        return [str(item) for item in result if str(item).strip()]
    if getattr(result, "ok", None) is False:
        return ["unsupported claim"]
    return [str(result)]


def _get_row(repo: Any, device_id: str, norm_version_id: int) -> Any | None:
    getter = getattr(repo, "get_device_version", None)
    return getter(device_id, norm_version_id) if getter is not None else None


def _row_field(row: Any, name: str) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _normalize_space(text: str) -> str:
    return " ".join(text.split())


def _same_citation(left: str, right: str) -> bool:
    return _bare_citation(left) == _bare_citation(right)


def _bare_citation(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1].strip()
    return _normalize_space(stripped)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
