from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.contracts import IndexReport
from src.index import run
from src.index.chunk import Chunk, build_chunks
from src.index.qdrant import (
    ALIAS_NAME,
    DENSE_ALIAS,
    DENSE_COLLECTION_PHYSICAL_NAME,
    DENSE_VECTOR,
    point_id,
)
from tests.fixtures.chunk_seed import lmp_art22_devices, lmp_art22_versions


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        if self.conn.fail:
            raise RuntimeError("db unavailable")
        self.conn.executions.append((sql, params))

    def fetchall(self) -> list[tuple]:
        return self.conn.rows

    def fetchone(self) -> tuple | None:
        if self.conn.fail:
            raise RuntimeError("db unavailable")
        return self.conn.typmod_row


class FakeConnection:
    def __init__(
        self,
        rows: list[tuple] | None = None,
        *,
        fail: bool = False,
        commit_fail: bool = False,
        typmod_row: tuple | None = None,
    ) -> None:
        self.rows = rows or []
        self.fail = fail
        self.commit_fail = commit_fail
        # Row returned by the embedding-dimension preflight (pg_attribute).
        self.typmod_row = typmod_row
        self.executions: list[tuple[str, object]] = []
        self.committed = False
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        if self.commit_fail:
            raise RuntimeError("commit rolled back")
        self.committed = True

    def close(self) -> None:
        self.closed = True


class FakeEncoder:
    model_name = "fake-encoder"
    revision = "rev-1"

    def __init__(self, *, fail: bool = False, dimension: int = 1024) -> None:
        self.fail = fail
        self.dimension = dimension
        self.calls: list[list[str]] = []

    def encode_documents(self, texts):
        if self.fail:
            raise RuntimeError("encoder exploded")
        self.calls.append(list(texts))
        return [[float(index)] * 4 for index, _ in enumerate(texts)]

    def encode_multivectors(self, text: str):
        if self.fail:
            raise RuntimeError("encoder exploded")
        self.calls.append([text])
        return [[float(index)] * 128 for index in range(2)]

    def encode_query(self, text):
        return [1.0, 0.0, 0.0, 0.0]


class DenseOnlyEncoder:
    model_name = "dense-only"
    revision = "rev-1"

    def encode_documents(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def encode_query(self, text):
        return [1.0, 0.0]


class FakeClient:
    def __init__(self, *, fail_exists: bool = False) -> None:
        self.fail_exists = fail_exists
        self.collections: set[str] = set()
        self.created: list[dict] = []
        self.payload_indexes: list[dict] = []
        self.aliases: list[SimpleNamespace] = []
        self.upserts: list[dict] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def collection_exists(self, name: str) -> bool:
        if self.fail_exists:
            raise RuntimeError("qdrant unavailable")
        return name in self.collections

    def create_collection(self, **kwargs) -> None:
        self.created.append(kwargs)
        self.collections.add(kwargs["collection_name"])

    def create_payload_index(self, collection_name, field_name, field_schema) -> None:
        self.payload_indexes.append(
            {
                "collection_name": collection_name,
                "field_name": field_name,
                "field_schema": field_schema,
            }
        )

    def get_aliases(self):
        return SimpleNamespace(aliases=self.aliases)

    def update_collection_aliases(self, change_aliases_operations):
        for operation in change_aliases_operations:
            if operation.create_alias is not None:
                create = operation.create_alias
                self.aliases = [
                    alias for alias in self.aliases if alias.alias_name != create.alias_name
                ]
                self.aliases.append(
                    SimpleNamespace(
                        alias_name=create.alias_name,
                        collection_name=create.collection_name,
                    )
                )

    def upsert(self, collection_name, points, wait=True):
        self.upserts.append({"collection_name": collection_name, "points": list(points)})


def chunks():
    return build_chunks(lmp_art22_devices(), lmp_art22_versions()).chunks


COPY_EMBEDDING = "[0.1,0.2,0.3,0.4]"
COPY_MODEL = "qwen/qwen3-embedding-8b"
COPY_REVISION = "openrouter:qwen/qwen3-embedding-8b"
COPY_TEXT_HASH = "f" * 64


def copy_row(chunk: Chunk, *, embedding: str | None = COPY_EMBEDDING) -> tuple:
    """One row of the qdrant-copy SQL: the 17 chunk columns plus 4 stored ones."""
    return (
        chunk.device_id,
        chunk.parent_id,
        chunk.norm_version_id,
        chunk.norm_id,
        chunk.artigo_id,
        chunk.tipo,
        chunk.rotulo,
        chunk.caminho,
        chunk.texto_literal,
        chunk.contexto,
        chunk.citacao,
        chunk.vigencia_status,
        chunk.vigencia_inicio,
        chunk.vigencia_fim,
        chunk.search_text,
        chunk.qdrant_point_id,
        chunk.content_hash,
        embedding,
        COPY_MODEL,
        COPY_REVISION,
        COPY_TEXT_HASH,
    )


def test_index_fallback_embeds_and_updates_each_version() -> None:
    conn = FakeConnection()
    encoder = FakeEncoder()

    report = run.index_fallback(chunks(), conn=conn, encoder=encoder)

    assert report.path == "fallback"
    assert report.indexed == len(chunks())
    assert report.skipped == 0
    assert report.errors == []
    assert report.model == "fake-encoder"
    assert report.model_revision == "rev-1"
    updates = [entry for entry in conn.executions if "UPDATE device_versions" in entry[0]]
    assert len(updates) == len(chunks())
    assert updates[0][1][4] == chunks()[0].device_id
    assert conn.committed is False


def test_index_fallback_refuses_a_dimension_mismatch_before_embedding() -> None:
    # device_versions.embedding is vector(1024) and the HNSW index is built on
    # it.  A 4096-dim encoder used to fail at INSERT, one batch at a time,
    # after every embedding had already been paid for.
    conn = FakeConnection(typmod_row=(1024,))
    encoder = FakeEncoder(dimension=4096)

    report = run.index_fallback(chunks(), conn=conn, encoder=encoder)

    assert report.indexed == 0
    assert encoder.calls == []
    assert not any("UPDATE device_versions" in sql for sql, _ in conn.executions)
    assert any("dimension mismatch" in error for error in report.errors)
    assert "vector(1024)" in report.errors[0]


def test_index_fallback_accepts_a_matching_dimension() -> None:
    conn = FakeConnection(typmod_row=(1024,))

    report = run.index_fallback(chunks(), conn=conn, encoder=FakeEncoder(dimension=1024))

    assert report.errors == []
    assert report.indexed == len(chunks())


def test_index_fallback_commits_once_when_requested() -> None:
    conn = FakeConnection()

    report = run.index_fallback(chunks(), conn=conn, encoder=FakeEncoder(), commit=True)

    assert report.indexed == len(chunks())
    assert conn.committed is True
    assert conn.closed is False


def test_index_fallback_commits_and_closes_a_self_owned_connection(monkeypatch) -> None:
    conn = FakeConnection()
    monkeypatch.setattr(run, "_connect", lambda url: conn)

    report = run.index_fallback(chunks(), encoder=FakeEncoder())

    assert report.indexed == len(chunks())
    assert conn.committed is True
    assert conn.closed is True


def test_index_fallback_self_owned_commit_failure_reports_nothing_indexed(monkeypatch) -> None:
    conn = FakeConnection(commit_fail=True)
    monkeypatch.setattr(run, "_connect", lambda url: conn)

    report = run.index_fallback(chunks(), encoder=FakeEncoder())

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert any("commit failed" in error for error in report.errors)
    assert conn.closed is True


def test_index_fallback_commit_failure_does_not_report_indexed() -> None:
    conn = FakeConnection(commit_fail=True)

    report = run.index_fallback(chunks(), conn=conn, encoder=FakeEncoder(), commit=True)

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert any("commit failed" in error for error in report.errors)


def test_index_fallback_records_update_errors_and_never_silently_skips() -> None:
    conn = FakeConnection(fail=True)

    report = run.index_fallback(chunks(), conn=conn, encoder=FakeEncoder())

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert len(report.errors) == len(chunks())
    assert "db unavailable" in report.errors[0]


def test_index_fallback_skips_blank_literal_and_counts_it() -> None:
    items = [chunk.model_copy(update={"texto_indexacao": "  "}) for chunk in chunks()[:2]]
    conn = FakeConnection()

    report = run.index_fallback(items, conn=conn, encoder=FakeEncoder())

    assert report.indexed == 0
    assert report.skipped == 2
    assert conn.executions == []
    assert all("blank texto_indexacao" in error for error in report.errors)


def test_index_fallback_accounts_for_invalid_versions() -> None:
    report = run.index_fallback([object()], conn=FakeConnection(), encoder=FakeEncoder())

    assert report.indexed == 0
    assert report.skipped == 1
    assert len(report.errors) == 1
    assert "invalid version" in report.errors[0]


def test_index_fallback_reports_encoder_failure() -> None:
    report = run.index_fallback(
        chunks(),
        conn=FakeConnection(),
        encoder=FakeEncoder(fail=True),
    )

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert "encoder exploded" in report.errors[0]


def test_index_target_upserts_into_qdrant_without_text() -> None:
    client = FakeClient()
    encoder = FakeEncoder()

    report = run.index_target(chunks(), client=client, encoder=encoder)

    assert report.path == "target"
    assert report.indexed == len(chunks())
    assert report.skipped == 0
    assert report.errors == []
    assert len(client.upserts) == 1
    assert client.upserts[0]["collection_name"] == ALIAS_NAME
    points = client.upserts[0]["points"]
    assert len(points) == len(chunks())
    assert all("late" in point.vector and "bm25" in point.vector for point in points)
    assert all(len(row) == 128 for point in points for row in point.vector["late"])
    assert all("device_id" in point.payload for point in points)
    assert all("texto_literal" not in point.payload for point in points)


def test_index_target_rejects_dense_encoder_before_upsert() -> None:
    client = FakeClient()

    report = run.index_target(chunks(), client=client, encoder=DenseOnlyEncoder())

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert client.upserts == []
    assert any("dense" in error and "multivector" in error for error in report.errors)


def test_index_target_records_encoder_errors_per_chunk() -> None:
    client = FakeClient()

    report = run.index_target(chunks(), client=client, encoder=FakeEncoder(fail=True))

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert len(report.errors) == len(chunks())
    assert client.upserts == []


def test_index_target_reports_collection_setup_failure() -> None:
    report = run.index_target(
        chunks(),
        client=FakeClient(fail_exists=True),
        encoder=FakeEncoder(),
    )

    assert report.indexed == 0
    assert report.skipped == len(chunks())
    assert "ensure collection failed" in report.errors[0]


def test_upsert_batches_are_accounted() -> None:
    client = FakeClient()

    report = run.index_target(
        chunks(),
        client=client,
        encoder=FakeEncoder(),
        batch_size=2,
    )

    assert report.indexed == len(chunks())
    assert [len(call["points"]) for call in client.upserts] == [2, 2]


def test_build_parser_requires_path_and_reads_source() -> None:
    parser = run.build_parser()
    args = parser.parse_args(["--path", "fallback", "--source", "lmp"])

    assert args.path == "fallback"
    assert args.source == "lmp"

    with pytest.raises(SystemExit):
        parser.parse_args([])
    with pytest.raises(SystemExit):
        parser.parse_args(["--path", "other"])


def test_main_returns_one_when_database_connection_fails(monkeypatch, capsys) -> None:
    def fail(url: str):
        raise RuntimeError("cannot connect")

    monkeypatch.setattr(run, "_connect", fail)

    code = run.main(["--path", "fallback"])

    assert code == 1
    assert "cannot connect" in capsys.readouterr().err


def test_main_returns_one_when_report_has_errors(monkeypatch) -> None:
    monkeypatch.setattr(run, "_connect", lambda url: FakeConnection())
    monkeypatch.setattr(run, "get_encoder", lambda settings: FakeEncoder())
    monkeypatch.setattr(
        run,
        "index_fallback",
        lambda versions, **kwargs: IndexReport(
            path="fallback",
            indexed=0,
            skipped=1,
            errors=["boom"],
            model="fake-encoder",
        ),
    )

    assert run.main(["--path", "fallback"]) == 1


def test_main_commits_the_fallback_transaction(monkeypatch) -> None:
    conn = FakeConnection()
    monkeypatch.setattr(run, "_connect", lambda url: conn)
    monkeypatch.setattr(
        run.PostgresVersionSource,
        "fetch_versions",
        lambda self, source=None: chunks(),
    )
    monkeypatch.setattr(run, "get_encoder", lambda settings: FakeEncoder())

    assert run.main(["--path", "fallback"]) == 0
    assert conn.committed is True
    assert conn.closed is True


def test_main_closes_the_qdrant_client(monkeypatch) -> None:
    client = FakeClient()
    monkeypatch.setattr(run, "_connect", lambda url: FakeConnection())
    monkeypatch.setattr(
        run.PostgresVersionSource,
        "fetch_versions",
        lambda self, source=None: chunks(),
    )
    monkeypatch.setattr(run, "get_encoder", lambda settings: FakeEncoder())
    monkeypatch.setattr(run, "make_client", lambda url: client)

    assert run.main(["--path", "target"]) == 0
    assert client.closed is True


def test_main_prints_compact_report(monkeypatch, capsys) -> None:
    monkeypatch.setattr(run, "_connect", lambda url: FakeConnection())
    monkeypatch.setattr(
        run,
        "index_fallback",
        lambda versions, **kwargs: IndexReport(
            path="fallback",
            indexed=3,
            skipped=1,
            errors=[],
            model="fake-encoder",
            model_revision="rev-1",
        ),
    )

    assert run.main(["--path", "fallback", "--source", "lmp"]) == 0
    assert "fallback: indexed=3 skipped=1 errors=0 model=fake-encoder@rev-1" in (
        capsys.readouterr().out
    )


def test_index_qdrant_copy_uploads_stored_vectors_and_metadata(monkeypatch) -> None:
    # The stored vectors are already paid for: the copy path must never touch
    # the encoder, or the 10,797 rows would be re-embedded with fresh variance.
    def no_encoder(settings):
        raise AssertionError("qdrant-copy must not build an encoder")

    monkeypatch.setattr(run, "get_encoder", no_encoder)
    chunk = chunks()[0]
    conn = FakeConnection(rows=[copy_row(chunk)], typmod_row=(4,))
    client = FakeClient()

    report = run.index_qdrant_copy(conn, client=client)

    assert report.path == "qdrant_copy"
    assert report.indexed == 1
    assert report.skipped == 0
    assert report.errors == []
    assert report.model == COPY_MODEL
    assert report.model_revision == COPY_REVISION

    copy_sql = next(sql for sql, _ in conn.executions if "dv.embedding::text" in sql)
    normalized = " ".join(copy_sql.split())
    assert "dv.embedding IS NOT NULL" in normalized

    assert len(client.upserts) == 1
    assert client.upserts[0]["collection_name"] == DENSE_ALIAS
    point = client.upserts[0]["points"][0]
    assert point.id == str(point_id(chunk.device_id, chunk.norm_version_id))
    assert point.vector[DENSE_VECTOR] == [0.1, 0.2, 0.3, 0.4]
    assert point.payload["device_id"] == chunk.device_id
    assert point.payload["norm_version_id"] == chunk.norm_version_id
    assert point.payload["vigencia_status"] == chunk.vigencia_status
    assert point.payload["embedding_model"] == COPY_MODEL
    assert point.payload["embedding_model_revision"] == COPY_REVISION
    assert point.payload["embedding_text_hash"] == COPY_TEXT_HASH
    assert client.created[0]["vectors_config"][DENSE_VECTOR].size == 4
    assert DENSE_COLLECTION_PHYSICAL_NAME in client.collections


def test_index_qdrant_copy_skips_rows_without_an_embedding() -> None:
    kept, missing = chunks()[0], chunks()[1]
    conn = FakeConnection(
        rows=[copy_row(kept), copy_row(missing, embedding=None)],
        typmod_row=(4,),
    )
    client = FakeClient()

    report = run.index_qdrant_copy(conn, client=client)

    assert report.indexed == 1
    assert report.skipped == 1
    assert report.errors == []
    points = [point for call in client.upserts for point in call["points"]]
    assert [point.payload["device_id"] for point in points] == [kept.device_id]


def test_index_qdrant_copy_refuses_a_dimension_mismatch_before_any_upsert() -> None:
    # The column is vector(1024); a stored vector of another width cannot be
    # copied, and uploading the good rows first would leave Qdrant half filled.
    conn = FakeConnection(rows=[copy_row(chunks()[0])], typmod_row=(1024,))
    client = FakeClient()

    report = run.index_qdrant_copy(conn, client=client)

    assert report.indexed == 0
    assert report.skipped == 1
    assert report.errors
    assert "vector(1024)" in report.errors[0]
    assert "dimension mismatch" in report.errors[0]
    assert client.upserts == []
    assert client.collections == set()


def test_index_qdrant_copy_refuses_mixed_widths_without_a_declared_size() -> None:
    # vector (no size) reports no declared width; mixed rows still must not
    # produce a half-filled collection.
    conn = FakeConnection(
        rows=[
            copy_row(chunks()[0]),
            copy_row(chunks()[1], embedding="[0.1,0.2,0.3]"),
        ],
        typmod_row=None,
    )
    client = FakeClient()

    report = run.index_qdrant_copy(conn, client=client)

    assert report.indexed == 0
    assert report.skipped == 2
    assert client.upserts == []
    assert any("inconsistent" in error for error in report.errors)


def test_index_qdrant_copy_upserts_in_batches() -> None:
    conn = FakeConnection(rows=[copy_row(chunk) for chunk in chunks()], typmod_row=(4,))
    client = FakeClient()

    report = run.index_qdrant_copy(conn, client=client, batch_size=2)

    assert report.indexed == len(chunks())
    assert [len(call["points"]) for call in client.upserts] == [2, 2]


def test_build_parser_accepts_qdrant_copy() -> None:
    args = run.build_parser().parse_args(["--path", "qdrant-copy"])

    assert args.path == "qdrant-copy"


def test_main_returns_one_when_qdrant_copy_reports_errors(monkeypatch, capsys) -> None:
    client = FakeClient()
    monkeypatch.setattr(run, "_connect", lambda url: FakeConnection())
    monkeypatch.setattr(run, "make_client", lambda url: client)
    monkeypatch.setattr(
        run,
        "index_qdrant_copy",
        lambda conn, **kwargs: IndexReport(
            path="qdrant_copy",
            indexed=0,
            skipped=1,
            errors=["boom"],
            model="qwen/qwen3-embedding-8b",
        ),
    )

    assert run.main(["--path", "qdrant-copy"]) == 1
    captured = capsys.readouterr()
    assert "qdrant_copy: indexed=0 skipped=1 errors=1" in captured.out
    assert "FAIL boom" in captured.err
    assert client.closed is True


def test_main_runs_qdrant_copy_from_stored_vectors(monkeypatch, capsys) -> None:
    def no_encoder(settings):
        raise AssertionError("qdrant-copy must not build an encoder")

    chunk = chunks()[0]
    conn = FakeConnection(rows=[copy_row(chunk)], typmod_row=(4,))
    client = FakeClient()
    monkeypatch.setattr(run, "get_encoder", no_encoder)
    monkeypatch.setattr(run, "_connect", lambda url: conn)
    monkeypatch.setattr(run, "make_client", lambda url: client)

    code = run.main(["--path", "qdrant-copy"])

    assert code == 0
    assert "qdrant_copy: indexed=1 skipped=0 errors=0" in capsys.readouterr().out
    assert len([point for call in client.upserts for point in call["points"]]) == 1
    assert client.closed is True
