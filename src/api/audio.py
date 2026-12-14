"""Rotas autenticadas de integração com o ZELIA Audio Studio."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from src.api.auth import token_do_cookie


def _resolver_voice_id(voices: Any, persona: str) -> str:
    """Resolve uma única voz autorizada para a persona do preset."""
    if not isinstance(voices, list):
        raise HTTPException(
            status_code=502,
            detail="O catálogo de vozes retornou um formato inválido.",
        )

    persona_normalizada = persona.strip().casefold()
    correspondencias = [
        voice
        for voice in voices
        if isinstance(voice, dict)
        and isinstance(voice.get("persona"), str)
        and voice["persona"].strip().casefold() == persona_normalizada
    ]

    if len(correspondencias) != 1:
        raise HTTPException(
            status_code=503,
            detail=f"Não há exatamente uma voz autorizada configurada para a persona '{persona}'.",
        )

    voice_id = correspondencias[0].get("voice_id")
    if not isinstance(voice_id, str) or not voice_id.strip():
        raise HTTPException(
            status_code=502,
            detail="O catálogo de vozes contém um identificador inválido.",
        )

    return voice_id


def _montar_headers_audio_studio(settings: Any) -> dict[str, str]:
    """Separa a credencial do gateway RunPod da chave da API interna."""
    api_key = settings.audio_studio_api_key
    runpod_api_key = settings.audio_studio_runpod_api_key

    if not api_key or not runpod_api_key:
        raise HTTPException(
            status_code=503,
            detail="Serviço de áudio não configurado.",
        )

    return {
        "Authorization": f"Bearer {runpod_api_key}",
        "X-Audio-Studio-Key": api_key,
    }


class GeneratePresetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset_id: str = Field(pattern=r"^(0[1-9]|1[0-6])$")
    variables: dict[str, str] = Field(default_factory=dict)


def criar_router_audio(
    *,
    conectar: Callable[[], AbstractContextManager[Any]],
    settings: Any,
) -> APIRouter:
    from src.services.conversations import autenticar, obter

    router = APIRouter()

    def autorizar(request: Request, conversation_id: uuid.UUID) -> None:
        token = token_do_cookie(
            request,
            status_code=401,
            detail="Sessão inválida ou expirada.",
        )

        with conectar() as conn:
            autenticada = autenticar(conn, token)

            if autenticada is None:
                raise HTTPException(
                    status_code=401,
                    detail="Sessão inválida ou expirada.",
                )

            if autenticada != conversation_id or obter(conn, autenticada) is None:
                raise HTTPException(
                    status_code=404,
                    detail="Conversa não encontrada.",
                )

    def audio_studio_config() -> tuple[str, dict[str, str], float]:
        base_url = settings.audio_studio_url.rstrip("/")
        timeout = settings.audio_studio_timeout

        if not base_url:
            raise HTTPException(
                status_code=503,
                detail="Serviço de áudio não configurado.",
            )

        return base_url, _montar_headers_audio_studio(settings), timeout

    def requisitar_audio_studio(
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        base_url, headers, timeout = audio_studio_config()

        try:
            with httpx.Client(timeout=timeout) as client:
                resposta = client.request(
                    method,
                    f"{base_url}{path}",
                    headers=headers,
                    json=json,
                )
                resposta.raise_for_status()
                return resposta

        except httpx.TimeoutException:
            raise HTTPException(
                status_code=504,
                detail="O serviço de áudio demorou para responder.",
            ) from None

        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code

            if status in (404, 422):
                raise HTTPException(
                    status_code=status,
                    detail="Não foi possível processar o preset solicitado.",
                ) from None

            raise HTTPException(
                status_code=502,
                detail="O serviço de áudio retornou um erro.",
            ) from None

        except httpx.RequestError:
            raise HTTPException(
                status_code=502,
                detail="Não foi possível conectar ao serviço de áudio.",
            ) from None

    @router.get("/conversations/{conversation_id}/audio/presets")
    def listar_presets(
        conversation_id: uuid.UUID,
        request: Request,
    ) -> dict[str, Any]:
        autorizar(request, conversation_id)

        resposta = requisitar_audio_studio("GET", "/api/presets")

        try:
            catalogo = resposta.json()
            presets = catalogo["presets"]

            if not isinstance(presets, list):
                raise ValueError("Catálogo inválido.")

            return {
                "catalog_version": catalogo["catalog_version"],
                "presets": [
                    {
                        "id": item["id"],
                        "context": item["context"],
                        "context_label": item["context_label"],
                        "persona": item["persona"],
                        "situation": item["situation"],
                        "interaction_mode": item["interaction_mode"],
                        "variables": item["variables"],
                    }
                    for item in presets
                ],
            }

        except (ValueError, KeyError, TypeError):
            raise HTTPException(
                status_code=502,
                detail="O catálogo de áudio está inválido.",
            ) from None

    @router.post("/conversations/{conversation_id}/audio/generate")
    def gerar_audio(
        conversation_id: uuid.UUID,
        payload: GeneratePresetRequest,
        request: Request,
    ) -> Response:
        autorizar(request, conversation_id)

        catalogo_response = requisitar_audio_studio(
            "GET",
            "/api/presets",
        )

        try:
            presets = catalogo_response.json()["presets"]
            preset = next(item for item in presets if item["id"] == payload.preset_id)
            persona = preset["persona"]

        except (ValueError, KeyError, TypeError, StopIteration):
            raise HTTPException(
                status_code=502,
                detail="Não foi possível identificar a voz do preset.",
            ) from None

        voices_response = requisitar_audio_studio("GET", "/api/voices")
        try:
            voice_id = _resolver_voice_id(
                voices_response.json()["voices"],
                persona,
            )
        except (ValueError, KeyError, TypeError):
            raise HTTPException(
                status_code=502,
                detail="Não foi possível identificar uma voz autorizada para o preset.",
            ) from None

        resposta = requisitar_audio_studio(
            "POST",
            "/api/generate-preset",
            json={
                "voice_id": voice_id,
                "preset_id": payload.preset_id,
                "variables": payload.variables,
            },
        )

        content_type = resposta.headers.get("content-type", "")

        if "audio/wav" not in content_type and "audio/x-wav" not in content_type:
            raise HTTPException(
                status_code=502,
                detail="O serviço de áudio retornou um formato inesperado.",
            )

        return Response(
            content=resposta.content,
            media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    return router
