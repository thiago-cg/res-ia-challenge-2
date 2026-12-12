"""Testes do serviço de conversas com a fábrica de linhas usada pela API.

A conexão da API abre com row_factory=dict_row, então cada linha chega como
dict. O teste existe porque a leitura por índice (row[0]) passava despercebida:
só havia cobertura em teste de integração, que não roda na suíte padrão.
"""

from __future__ import annotations

import uuid
from typing import Any

from src.services.conversations import autenticar


class _DictRowCursor:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def __enter__(self) -> _DictRowCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        return None

    def fetchone(self) -> dict[str, Any] | None:
        return self._row


class _DictRowConnection:
    """Imita a conexão da API: toda linha chega como dict."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def cursor(self, **_kwargs: Any) -> _DictRowCursor:
        return _DictRowCursor(self._row)


def test_autenticar_le_o_id_de_uma_linha_dict() -> None:
    conversation_id = uuid.uuid4()
    conn = _DictRowConnection({"id": conversation_id})

    assert autenticar(conn, "token-valido") == conversation_id


def test_autenticar_devolve_none_quando_nao_ha_linha() -> None:
    conn = _DictRowConnection(None)

    assert autenticar(conn, "token-valido") is None


def test_autenticar_nao_consulta_o_banco_sem_token() -> None:
    class _Explosivo:
        def cursor(self, **_kwargs: Any) -> Any:
            raise AssertionError("nao deveria abrir cursor sem token")

    assert autenticar(_Explosivo(), None) is None
