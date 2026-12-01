"""Index CLI: fallback embeddings into pgvector or target vectors into Qdrant.

``python -m src.index.run --path fallback`` reads versions from Postgres through
a :class:`VersionSource`, embeds them with the configured encoder and writes
``device_versions.embedding``.  ``--path target`` upserts the same chunks into
Qdrant.  ``--path qdrant-dense`` embeds densely into the dense collection, and
``--path qdrant-copy`` copies the vectors already stored in Postgres into that
collection without calling the encoder.  Any failure lands in
:class:`~src.contracts.IndexReport` and makes the command exit with status 1;
nothing is skipped silently.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable
from uuid import NAMESPACE_URL, uuid5

from src.config import get_settings
from src.contracts import DeviceVersion, IndexReport, ModelFormatError
from src.index.chunk import Chunk
from src.index.embed import EmbeddedChunk, embed_chunks, get_encoder
from src.index.pgvector import embedding_dimension, update_embedding
from src.index.qdrant import (
    ALIAS_NAME,
    COLLECTION_PHYSICAL_NAME,
    DENSE_ALIAS,
    DENSE_COLLECTION_PHYSICAL_NAME,
    LATE_SIZE,
    IndexedChunk,
    ensure_collection,
    ensure_dense_collection,
    point_id,
    sparse_vector,
    upsert_chunks,
    upsert_dense_chunks,
)

DEFAULT_BATCH_SIZE = 32

# The copy path reads the stored vectors itself instead of going through
# PostgresVersionSource: it needs four extra columns from device_versions
# and must filter out rows that never got an embedding.
QDRANT_COPY_SQL = """
    SELECT d.id,
           d.parent_id,
           dv.norm_version_id,
           d.norm_id,
           d.artigo_id,
           d.tipo,
           d.rotulo,
           d.caminho,
           dv.texto_literal,
           dv.contexto,
           dv.citacao,
           dv.vigencia_status,
           dv.vigencia_inicio,
           dv.vigencia_fim,
           dv.search_text,
           dv.qdrant_point_id,
           dv.content_hash,
           dv.embedding::text,
           dv.embedding_model,
           dv.embedding_model_revision,
           dv.embedding_text_hash
    FROM devices d
    JOIN device_versions dv ON dv.device_id = d.id
    WHERE dv.embedding IS NOT NULL
    ORDER BY d.norm_id, dv.norm_version_id, d.ordem
"""


@runtime_checkable
class VersionSource(Protocol):
    """Reads persistable versions (with device identity) for indexing."""

    def fetch_versions(self, *, source: str | None = None) -> Iterable[Chunk]: ...


class PostgresVersionSource:
    """Join ``devices`` and ``device_versions`` into :class:`Chunk` rows."""

    SQL = """
        SELECT d.id,
               d.parent_id,
               dv.norm_version_id,
               d.norm_id,
               d.artigo_id,
               d.tipo,
               d.rotulo,
               d.caminho,
               dv.texto_literal,
               dv.contexto,
               dv.citacao,
               dv.vigencia_status,
               dv.vigencia_inicio,
               dv.vigencia_fim,
               dv.search_text,
               dv.qdrant_point_id,
               dv.content_hash
        FROM devices d
        JOIN device_versions dv ON dv.device_id = d.id
        WHERE (%s::text IS NULL OR d.norm_id = %s)
        ORDER BY d.norm_id, dv.norm_version_id, d.ordem
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def fetch_versions(self, *, source: str | None = None) -> list[Chunk]:
        with self.conn.cursor() as cur:
            cur.execute(self.SQL, (source, source))
            rows = cur.fetchall()
        return [_chunk_from_row(row) for row in rows]

    def versions(self, source: str | None = None) -> list[Chunk]:
        return self.fetch_versions(source=source)


def index_fallback(
    versions: Iterable[Any],
    *,
    conn: Any | None = None,
    encoder: Any | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    commit: bool = False,
) -> IndexReport:
    """Embed chunks and write ``device_versions.embedding``.

    When the function opens its own connection, it commits exactly once before
    closing.  A caller-supplied connection is left to the caller unless
    ``commit=True``.  A failed commit is reported and no rows are counted as
    indexed.
    """

    encoder = encoder or get_encoder(get_settings())
    chunks, skipped, prep_errors = _prepare(versions)
    report = _report("fallback", encoder, skipped)
    report.errors.extend(prep_errors)

    if not chunks:
        return report

    if conn is None:
        conn, owned = _connect(get_settings().database_url), True
    else:
        owned = False

    try:
        # Cheap guard before the expensive call: a vector that does not match
        # the declared column width fails at INSERT, one batch at a time.
        try:
            declared = embedding_dimension(conn)
        except Exception:
            # An unreadable catalog must not hide the embedding errors that
            # follow; the INSERT is what decides whether the write works.
            declared = None
        if declared is not None and declared != int(encoder.dimension):
            report.errors.append(
                "embedding dimension mismatch: device_versions.embedding is "
                f"vector({declared}) but {encoder.model_name} produces "
                f"{int(encoder.dimension)}-dim vectors; configure the encoder for "
                f"{declared} dimensions (OPENROUTER_EMBEDDING_DIMENSIONS={declared})"
            )
            report.skipped += len(chunks)
            return report

        # Embed and write one batch at a time.  Holding every vector first cost
        # ~10k x 1024 floats (~400 MB) for the real corpus and threw all of it
        # away when a later batch failed.
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            try:
                embedded = embed_chunks(batch, encoder, batch_size=len(batch))
            except Exception as exc:
                report.errors.append(f"embedding failed at device {start}: {exc}")
                report.skipped += len(chunks) - start
                break

            for item in embedded:
                try:
                    update_embedding(
                        conn,
                        item.chunk.device_id,
                        item.chunk.norm_version_id,
                        item.embedding,
                        item.model,
                        item.revision,
                        item.text_hash,
                    )
                except Exception as exc:
                    report.errors.append(_error(item.chunk, exc))
                    report.skipped += 1
                else:
                    report.indexed += 1

        if commit or owned:
            try:
                conn.commit()
            except Exception as exc:
                report.errors.append(f"commit failed: {exc}")
                report.skipped += report.indexed
                report.indexed = 0
    finally:
        if owned:
            conn.close()
    return report


def index_target(
    versions: Iterable[Any],
    *,
    client: Any | None = None,
    encoder: Any | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    collection_name: str = COLLECTION_PHYSICAL_NAME,
    alias_name: str | None = ALIAS_NAME,
) -> IndexReport:
    """Encode chunks and upsert them into the Qdrant target collection."""

    encoder = encoder or get_encoder(get_settings())
    chunks, skipped, prep_errors = _prepare(versions)
    report = _report("target", encoder, skipped)
    report.errors.extend(prep_errors)

    if client is None:
        client = make_client(get_settings().qdrant_url)

    target = alias_name or collection_name
    if hasattr(client, "collection_exists"):
        try:
            target = ensure_collection(
                client,
                collection_name=collection_name,
                alias_name=alias_name,
            )
        except Exception as exc:
            report.errors.append(f"ensure collection failed: {exc}")
            report.skipped += len(chunks)
            return report

    indexed_items: list[IndexedChunk] = []
    for chunk in chunks:
        try:
            late = _late_vectors(encoder, chunk.texto_indexacao)
            indexed_items.append(
                IndexedChunk(
                    chunk=chunk,
                    late_vectors=late,
                    bm25=sparse_vector(chunk.search_text),
                )
            )
        except Exception as exc:
            report.errors.append(_error(chunk, exc))
            report.skipped += 1

    for start in range(0, len(indexed_items), batch_size):
        batch = indexed_items[start : start + batch_size]
        try:
            upsert_chunks(client, batch, collection_name=target)
        except Exception as exc:
            report.errors.append(f"upsert failed for batch starting at {start}: {exc}")
            report.skipped += len(batch)
        else:
            report.indexed += len(batch)

    return report


def index_qdrant_dense(
    versions: Iterable[Any],
    *,
    client: Any | None = None,
    encoder: Any | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    collection_name: str = DENSE_COLLECTION_PHYSICAL_NAME,
    alias_name: str | None = DENSE_ALIAS,
) -> IndexReport:
    """Embed chunks densely and upsert them into Qdrant (4096d-capable)."""

    encoder = encoder or get_encoder(get_settings())
    chunks, skipped, prep_errors = _prepare(versions)
    report = _report("qdrant_dense", encoder, skipped)
    report.errors.extend(prep_errors)

    if not chunks:
        return report

    if client is None:
        client = make_client(get_settings().qdrant_url)

    target = alias_name or collection_name
    try:
        target = ensure_dense_collection(
            client,
            size=int(encoder.dimension),
            collection_name=collection_name,
            alias_name=alias_name,
        )
    except Exception as exc:
        report.errors.append(f"ensure dense collection failed: {exc}")
        report.skipped += len(chunks)
        return report

    try:
        embedded = embed_chunks(chunks, encoder, batch_size=batch_size)
    except Exception as exc:
        report.errors.append(f"embedding failed: {exc}")
        report.skipped += len(chunks)
        return report

    try:
        report.indexed = upsert_dense_chunks(
            client,
            embedded,
            collection_name=target,
            batch_size=batch_size,
        )
    except Exception as exc:
        report.errors.append(f"upsert failed: {exc}")
        report.skipped += len(embedded)
    return report


def index_qdrant_copy(
    conn: Any,
    *,
    client: Any | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    collection_name: str = DENSE_COLLECTION_PHYSICAL_NAME,
    alias_name: str | None = DENSE_ALIAS,
) -> IndexReport:
    """Copy the vectors already stored in Postgres into Qdrant.

    No encoder is built or called: the stored vectors were already paid for,
    and re-embedding them would add cost and variance.  Every row is parsed
    and checked against the declared column width before the first upsert, so
    a dimension mismatch leaves the collection untouched instead of half
    filled.
    """

    if batch_size <= 0:
        raise ValueError("batch_size must be positive")

    report = IndexReport(
        path="qdrant_copy",
        indexed=0,
        skipped=0,
        errors=[],
        model="",
        model_revision=None,
    )

    try:
        declared = embedding_dimension(conn)
    except Exception:
        # An unreadable catalog must not hide the per-vector check below.
        declared = None

    with conn.cursor() as cur:
        cur.execute(QDRANT_COPY_SQL)
        rows = cur.fetchall()

    entries: list[EmbeddedChunk] = []
    sizes: set[int] = set()
    for index, row in enumerate(rows):
        try:
            chunk = _chunk_from_row(row)
        except Exception as exc:
            report.skipped += 1
            report.errors.append(f"row {index}: invalid version row: {exc}")
            continue
        try:
            embedding = _row_embedding(row)
        except (TypeError, ValueError) as exc:
            report.skipped += 1
            report.errors.append(
                f"{chunk.device_id}@{chunk.norm_version_id}: unreadable embedding: {exc}"
            )
            continue
        if embedding is None:
            report.skipped += 1
            continue
        sizes.add(len(embedding))
        entries.append(
            EmbeddedChunk(
                chunk=chunk,
                embedding=embedding,
                model=_row_text(row, _EMBEDDING_MODEL_COLUMN),
                revision=_row_text(row, _EMBEDDING_REVISION_COLUMN),
                text_hash=_row_text(row, _EMBEDDING_TEXT_HASH_COLUMN),
            )
        )

    if not entries:
        return report

    size = declared if declared is not None else len(entries[0].embedding)
    offenders = [len(entry.embedding) for entry in entries if len(entry.embedding) != size]
    if offenders:
        if declared is not None:
            report.errors.append(
                "embedding dimension mismatch: device_versions.embedding is "
                f"vector({declared}) but {len(offenders)} of {len(entries)} stored "
                f"vectors have {sorted(set(offenders))} dimensions; nothing was upserted"
            )
        else:
            report.errors.append(
                "stored embedding dimensions are inconsistent: "
                f"{sorted(sizes)}; nothing was upserted"
            )
        report.skipped += len(entries)
        return report

    report.model = next((entry.model for entry in entries if entry.model), "")
    report.model_revision = next((entry.revision for entry in entries if entry.revision), None)

    if client is None:
        client = make_client(get_settings().qdrant_url)

    target = alias_name or collection_name
    try:
        target = ensure_dense_collection(
            client,
            size=size,
            collection_name=collection_name,
            alias_name=alias_name,
        )
    except Exception as exc:
        report.errors.append(f"ensure dense collection failed: {exc}")
        report.skipped += len(entries)
        return report

    for start in range(0, len(entries), batch_size):
        batch = entries[start : start + batch_size]
        try:
            upsert_dense_chunks(
                client,
                batch,
                collection_name=target,
                batch_size=batch_size,
            )
        except Exception as exc:
            report.errors.append(f"upsert failed for batch starting at {start}: {exc}")
            report.skipped += len(batch)
        else:
            report.indexed += len(batch)

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.index.run",
        description=(
            "Index legal devices into pgvector, Qdrant late or dense, or copy "
            "stored vectors into Qdrant dense."
        ),
    )
    parser.add_argument(
        "--path",
        choices=["fallback", "target", "qdrant-dense", "qdrant-copy"],
        required=True,
    )
    parser.add_argument("--source", help="restrict to a norm/source id")
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--qdrant-url", default=None)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    conn = None
    client = None
    try:
        settings = get_settings()
        database_url = args.database_url or settings.database_url
        conn = _connect(database_url)
        if args.path == "qdrant-copy":
            # The copy path runs its own SQL over device_versions; fetching the
            # full textual corpus first would load ~10k rows only to drop them.
            client = make_client(args.qdrant_url or settings.qdrant_url)
            report = index_qdrant_copy(
                conn,
                client=client,
                batch_size=args.batch_size,
            )
        else:
            source = PostgresVersionSource(conn)
            versions = source.fetch_versions(source=args.source)

            if args.path == "fallback":
                report = index_fallback(
                    versions,
                    conn=conn,
                    batch_size=args.batch_size,
                    commit=True,
                )
            elif args.path == "qdrant-dense":
                client = make_client(args.qdrant_url or settings.qdrant_url)
                report = index_qdrant_dense(
                    versions,
                    client=client,
                    batch_size=args.batch_size,
                )
            else:
                client = make_client(args.qdrant_url or settings.qdrant_url)
                report = index_target(
                    versions,
                    client=client,
                    batch_size=args.batch_size,
                )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()
        if client is not None:
            client.close()

    revision = report.model_revision or "-"
    print(
        f"{report.path}: indexed={report.indexed} skipped={report.skipped} "
        f"errors={len(report.errors)} model={report.model}@{revision}"
    )
    for error in report.errors:
        print(f"FAIL {error}", file=sys.stderr)
    return 1 if report.errors else 0


def make_client(url: str) -> Any:
    from qdrant_client import QdrantClient

    return QdrantClient(url=url, timeout=300)


def _connect(database_url: str) -> Any:
    import psycopg

    return psycopg.connect(database_url)


def _prepare(versions: Iterable[Any]) -> tuple[list[Chunk], int, list[str]]:
    chunks: list[Chunk] = []
    errors: list[str] = []
    skipped = 0
    for version in versions:
        try:
            chunk = _coerce_chunk(version)
        except Exception as exc:
            skipped += 1
            errors.append(f"invalid version {type(version).__name__}: {exc}")
            continue
        if not chunk.texto_indexacao.strip():
            skipped += 1
            errors.append(
                f"{chunk.device_id}@{chunk.norm_version_id}: blank texto_indexacao; skipped"
            )
            continue
        chunks.append(chunk)
    return chunks, skipped, errors


def _coerce_chunk(item: Any) -> Chunk:
    if isinstance(item, Chunk):
        return item
    inner = getattr(item, "chunk", None)
    if isinstance(inner, Chunk):
        return inner
    if isinstance(item, DeviceVersion):
        return _chunk_from_version(item)
    raise TypeError(f"cannot index {type(item)!r}: expected Chunk or DeviceVersion")


def _chunk_from_version(version: DeviceVersion) -> Chunk:
    return Chunk(
        device_id=version.device_id,
        parent_id=getattr(version, "parent_id", None),
        norm_version_id=version.norm_version_id,
        norm_id=getattr(version, "norm_id", ""),
        artigo_id=getattr(version, "artigo_id", version.device_id),
        tipo=getattr(version, "tipo", "artigo"),
        rotulo=getattr(version, "rotulo", ""),
        caminho=getattr(version, "caminho", ""),
        texto_literal=version.texto_literal,
        contexto=version.contexto,
        citacao=version.citacao,
        vigencia_status=version.vigencia_status,
        vigencia_inicio=version.vigencia_inicio,
        vigencia_fim=version.vigencia_fim,
        search_text=version.search_text,
        texto_indexacao=version.contexto + "\n" + version.texto_literal,
        qdrant_point_id=version.qdrant_point_id
        or point_id(version.device_id, version.norm_version_id),
        content_hash=version.content_hash,
    )


def _chunk_from_row(row: Any) -> Chunk:
    return Chunk(
        device_id=row[0],
        parent_id=row[1],
        norm_version_id=row[2],
        norm_id=row[3],
        artigo_id=row[4],
        tipo=row[5],
        rotulo=row[6],
        caminho=row[7],
        texto_literal=row[8],
        contexto=row[9],
        citacao=row[10],
        vigencia_status=row[11],
        vigencia_inicio=row[12],
        vigencia_fim=row[13],
        search_text=row[14],
        qdrant_point_id=row[15] or uuid5(NAMESPACE_URL, f"{row[0]}@{row[2]}"),
        content_hash=row[16],
        texto_indexacao=row[9] + "\n" + row[8],
    )


# Column positions in QDRANT_COPY_SQL: the 17 chunk columns come first, in the
# order _chunk_from_row expects, then the four stored-embedding columns.
_EMBEDDING_COLUMN = 17
_EMBEDDING_MODEL_COLUMN = 18
_EMBEDDING_REVISION_COLUMN = 19
_EMBEDDING_TEXT_HASH_COLUMN = 20


def _row_embedding(row: Any) -> list[float] | None:
    """Decode the stored vector, in pgvector text form or already decoded."""

    raw = row[_EMBEDDING_COLUMN]
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw = bytes(raw).decode("utf-8")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        return [float(value) for value in text.split(",")]
    return [float(value) for value in raw]


def _row_text(row: Any, index: int) -> str:
    value = row[index]
    return "" if value is None else str(value)


def _late_vectors(encoder: Any, text: str) -> list[list[float]]:
    multivector = getattr(encoder, "encode_multivectors", None)
    if not callable(multivector):
        raise ModelFormatError(
            f"encoder {type(encoder).__name__} is dense; the Qdrant target needs "
            "token multivectors. Use a multivector encoder exposing "
            "encode_multivectors(text) -> list[list[float]] with 128-dim token "
            "vectors (e.g. MultiVectorEncoder on the pplx safetensors checkpoint)."
        )

    matrix = _matrix(multivector(text))
    if not matrix:
        raise ModelFormatError("multivector encoder returned no token vectors")
    if any(len(row) != LATE_SIZE for row in matrix):
        dimensions = sorted({len(row) for row in matrix})
        raise ModelFormatError(
            f"multivector encoder returned dimensions {dimensions}; "
            f"Qdrant 'late' requires {LATE_SIZE}-dim token vectors"
        )
    return matrix


def _matrix(value: Any) -> list[list[float]]:
    if not value:
        return []
    first = value[0]
    if isinstance(first, (int, float)) or not hasattr(first, "__len__"):
        return [[float(item) for item in value]]
    return [[float(item) for item in row] for row in value]


def _report(path: str, encoder: Any, skipped: int) -> IndexReport:
    return IndexReport(
        path=path,  # type: ignore[arg-type]
        indexed=0,
        skipped=skipped,
        errors=[],
        model=getattr(encoder, "model_name", type(encoder).__name__),
        model_revision=getattr(encoder, "revision", None),
    )


def _error(chunk: Chunk, exc: Exception) -> str:
    return f"{chunk.device_id}@{chunk.norm_version_id}: {exc}"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
