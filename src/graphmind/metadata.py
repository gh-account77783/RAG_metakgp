"""SQLite metadata, manifest, migration, and durable-job persistence."""

from __future__ import annotations

import sqlite3
import json
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator, Sequence

from .rag.components.contracts import Chunk, Document, Job, JobStatus, Version, VersionStatus
from .errors import (
    CollectionConflictError,
    DocumentBusyError,
    DocumentNotFoundError,
    JobQueueFullError,
    JobLeaseError,
    JobInputError,
    ManifestUnavailableError,
    MigrationBusyError,
    MigrationError,
    UnsupportedSchemaError,
    RetryableQueryError,
)


CURRENT_SCHEMA_VERSION = 7


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def utc_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


_MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS installation_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    installation_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY,
    collection_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    source_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    active_version_id TEXT,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_documents_normalized_name
    ON documents(collection_id, normalized_name);
CREATE TABLE IF NOT EXISTS versions (
    version_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    content_hash TEXT NOT NULL,
    extractor_fingerprint TEXT NOT NULL,
    chunker_fingerprint TEXT NOT NULL,
    embedding_fingerprint TEXT NOT NULL,
    private_file_ref TEXT NOT NULL,
    expected_chunk_count INTEGER NOT NULL,
    chunk_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('staged', 'indexing', 'ready', 'failed')),
    created_at TEXT NOT NULL,
    failure_code TEXT,
    UNIQUE(document_id, content_hash, extractor_fingerprint, chunker_fingerprint, embedding_fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_versions_document ON versions(document_id);
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES versions(version_id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    locator TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    reference_names TEXT NOT NULL DEFAULT '[]',
    UNIQUE(version_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_chunks_version ON chunks(version_id);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    operation TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    heartbeat_at TEXT,
    progress INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim
    ON jobs(status, available_at, created_at);
CREATE TABLE IF NOT EXISTS writer_lock (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    owner TEXT,
    lease_expires_at TEXT
);
INSERT OR IGNORE INTO writer_lock(singleton, owner, lease_expires_at)
VALUES (1, NULL, NULL);
"""

_MIGRATION_2 = "ALTER TABLE versions ADD COLUMN source_size INTEGER NOT NULL DEFAULT 0;"

_MIGRATION_3 = """
ALTER TABLE jobs ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}';
CREATE TABLE engine_indexes (
    index_id TEXT PRIMARY KEY,
    source_version_id TEXT NOT NULL REFERENCES versions(version_id),
    engine_id TEXT NOT NULL,
    recipe_fingerprint TEXT NOT NULL,
    recipe_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('staged', 'building', 'ready', 'failed', 'invalidated')),
    unit_count INTEGER CHECK (unit_count IS NULL OR unit_count >= 0),
    unit_digest TEXT,
    artifact_ref TEXT,
    artifact_digest TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    failure_code TEXT,
    UNIQUE(source_version_id, engine_id, recipe_fingerprint),
    CHECK(status != 'ready' OR (unit_count IS NOT NULL AND unit_digest IS NOT NULL)),
    CHECK((artifact_ref IS NULL) = (artifact_digest IS NULL))
);
CREATE INDEX idx_engine_indexes_source ON engine_indexes(source_version_id, engine_id);
CREATE TABLE engine_index_heads (
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    engine_id TEXT NOT NULL,
    index_id TEXT NOT NULL REFERENCES engine_indexes(index_id),
    PRIMARY KEY(document_id, engine_id)
);
"""

_MIGRATION_4 = """
CREATE VIRTUAL TABLE graphmind_lexical USING fts5(
    unit_id UNINDEXED, index_id UNINDEXED, title, locator, body,
    tokenize='unicode61'
);
"""

# Every document imported before collections existed came from the host operator,
# so its collection is shared. Text of already deleted documents is removed.
_MIGRATION_5 = """
CREATE TABLE collections (
    collection_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(owner, name)
);
INSERT INTO collections(collection_id, owner, name, created_at)
    SELECT collection_id, '', collection_id, MIN(created_at) FROM documents GROUP BY collection_id;
DELETE FROM chunks WHERE document_id IN
    (SELECT document_id FROM documents WHERE deleted_at IS NOT NULL);
"""


# What an AI model read in each passage, and which passages it has still to read.
_MIGRATION_6 = """
CREATE TABLE facts (
    fact_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES versions(version_id),
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    chunk_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    relation TEXT NOT NULL,
    object TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    object_id TEXT NOT NULL
);
CREATE INDEX idx_facts_version ON facts(version_id);
CREATE INDEX idx_facts_document ON facts(document_id);
CREATE INDEX idx_facts_chunk ON facts(chunk_id);
CREATE INDEX idx_facts_subject ON facts(subject_id);
CREATE INDEX idx_facts_object ON facts(object_id);
CREATE TABLE fact_passages (
    chunk_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES versions(version_id),
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed'))
);
CREATE INDEX idx_fact_passages_version ON fact_passages(version_id, status);
"""

# Choices an administrator makes while the service runs.
_MIGRATION_7 = """
CREATE TABLE options (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _job_input(job: Job) -> str:
    try:
        if not isinstance(job.payload_json, str) or len(job.payload_json.encode("utf-8")) > 64 * 1024:
            raise ValueError("Job input exceeds its limit")
        value = json.loads(job.payload_json)
        if not isinstance(value, dict):
            raise ValueError("Job input must be an object")
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise JobInputError("Job input must be a bounded JSON object") from exc


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    for statement in script.split(";"):
        if statement.strip():
            connection.execute(statement)


class MetadataStore:
    # Erasing a document overwrites its pages and can hold the database for seconds; a read waits that long.
    def __init__(self, path: Path, *, busy_timeout_ms: int = 5000) -> None:
        self.path = path
        self.busy_timeout_ms = busy_timeout_ms

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(
                self.path,
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise ManifestUnavailableError(f"Cannot open metadata store: {self.path}") from exc
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        # Overwrite deleted content instead of leaving it in free database pages.
        connection.execute("PRAGMA secure_delete = ON")
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self, mode: str = "IMMEDIATE") -> Iterator[sqlite3.Connection]:
        with self.connection() as connection:
            try:
                connection.execute(f"BEGIN {mode}")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def migrate(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.connection() as connection:
                connection.execute("BEGIN EXCLUSIVE")
                current = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if current > CURRENT_SCHEMA_VERSION:
                    raise UnsupportedSchemaError(
                        f"Metadata schema {current} is newer than supported schema {CURRENT_SCHEMA_VERSION}"
                    )
                if current < 1:
                    _execute_script(connection, _MIGRATION_1)
                    connection.execute("PRAGMA user_version = 1")
                    current = 1
                if current < 2:
                    connection.execute(_MIGRATION_2)
                    connection.execute("PRAGMA user_version = 2")
                    current = 2
                if current < 3:
                    _execute_script(connection, _MIGRATION_3)
                    from .rag.components.indexes import IndexRepository
                    IndexRepository(self).backfill_legacy(connection)
                    connection.execute("PRAGMA user_version = 3")
                    current = 3
                if current < 4:
                    _execute_script(connection, _MIGRATION_4)
                    connection.execute("PRAGMA user_version = 4")
                if current < 5:
                    _execute_script(connection, _MIGRATION_5)
                    connection.execute("PRAGMA user_version = 5")
                if current < 6:
                    _execute_script(connection, _MIGRATION_6)
                    connection.execute("PRAGMA user_version = 6")
                if current < 7:
                    _execute_script(connection, _MIGRATION_7)
                    connection.execute("PRAGMA user_version = 7")
                connection.commit()
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise MigrationBusyError("Another process holds the metadata migration lock") from exc
            raise MigrationError("Metadata migration failed") from exc
        except sqlite3.Error as exc:
            raise MigrationError("Metadata migration failed") from exc

    def schema_version(self) -> int:
        with self.connection() as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def installation_id(self) -> str:
        with self.transaction() as connection:
            return self._installation_id(connection)

    @staticmethod
    def _installation_id(connection: sqlite3.Connection) -> str:
        row = connection.execute(
            "SELECT installation_id FROM installation_state WHERE singleton = 1"
        ).fetchone()
        if row:
            return str(row["installation_id"])
        value = str(uuid.uuid4())
        connection.execute(
            "INSERT INTO installation_state(singleton, installation_id, created_at) VALUES (1, ?, ?)",
            (value, utc_now()),
        )
        return value

    def reference_names(self, chunk_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
        """The names each passage links to, such as [[Atlas]]."""
        found: dict[str, tuple[str, ...]] = {}
        with self.connection() as connection:
            for start in range(0, len(chunk_ids), 500):
                part = list(chunk_ids[start:start + 500])
                rows = connection.execute(
                    f"SELECT chunk_id, reference_names FROM chunks WHERE chunk_id IN ({','.join('?' * len(part))})",
                    part).fetchall()
                found.update({str(row[0]): tuple(json.loads(str(row[1]))) for row in rows if row[1] != "[]"})
        return found

    def _switched_on(self, name: str) -> bool:
        """On unless an administrator turned it off."""
        with self.connection() as connection:
            row = connection.execute("SELECT value FROM options WHERE name = ?", (name,)).fetchone()
        return row is None or row[0] == "on"

    def _switch(self, name: str, on: bool) -> None:
        with self.transaction() as connection:
            connection.execute("INSERT INTO options(name, value) VALUES (?, ?) "
                               "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (name, "on" if on else "off"))

    def reading_facts(self) -> bool:
        """Whether new uploads are read into the fact graph."""
        return self._switched_on("reading_facts")

    def set_reading_facts(self, on: bool) -> None:
        self._switch("reading_facts", on)

    def checking_answers(self) -> bool:
        """Whether each answer sentence is checked against its passages."""
        return self._switched_on("checking_answers")

    def set_checking_answers(self, on: bool) -> None:
        self._switch("checking_answers", on)

    def register_collection(self, collection_id: str, owner: str, name: str) -> None:
        """Record a collection once; an existing id keeps its original owner."""
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO collections(collection_id, owner, name, created_at) VALUES (?, ?, ?, ?)",
                (collection_id, owner, name, utc_now()),
            )
            row = connection.execute(
                "SELECT owner FROM collections WHERE collection_id = ?", (collection_id,)
            ).fetchone()
            if row is None or row["owner"] != owner:
                raise CollectionConflictError("A collection with that name or identifier already exists")

    def collections(self, owner: str) -> list[dict[str, str]]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT collection_id, name, created_at FROM collections WHERE owner = ? ORDER BY name", (owner,)
            ).fetchall()
        return [{key: str(row[key]) for key in ("collection_id", "name", "created_at")} for row in rows]

    def visible_collections(self, readable: frozenset[str] | None) -> list[dict[str, str]]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT collection_id, name, created_at FROM collections ORDER BY name, collection_id").fetchall()
        return [{key: str(row[key]) for key in ("collection_id", "name", "created_at")} for row in rows
                if readable is None or row["collection_id"] in readable]

    def collection_exists(self, collection_id: str) -> bool:
        with self.connection() as connection:
            return connection.execute("SELECT 1 FROM collections WHERE collection_id = ?",
                                      (collection_id,)).fetchone() is not None

    def ensure_collection(self, owner: str, name: str) -> str:
        """Return the owner's collection with this name, creating it the first time."""
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO collections(collection_id, owner, name, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(owner, name) DO NOTHING""", (str(uuid.uuid4()), owner, name, utc_now()))
            return str(connection.execute("SELECT collection_id FROM collections WHERE owner = ? AND name = ?",
                                          (owner, name)).fetchone()[0])

    def collection_ids(self, owner: str) -> frozenset[str]:
        return frozenset(item["collection_id"] for item in self.collections(owner))

    def put_document(self, document: Document, *, allow_restore: bool = False) -> Document:
        with self.transaction() as connection:
            current = connection.execute(
                "SELECT * FROM documents WHERE document_id = ?", (document.document_id,)
            ).fetchone()
            if current is not None and current["deleted_at"] is not None and allow_restore:
                cleanup = connection.execute(
                    """
                    SELECT status FROM jobs
                    WHERE operation = 'delete_document' AND document_id = ?
                    ORDER BY created_at DESC, job_id DESC LIMIT 1
                    """,
                    (document.document_id,),
                ).fetchone()
                if cleanup is None or cleanup["status"] != JobStatus.SUCCEEDED.value:
                    raise DocumentBusyError(
                        "Document deletion cleanup must succeed before it can be imported again"
                    )
            connection.execute(
                """
                INSERT INTO documents(
                    document_id, collection_id, display_name, normalized_name, media_type,
                    source_key, created_at, active_version_id, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    normalized_name = excluded.normalized_name,
                    media_type = excluded.media_type,
                    deleted_at = CASE WHEN ? = 1 THEN NULL ELSE documents.deleted_at END
                """,
                (
                    document.document_id,
                    document.collection_id,
                    document.display_name,
                    document.normalized_name,
                    document.media_type,
                    document.source_key,
                    document.created_at,
                    document.active_version_id,
                    document.deleted_at,
                    1 if allow_restore else 0,
                ),
            )
            stored = connection.execute(
                "SELECT * FROM documents WHERE document_id = ?", (document.document_id,)
            ).fetchone()
        return self._document(stored)

    def document_by_source_key(self, source_key: str) -> Document | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE source_key = ?", (source_key,)
            ).fetchone()
        return self._document(row) if row else None

    def document(self, document_id: str) -> Document | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE document_id = ?", (document_id,)
            ).fetchone()
        return self._document(row) if row else None

    def list_documents(self) -> list[Document]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM documents ORDER BY created_at, document_id"
            ).fetchall()
        return [self._document(row) for row in rows]

    def put_version(self, version: Version) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO versions(
                    version_id, document_id, content_hash, extractor_fingerprint,
                    chunker_fingerprint, embedding_fingerprint, private_file_ref,
                    expected_chunk_count, chunk_digest, status, created_at, failure_code, source_size
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version_id) DO UPDATE SET
                    private_file_ref = excluded.private_file_ref,
                    expected_chunk_count = excluded.expected_chunk_count,
                    chunk_digest = excluded.chunk_digest,
                    source_size = excluded.source_size
                """,
                (
                    version.version_id,
                    version.document_id,
                    version.content_hash,
                    version.extractor_fingerprint,
                    version.chunker_fingerprint,
                    version.embedding_fingerprint,
                    version.private_file_ref,
                    version.expected_chunk_count,
                    version.chunk_digest,
                    version.status.value,
                    version.created_at,
                    version.failure_code,
                    version.source_size,
                ),
            )

    def version(self, version_id: str) -> Version | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM versions WHERE version_id = ?", (version_id,)
            ).fetchone()
        return self._version(row) if row else None

    def set_version_status(
        self, version_id: str, status: VersionStatus, failure_code: str | None = None,
        *, job: Job | None = None,
    ) -> None:
        with self.transaction() as connection:
            if job is not None:
                self._assert_job_lease(connection, job)
            connection.execute(
                "UPDATE versions SET status = ?, failure_code = ? WHERE version_id = ?",
                (status.value, failure_code, version_id),
            )

    def replace_chunks(self, version_id: str, chunks: Sequence[Chunk]) -> None:
        import json

        with self.transaction() as connection:
            connection.execute("DELETE FROM chunks WHERE version_id = ?", (version_id,))
            connection.executemany(
                """
                INSERT INTO chunks(
                    chunk_id, version_id, document_id, ordinal, text, locator,
                    start_offset, end_offset, reference_names
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        chunk.chunk_id,
                        chunk.version_id,
                        chunk.document_id,
                        chunk.ordinal,
                        chunk.text,
                        chunk.locator,
                        chunk.start_offset,
                        chunk.end_offset,
                        json.dumps(chunk.reference_names),
                    )
                    for chunk in chunks
                ],
            )

    def chunk_count(self, version_id: str) -> int:
        with self.connection() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM chunks WHERE version_id = ?", (version_id,)
                ).fetchone()[0]
            )

    def publish_version(self, version_id: str, *, job: Job) -> None:
        with self.transaction() as connection:
            self._assert_job_lease(connection, job)
            if job.version_id != version_id:
                raise JobLeaseError("Job does not own the version being published")
            row = connection.execute(
                """
                SELECT v.document_id, v.expected_chunk_count, d.deleted_at
                FROM versions v JOIN documents d ON d.document_id = v.document_id
                WHERE v.version_id = ?
                """,
                (version_id,),
            ).fetchone()
            if row is None:
                raise ManifestUnavailableError("Cannot publish an unknown version")
            if row["deleted_at"] is not None:
                raise ManifestUnavailableError("Cannot publish a tombstoned document")
            actual = int(
                connection.execute(
                    "SELECT COUNT(*) FROM chunks WHERE version_id = ?", (version_id,)
                ).fetchone()[0]
            )
            if actual != int(row["expected_chunk_count"]):
                raise ManifestUnavailableError(
                    f"Version chunk count mismatch: expected {row['expected_chunk_count']}, found {actual}"
                )
            connection.execute(
                "UPDATE versions SET status = 'ready', failure_code = NULL WHERE version_id = ?",
                (version_id,),
            )
            connection.execute(
                "UPDATE documents SET active_version_id = ?, deleted_at = NULL WHERE document_id = ?",
                (version_id, row["document_id"]),
            )
            from .rag.components.indexes import IndexRepository
            IndexRepository(self).publish_source_heads(connection, job)

    def active_version_ids(self, collection_ids: frozenset[str] | None = None) -> set[str]:
        return set(self.active_documents(collection_ids))

    def active_documents(self, collection_ids: frozenset[str] | None = None) -> dict[str, str]:
        """Map each active version to its document, optionally within some collections."""
        scope, values = "", ()
        if collection_ids is not None:
            scope = f" AND d.collection_id IN ({','.join('?' for _ in collection_ids)})"
            values = tuple(sorted(collection_ids))
        try:
            with self.connection() as connection:
                rows = connection.execute(
                    f"""
                    SELECT d.active_version_id, d.document_id
                    FROM documents d
                    JOIN versions v ON v.version_id = d.active_version_id
                    WHERE d.deleted_at IS NULL AND v.status = 'ready'{scope}
                    """, values
                ).fetchall()
        except sqlite3.Error as exc:
            raise ManifestUnavailableError("Cannot read the active document manifest") from exc
        return {str(row[0]): str(row[1]) for row in rows}

    def purge_document_text(self, job: Job) -> None:
        """Remove every extracted passage of a document that is being deleted."""
        with self.transaction() as connection:
            self._assert_job_lease(connection, job)
            row = connection.execute(
                "SELECT deleted_at FROM documents WHERE document_id = ?", (job.document_id,)
            ).fetchone()
            if job.operation != "delete_document" or row is None or row["deleted_at"] is None:
                raise JobInputError("Text cleanup requires a document deletion job")
            for table in ("chunks", "facts", "fact_passages"):
                connection.execute(f"DELETE FROM {table} WHERE document_id = ?", (job.document_id,))

    def active_embedding_fingerprints(self) -> set[str]:
        try:
            with self.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT DISTINCT v.embedding_fingerprint
                    FROM documents d
                    JOIN versions v ON v.version_id = d.active_version_id
                    WHERE d.deleted_at IS NULL AND v.status = 'ready'
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise ManifestUnavailableError("Cannot read active embedding fingerprints") from exc
        return {str(row[0]) for row in rows}

    def active_chunks(self, chunk_ids: Sequence[str]) -> dict[str, tuple[Chunk, Document]]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        query = f"""
            SELECT c.*, d.collection_id, d.display_name, d.normalized_name, d.media_type,
                   d.source_key, d.created_at AS document_created_at,
                   d.active_version_id, d.deleted_at
            FROM chunks c
            JOIN documents d ON d.document_id = c.document_id
            JOIN versions v ON v.version_id = c.version_id
            WHERE c.chunk_id IN ({placeholders})
              AND d.active_version_id = c.version_id
              AND d.deleted_at IS NULL
              AND v.status = 'ready'
        """
        try:
            with self.connection() as connection:
                rows = connection.execute(query, tuple(chunk_ids)).fetchall()
        except sqlite3.Error as exc:
            raise ManifestUnavailableError("Cannot resolve active evidence") from exc
        result: dict[str, tuple[Chunk, Document]] = {}
        for row in rows:
            chunk = self._chunk(row)
            document = Document(
                document_id=str(row["document_id"]),
                collection_id=str(row["collection_id"]),
                display_name=str(row["display_name"]),
                normalized_name=str(row["normalized_name"]),
                media_type=str(row["media_type"]),
                source_key=str(row["source_key"]),
                created_at=str(row["document_created_at"]),
                active_version_id=str(row["active_version_id"]),
                deleted_at=row["deleted_at"],
            )
            result[chunk.chunk_id] = (chunk, document)
        return result

    def all_chunks_for_version(self, version_id: str) -> list[Chunk]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM chunks WHERE version_id = ? ORDER BY ordinal", (version_id,)
            ).fetchall()
        return [self._chunk(row) for row in rows]

    def iter_chunks_for_version(self, version_id: str) -> Iterator[Chunk]:
        """Stream bounded reader output without materializing a whole version."""
        with self.connection() as connection:
            cursor = connection.execute(
                "SELECT * FROM chunks WHERE version_id = ? ORDER BY ordinal", (version_id,)
            )
            for row in cursor:
                yield self._chunk(row)

    @staticmethod
    def _assert_job_lease(connection: sqlite3.Connection, job: Job) -> None:
        now = utc_now()
        row = connection.execute(
            """
            SELECT 1 FROM jobs j JOIN writer_lock w ON w.singleton = 1
            WHERE j.job_id = ? AND j.status = 'running' AND j.lease_owner = ?
              AND j.attempt_count = ? AND j.document_id = ? AND j.version_id = ?
              AND j.operation = ? AND j.payload_json = ? AND j.lease_expires_at > ?
              AND w.owner = j.lease_owner AND w.lease_expires_at > ?
            """,
            (job.job_id, job.lease_owner, job.attempt_count, job.document_id, job.version_id,
             job.operation, job.payload_json, now, now),
        ).fetchone()
        if row is None:
            raise JobLeaseError("Ingestion writer ownership or job attempt was lost")

    def assert_job_lease(self, job: Job) -> None:
        with self.connection() as connection:
            self._assert_job_lease(connection, job)

    def put_job(self, job: Job, *, max_queued_jobs: int | None = None) -> Job:
        now = utc_now()
        payload = _job_input(job)
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (job.idempotency_key,)
            ).fetchone()
            if existing is not None:
                operation = lambda value: "import_document" if value == "import_txt" else value
                if ((operation(existing["operation"]), existing["document_id"], existing["version_id"], existing["payload_json"])
                        != (operation(job.operation), job.document_id, job.version_id, payload)):
                    raise JobInputError("Job idempotency key has different immutable input")
                return self._job(existing)
            if max_queued_jobs is not None:
                queued = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
                    ).fetchone()[0]
                )
                if queued >= max_queued_jobs:
                    raise JobQueueFullError(
                        f"Ingestion queue limit of {max_queued_jobs} has been reached"
                    )
            connection.execute(
                """
                INSERT INTO jobs(
                    job_id, idempotency_key, operation, document_id, version_id, status,
                    attempt_count, available_at, lease_owner, lease_expires_at, heartbeat_at,
                    progress, error_code, created_at, updated_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.idempotency_key,
                    job.operation,
                    job.document_id,
                    job.version_id,
                    job.status.value,
                    job.attempt_count,
                    job.available_at,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.heartbeat_at,
                    job.progress,
                    job.error_code,
                    now,
                    now,
                    payload,
                ),
            )
            row = connection.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (job.idempotency_key,)
            ).fetchone()
        return self._job(row)

    def tombstone_and_put_job(
        self,
        document_id: str,
        expected_active_version_id: str | None,
        job: Job,
        *,
        max_queued_jobs: int,
    ) -> tuple[Document, Job]:
        now = utc_now()
        payload = _job_input(job)
        if (job.operation != "delete_document" or job.document_id != document_id
                or job.version_id != (expected_active_version_id or "none")):
            raise JobInputError("Deletion job does not match its source target")
        with self.transaction() as connection:
            document_row = connection.execute(
                "SELECT * FROM documents WHERE document_id = ?", (document_id,)
            ).fetchone()
            if document_row is None:
                raise DocumentNotFoundError("Document does not exist")
            if document_row["deleted_at"] is not None:
                existing = connection.execute(
                    """
                    SELECT * FROM jobs
                    WHERE operation = 'delete_document' AND document_id = ?
                    ORDER BY created_at DESC, job_id DESC LIMIT 1
                    """,
                    (document_id,),
                ).fetchone()
                if existing is None:
                    raise ManifestUnavailableError(
                        "Deleted document has no cleanup job"
                    )
                return self._document(document_row), self._job(existing)
            if document_row["active_version_id"] != expected_active_version_id:
                raise RetryableQueryError("Document version changed while deletion was prepared")
            existing = connection.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (job.idempotency_key,)
            ).fetchone()
            if existing is not None:
                connection.execute(
                    "UPDATE documents SET active_version_id = NULL, deleted_at = ? WHERE document_id = ?",
                    (now, document_id),
                )
                updated_document = connection.execute(
                    "SELECT * FROM documents WHERE document_id = ?", (document_id,)
                ).fetchone()
                return self._document(updated_document), self._job(existing)
            connection.execute(
                """
                UPDATE jobs SET status = 'failed', error_code = 'superseded_by_delete',
                    lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                    updated_at = ?
                WHERE document_id = ? AND operation IN ('import_txt', 'import_document', 'build_index', 'build_facts')
                  AND status = 'queued'
                """,
                (now, document_id),
            )
            queued = int(
                connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
                ).fetchone()[0]
            )
            if queued >= max_queued_jobs:
                raise JobQueueFullError(
                    f"Ingestion queue limit of {max_queued_jobs} has been reached"
                )
            connection.execute(
                "UPDATE documents SET active_version_id = NULL, deleted_at = ? WHERE document_id = ?",
                (now, document_id),
            )
            connection.execute(
                """
                INSERT INTO jobs(
                    job_id, idempotency_key, operation, document_id, version_id, status,
                    attempt_count, available_at, lease_owner, lease_expires_at, heartbeat_at,
                    progress, error_code, created_at, updated_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.idempotency_key,
                    job.operation,
                    job.document_id,
                    job.version_id,
                    job.status.value,
                    job.attempt_count,
                    job.available_at,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.heartbeat_at,
                    job.progress,
                    job.error_code,
                    now,
                    now,
                    payload,
                ),
            )
            updated_document = connection.execute(
                "SELECT * FROM documents WHERE document_id = ?", (document_id,)
            ).fetchone()
            stored_job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job.job_id,)
            ).fetchone()
        return self._document(updated_document), self._job(stored_job)

    def retry_job(self, job_id: str, *, include_succeeded: bool = False) -> None:
        now = utc_now()
        eligible = "('failed', 'succeeded')" if include_succeeded else "('failed')"
        with self.transaction() as connection:
            connection.execute(
                f"""
                UPDATE jobs SET status = 'queued', available_at = ?, lease_owner = NULL,
                    lease_expires_at = NULL, heartbeat_at = NULL, error_code = NULL,
                    progress = 0, updated_at = ?
                WHERE job_id = ? AND status IN {eligible}
                """,
                (now, now, job_id),
            )

    def update_job_progress(self, job_id: str, owner: str, progress: int) -> bool:
        bounded = max(0, min(99, int(progress)))
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET progress = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ?
                """,
                (bounded, utc_now(), job_id, owner),
            )
            return cursor.rowcount == 1

    def acquire_writer(self, owner: str, lease_seconds: int) -> bool:
        now = utc_now()
        expires = utc_after(lease_seconds)
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE writer_lock SET owner = ?, lease_expires_at = ?
                WHERE singleton = 1
                  AND (owner IS NULL OR owner = ? OR lease_expires_at < ?)
                """,
                (owner, expires, owner, now),
            )
            return cursor.rowcount == 1

    def release_writer(self, owner: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE writer_lock SET owner = NULL, lease_expires_at = NULL WHERE singleton = 1 AND owner = ?",
                (owner,),
            )

    def heartbeat(self, job_id: str, owner: str, lease_seconds: int,
                  *, job: Job | None = None) -> bool:
        now = utc_now()
        expires = utc_after(lease_seconds)
        with self.transaction() as connection:
            if job is not None:
                try:
                    self._assert_job_lease(connection, job)
                except JobLeaseError:
                    return False
            valid = connection.execute(
                """
                SELECT 1 FROM jobs j JOIN writer_lock w ON w.singleton = 1
                WHERE j.job_id = ? AND j.status = 'running' AND j.lease_owner = ?
                  AND j.lease_expires_at > ? AND w.owner = ? AND w.lease_expires_at > ?
                """, (job_id, owner, now, owner, now),
            ).fetchone()
            if valid is None:
                return False
            writer = connection.execute(
                """
                UPDATE writer_lock SET lease_expires_at = ?
                WHERE singleton = 1 AND owner = ?
                """,
                (expires, owner),
            )
            job = connection.execute(
                """
                UPDATE jobs SET lease_expires_at = ?, heartbeat_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ?
                """,
                (expires, now, now, job_id, owner),
            )
            return writer.rowcount == 1 and job.rowcount == 1

    def claim_next_job(
        self, owner: str, lease_seconds: int, *, job_id: str | None = None
    ) -> Job | None:
        now = utc_now()
        expires = utc_after(lease_seconds)
        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT candidate.* FROM jobs AS candidate
                WHERE candidate.status = 'queued' AND candidate.available_at <= ?
                  AND (? IS NULL OR candidate.job_id = ?)
                  AND (? IS NULL OR NOT EXISTS (
                      SELECT 1 FROM jobs AS predecessor
                      WHERE predecessor.document_id = candidate.document_id
                        AND predecessor.status IN ('queued', 'running')
                        AND predecessor.operation <> 'build_facts'
                        AND (predecessor.created_at, predecessor.job_id)
                            < (candidate.created_at, candidate.job_id)
                  ))
                ORDER BY candidate.created_at, candidate.job_id LIMIT 1
                """,
                (now, job_id, job_id, job_id),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                UPDATE jobs SET status = 'running', attempt_count = attempt_count + 1,
                    lease_owner = ?, lease_expires_at = ?, heartbeat_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'queued'
                """,
                (owner, expires, now, now, row["job_id"]),
            )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
            ).fetchone()
        return self._job(updated)

    def finish_job(self, job_id: str, owner: str, *, succeeded: bool,
                   error_code: str | None = None, job: Job | None = None) -> None:
        with self.transaction() as connection:
            if job is not None:
                self._assert_job_lease(connection, job)
            connection.execute(
                """
                UPDATE jobs SET status = ?,
                    progress = CASE WHEN ? = 1 THEN 100 ELSE progress END,
                    error_code = ?, lease_owner = NULL,
                    lease_expires_at = NULL, heartbeat_at = NULL, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ?
                """,
                (
                    JobStatus.SUCCEEDED.value if succeeded else JobStatus.FAILED.value,
                    1 if succeeded else 0,
                    error_code,
                    utc_now(),
                    job_id,
                    owner,
                ),
            )

    def reconcile(self) -> int:
        now = utc_now()
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                    heartbeat_at = NULL, error_code = 'interrupted', updated_at = ?
                WHERE status = 'running' AND lease_expires_at < ?
                """,
                (now, now),
            )
            connection.execute(
                "UPDATE writer_lock SET owner = NULL, lease_expires_at = NULL WHERE lease_expires_at < ?",
                (now,),
            )
            return cursor.rowcount

    def list_jobs(self) -> list[Job]:
        with self.connection() as connection:
            rows = connection.execute("SELECT * FROM jobs ORDER BY created_at, job_id").fetchall()
        return [self._job(row) for row in rows]

    def latest_jobs(self, document_id: str | None = None) -> dict[str, Job]:
        """The newest job of each document, or of one document. Reading facts changes nothing about it."""
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT * FROM jobs WHERE (? IS NULL OR document_id = ?) AND operation <> 'build_facts'
                   ORDER BY created_at, job_id""",
                (document_id, document_id)).fetchall()
        return {str(row["document_id"]): self._job(row) for row in rows}

    def job(self, job_id: str) -> Job | None:
        with self.connection() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job(row) if row else None

    @staticmethod
    def _document(row: sqlite3.Row) -> Document:
        return Document(
            document_id=str(row["document_id"]),
            collection_id=str(row["collection_id"]),
            display_name=str(row["display_name"]),
            normalized_name=str(row["normalized_name"]),
            media_type=str(row["media_type"]),
            source_key=str(row["source_key"]),
            created_at=str(row["created_at"]),
            active_version_id=row["active_version_id"],
            deleted_at=row["deleted_at"],
        )

    @staticmethod
    def _version(row: sqlite3.Row) -> Version:
        return Version(
            version_id=str(row["version_id"]),
            document_id=str(row["document_id"]),
            content_hash=str(row["content_hash"]),
            extractor_fingerprint=str(row["extractor_fingerprint"]),
            chunker_fingerprint=str(row["chunker_fingerprint"]),
            embedding_fingerprint=str(row["embedding_fingerprint"]),
            private_file_ref=str(row["private_file_ref"]),
            source_size=int(row["source_size"]),
            expected_chunk_count=int(row["expected_chunk_count"]),
            chunk_digest=str(row["chunk_digest"]),
            status=VersionStatus(str(row["status"])),
            created_at=str(row["created_at"]),
            failure_code=row["failure_code"],
        )

    @staticmethod
    def _chunk(row: sqlite3.Row) -> Chunk:
        import json

        return Chunk(
            chunk_id=str(row["chunk_id"]),
            version_id=str(row["version_id"]),
            document_id=str(row["document_id"]),
            ordinal=int(row["ordinal"]),
            text=str(row["text"]),
            locator=str(row["locator"]),
            start_offset=int(row["start_offset"]),
            end_offset=int(row["end_offset"]),
            reference_names=tuple(json.loads(str(row["reference_names"]))),
        )

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            job_id=str(row["job_id"]),
            idempotency_key=str(row["idempotency_key"]),
            operation=str(row["operation"]),
            document_id=str(row["document_id"]),
            version_id=str(row["version_id"]),
            status=JobStatus(str(row["status"])),
            attempt_count=int(row["attempt_count"]),
            available_at=str(row["available_at"]),
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            heartbeat_at=row["heartbeat_at"],
            progress=int(row["progress"]),
            error_code=row["error_code"],
            payload_json=str(row["payload_json"]),
        )
