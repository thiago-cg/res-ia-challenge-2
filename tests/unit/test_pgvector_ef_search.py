"""E5.1c: a profundidade pedida precisa chegar ao HNSW do pgvector.

O pgvector para a varredura HNSW em `hnsw.ef_search` (default 40) e devolve menos linhas do
que o `LIMIT` pede â€” medido: `dense_search(limit=200)` devolvia 37,6 em mÃ©dia.  A profundidade
200 de produÃ§Ã£o sÃ³ vale se o Ã­ndice procurar o suficiente.
"""

from __future__ import annotations

from src.index.pgvector import dense_search


class FakeCursor:
    def __init__(self) -> None:
        self.executions: list[tuple[str, object]] = []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        self.executions.append((sql, params))

    def fetchall(self) -> list[object]:
        return []


class FakeConnection:
    def __init__(self) -> None:
        self.cursor_obj = FakeCursor()

    def cursor(self) -> FakeCursor:
        return self.cursor_obj


def ef_search_configurado(conn: FakeConnection) -> tuple[str, object]:
    sql, params = conn.cursor_obj.executions[0]
    assert "set_config('hnsw.ef_search'" in " ".join(sql.split())
    return sql, params


def test_dense_search_levanta_ef_search_para_o_limite_pedido() -> None:
    conn = FakeConnection()

    dense_search(conn, [0.5, 0.25], limit=200)

    _, params = ef_search_configurado(conn)
    assert params == ("200",)


def test_dense_search_nunca_baixa_o_default_de_40() -> None:
    conn = FakeConnection()

    dense_search(conn, [0.5, 0.25], limit=10)

    _, params = ef_search_configurado(conn)
    assert params == ("40",)


def test_dense_search_respeita_o_teto_do_guc() -> None:
    conn = FakeConnection()

    dense_search(conn, [0.5, 0.25], limit=5000)

    _, params = ef_search_configurado(conn)
    assert params == ("1000",)


def test_dense_search_continua_devolvendo_as_linhas() -> None:
    class Cursor(FakeCursor):
        def fetchall(self) -> list[object]:
            return [("lmp/art22", 42, 0.87)]

    class Conn(FakeConnection):
        def __init__(self) -> None:
            self.cursor_obj = Cursor()

    hits = dense_search(Conn(), [0.5, 0.25], limit=200)

    assert [hit.device_id for hit in hits] == ["lmp/art22"]

