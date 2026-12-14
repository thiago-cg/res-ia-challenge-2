from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.api.audio import _resolver_voice_id


def test_resolve_voice_by_preset_persona() -> None:
    voices = [
        {"voice_id": "voice-bruna", "persona": "amiga"},
        {"voice_id": "voice-renan", "persona": "parceiro(a)"},
    ]

    assert _resolver_voice_id(voices, "amiga") == "voice-bruna"


def test_resolve_voice_persona_ignores_case_and_outer_whitespace() -> None:
    voices = [{"voice_id": "voice-jeff", "persona": "Familiar "}]

    assert _resolver_voice_id(voices, " familiar") == "voice-jeff"


def test_resolve_voice_rejects_missing_authorized_persona() -> None:
    with pytest.raises(HTTPException) as exc:
        _resolver_voice_id([], "amiga")

    assert exc.value.status_code == 503


def test_resolve_voice_rejects_ambiguous_persona() -> None:
    voices = [
        {"voice_id": "voice-1", "persona": "amiga"},
        {"voice_id": "voice-2", "persona": "amiga"},
    ]

    with pytest.raises(HTTPException) as exc:
        _resolver_voice_id(voices, "amiga")

    assert exc.value.status_code == 503


def test_resolve_voice_rejects_invalid_catalog_shape() -> None:
    with pytest.raises(HTTPException) as exc:
        _resolver_voice_id({"voices": []}, "amiga")

    assert exc.value.status_code == 502
