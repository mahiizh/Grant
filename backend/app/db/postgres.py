import asyncio
import hashlib
import logging
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Any
from weakref import WeakSet

from sqlalchemy import delete, event, select, text
from sqlalchemy.engine import Connection, Engine, ExecutionContext, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import ORMExecuteState, Session, selectinload

from app.core.acl import ACLScope
from app.core.config import get_settings
from app.core.store_guard import StoreGuardError, assert_writable_stores
from app.db.models import AnswerRecord, Base, ChunkRecord, DocumentRecord, MessageRecord
from app.db.outbox import OutboxEventType, OutboxService
from app.domain import (
    Chunk,
    Document,
    Provenance,
    SourceTier,
)

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_engine_loop: asyncio.AbstractEventLoop | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_ro_engine: AsyncEngine | None = None
_ro_engine_loop: asyncio.AbstractEventLoop | None = None
_ro_session_factory: async_sessionmaker[AsyncSession] | None = None
_read_only_engines: WeakSet[Engine] = WeakSet()

_SQL_COMMENT_RE = re.compile(r"/\*.*?\*/|--[^\r\n]*", re.DOTALL)
_SQL_STRING_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_READ_ONLY_SQL_HEADS = frozenset({"SELECT", "SHOW", "EXPLAIN", "PRAGMA", "VALUES", "WITH"})
_WRITE_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|CREATE|ALTER|DROP|TRUNCATE|"
    r"GRANT|REVOKE|COPY|VACUUM|REINDEX|CLUSTER|CALL)\b"
)


def _assert_read_only_sql(statement: str) -> None:
    stripped = _SQL_COMMENT_RE.sub(" ", statement or "")
    cleaned = _SQL_STRING_RE.sub(" ", stripped).strip().upper()
    if not cleaned:
        return
    match = re.match(r"^\(?\s*([A-Z_]+)", cleaned)
    head = match.group(1) if match else ""
    if head not in _READ_ONLY_SQL_HEADS or _WRITE_SQL_RE.search(cleaned):
        raise StoreGuardError("PostgreSQL client is read_only=True and refuses write queries")


def _is_read_only_sync_session(session: Session) -> bool:
    if bool(session.info.get("read_only")):
        return True
    bind = session.bind
    if bind is not None:
        sync_engine = getattr(bind, "engine", bind)
        return sync_engine in _read_only_engines
    return False


def _assert_writable_session(session: AsyncSession) -> None:
    sync_session = session.sync_session
    if _is_read_only_sync_session(sync_session):
        raise StoreGuardError("PostgreSQL session is read_only=True and refuses writes")


@event.listens_for(Session, "before_flush")
def _reject_read_only_orm_flush(
    session: Session,
    _flush_context: Any,
    _instances: Any,
) -> None:
    if _is_read_only_sync_session(session) and (session.new or session.dirty or session.deleted):
        raise StoreGuardError("PostgreSQL session is read_only=True and refuses ORM writes")


@event.listens_for(Session, "do_orm_execute")
def _reject_read_only_orm_execute(orm_execute_state: ORMExecuteState) -> None:
    if not _is_read_only_sync_session(orm_execute_state.session):
        return
    if orm_execute_state.is_insert or orm_execute_state.is_update or orm_execute_state.is_delete:
        raise StoreGuardError("PostgreSQL session is read_only=True and refuses write statements")
    if isinstance(orm_execute_state.statement, object):
        _assert_read_only_sql(str(orm_execute_state.statement))


def _attach_read_only_guards(engine: AsyncEngine) -> None:
    sync_engine = engine.sync_engine
    if sync_engine in _read_only_engines:
        return
    _read_only_engines.add(sync_engine)

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _reject_read_only_cursor_execute(
        _conn: Connection,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: ExecutionContext | None,
        _executemany: bool,
    ) -> None:
        _assert_read_only_sql(statement)


def _build_async_engine(url: str, *, app_env: str, read_only: bool) -> AsyncEngine:
    if "sqlite" in url or app_env == "test":
        from sqlalchemy.pool import NullPool

        engine = create_async_engine(url, echo=False, poolclass=NullPool)
    else:
        engine = create_async_engine(
            url,
            echo=False,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
        )
    if read_only:
        _attach_read_only_guards(engine)
    return engine


def get_engine(db_url: str | None = None, *, read_only: bool = False) -> AsyncEngine:
    global _engine, _engine_loop, _ro_engine, _ro_engine_loop
    current_loop: asyncio.AbstractEventLoop | None = None
    with suppress(RuntimeError):
        current_loop = asyncio.get_running_loop()

    settings = get_settings()
    if db_url is None and not read_only:
        assert_writable_stores(settings)

    url = db_url or settings.database_url
    if db_url is not None:
        return _build_async_engine(url, app_env=settings.APP_ENV, read_only=read_only)

    if read_only:
        if _ro_engine is None or (
            _ro_engine_loop is not None
            and current_loop is not None
            and current_loop != _ro_engine_loop
        ):
            _ro_engine = _build_async_engine(url, app_env=settings.APP_ENV, read_only=True)
            _ro_engine_loop = current_loop
        return _ro_engine

    if _engine is None or (
        _engine_loop is not None and current_loop is not None and current_loop != _engine_loop
    ):
        _engine = _build_async_engine(url, app_env=settings.APP_ENV, read_only=False)
        _engine_loop = current_loop
    return _engine


def get_session_factory(
    engine: AsyncEngine | None = None,
    *,
    read_only: bool = False,
) -> async_sessionmaker[AsyncSession]:
    global _session_factory, _ro_session_factory
    eng = engine or get_engine(read_only=read_only)
    is_ro = read_only or (eng.sync_engine in _read_only_engines)
    session_info = {"read_only": True} if is_ro else {}

    if engine is not None:
        return async_sessionmaker(
            bind=eng,
            expire_on_commit=False,
            class_=AsyncSession,
            info=session_info,
        )

    if is_ro:
        if _ro_session_factory is None or _ro_session_factory.kw.get("bind") != eng:
            _ro_session_factory = async_sessionmaker(
                bind=eng,
                expire_on_commit=False,
                class_=AsyncSession,
                info=session_info,
            )
        return _ro_session_factory

    if _session_factory is None or _session_factory.kw.get("bind") != eng:
        _session_factory = async_sessionmaker(bind=eng, expire_on_commit=False, class_=AsyncSession)
    return _session_factory


async def init_db(engine: AsyncEngine | None = None) -> None:
    """Create every table directly from metadata (tests only).

    Production schema changes must go through Alembic (`make migrate`); see
    ``verify_schema`` for the startup guard.
    """
    eng = engine or get_engine()
    if eng.sync_engine in _read_only_engines:
        raise StoreGuardError("init_db refuses a read_only=True engine")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def redacted_database_url(db_url: str | None = None) -> str:
    """Return the resolved SQLAlchemy URL with the password hidden."""
    return make_url(db_url or get_settings().database_url).render_as_string(hide_password=True)


async def describe_database(
    engine: AsyncEngine | None = None,
    *,
    read_only: bool = False,
) -> dict[str, Any]:
    """Return the physical server identity behind the configured DATABASE_URL.

    This is deliberately reported by the app, the ingestion CLI and the
    reconciler so a mixed native/Docker PostgreSQL setup is visible instead of
    silently writing to a different server.
    """
    eng = engine or get_engine(read_only=read_only)
    async with eng.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "select current_database() as db, "
                        "current_user as user_name, "
                        "current_setting('data_directory') as data_directory, "
                        "coalesce(host(inet_server_addr()), 'local') as server_addr, "
                        "inet_server_port() as server_port"
                    )
                )
            )
            .mappings()
            .one()
        )
    return {
        "database_url": redacted_database_url(str(eng.url)),
        "db": row["db"],
        "user": row["user_name"],
        "data_directory": row["data_directory"],
        "server_addr": row["server_addr"],
        "server_port": row["server_port"],
    }


def database_identity_lines(info: dict[str, Any]) -> tuple[str, str]:
    """Render the two human-readable identity lines used by every entry point."""
    url_line = f"Resolved DATABASE_URL: {info['database_url']}"
    server_line = (
        f"PostgreSQL server: {info['server_addr']}:{info['server_port']} "
        f"| database={info['db']} | data_directory={info['data_directory']}"
    )
    return url_line, server_line


async def announce_database_identity(
    engine: AsyncEngine | None = None,
    *,
    read_only: bool = False,
) -> dict[str, Any]:
    """Print and log the resolved DATABASE_URL and the server that answers it.

    Used by the app lifespan, the ingestion CLI and the reconciler so all three
    visibly agree on which PostgreSQL server they are writing to.
    """
    info = await describe_database(engine, read_only=read_only)
    url_line, server_line = database_identity_lines(info)
    print(url_line)
    print(server_line)
    logger.info("%s | %s", url_line, server_line)
    return info


async def verify_schema(
    engine: AsyncEngine | None = None,
    *,
    read_only: bool = False,
) -> None:
    """Fail fast when Alembic migrations have not been applied."""
    eng = engine or get_engine(read_only=read_only)
    async with eng.connect() as conn:
        version_table = (
            await conn.execute(text("select to_regclass('public.alembic_version')"))
        ).scalar()
    if version_table is None:
        raise RuntimeError(
            "Database schema is not initialized: table 'alembic_version' is missing. "
            "Run `make migrate` (Alembic) before starting the app, ingestion, or reconciler."
        )


@asynccontextmanager
async def get_session(
    engine: AsyncEngine | None = None,
    *,
    read_only: bool = False,
) -> AsyncGenerator[AsyncSession, None]:
    """Context manager for managing an async database transaction."""
    factory = get_session_factory(engine, read_only=read_only)
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency for yielding database sessions."""
    async with get_session() as session:
        yield session


class DocumentRepository:
    """Repository handling CRUD operations and transactional outbox event staging."""

    @staticmethod
    def _parse_optional_datetime(value: Any) -> datetime | None:
        if not value or isinstance(value, datetime):
            return value if isinstance(value, datetime) else None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None

    @classmethod
    def _chunk_ingested_at(cls, record: ChunkRecord) -> datetime:
        """Restore a chunk's ingestion timestamp from its JSON metadata."""
        raw = (record.metadata_json or {}).get("ingested_at")
        return cls._parse_optional_datetime(raw) or datetime.now(UTC)

    @classmethod
    def _chunk_to_record(cls, chunk: Chunk) -> ChunkRecord:
        source_kind = str(chunk.metadata.get("source_kind", "document") or "document")
        url = chunk.metadata.get("url") or (
            chunk.provenance.source_uri if source_kind == "web" else None
        )
        metadata = dict(chunk.metadata)
        metadata.setdefault("ingested_at", chunk.ingested_at.isoformat())
        return ChunkRecord(
            chunk_id=chunk.chunk_id,
            doc_id=chunk.doc_id,
            chunk_index=chunk.index,
            text=chunk.text,
            tokens=chunk.tokens,
            owner_user_id=chunk.owner_user_id or chunk.acl_scope.owner_user_id,
            shared_scope=chunk.acl_scope.shared_scope,
            source_tier=int(chunk.provenance.tier),
            source_uri=chunk.provenance.source_uri,
            source_kind=source_kind,
            url=str(url) if url else None,
            fetched_at=cls._parse_optional_datetime(chunk.metadata.get("fetched_at")),
            provenance_confidence=chunk.provenance.confidence,
            provenance_verified=chunk.provenance.verified,
            metadata_json=metadata,
        )

    @staticmethod
    def _record_to_domain_chunk(record: ChunkRecord) -> Chunk:
        acl = ACLScope(
            owner_user_id=getattr(record, "owner_user_id", None),
            shared_scope=getattr(record, "shared_scope", None),
        )
        prov = Provenance(
            tier=SourceTier(record.source_tier),
            source_uri=record.source_uri,
            confidence=record.provenance_confidence,
            verified=record.provenance_verified,
        )
        metadata = dict(record.metadata_json or {})
        metadata.setdefault("source_kind", getattr(record, "source_kind", "document"))
        if getattr(record, "url", None):
            metadata.setdefault("url", record.url)
        fetched_at = getattr(record, "fetched_at", None)
        if fetched_at is not None:
            metadata.setdefault("fetched_at", fetched_at.isoformat())
        return Chunk(
            chunk_id=record.chunk_id,
            doc_id=record.doc_id,
            index=record.chunk_index,
            text=record.text,
            tokens=record.tokens,
            owner_user_id=getattr(record, "owner_user_id", None),
            acl_scope=acl,
            ingested_at=DocumentRepository._chunk_ingested_at(record),
            provenance=prov,
            metadata=metadata,
        )

    @staticmethod
    def _record_to_domain_doc(record: DocumentRecord) -> Document:
        acl = ACLScope(
            owner_user_id=getattr(record, "owner_user_id", None),
            shared_scope=getattr(record, "shared_scope", None),
        )
        prov = Provenance(
            tier=SourceTier(record.source_tier),
            source_uri=record.source_uri,
            confidence=record.provenance_confidence,
            verified=record.provenance_verified,
        )
        domain_chunks = [
            DocumentRepository._record_to_domain_chunk(c)
            for c in sorted(record.chunks, key=lambda x: x.chunk_index)
        ]
        metadata = dict(record.metadata_json or {})
        metadata.setdefault("source_kind", getattr(record, "source_kind", "document"))
        if getattr(record, "url", None):
            metadata.setdefault("url", record.url)
        fetched_at = getattr(record, "fetched_at", None)
        if fetched_at is not None:
            metadata.setdefault("fetched_at", fetched_at.isoformat())
        return Document(
            doc_id=record.doc_id,
            title=record.title,
            content=record.content,
            chunks=domain_chunks,
            owner_user_id=getattr(record, "owner_user_id", None),
            acl_scope=acl,
            ingested_at=record.ingested_at,
            provenance=prov,
            version=record.version,
            source_version=record.source_version,
            content_hash=record.content_hash,
            metadata=metadata,
        )

    @staticmethod
    def _effective_content_hash(document: Document) -> str:
        """Return the declared content hash, or derive one from the document body."""
        if document.content_hash:
            return document.content_hash
        return hashlib.sha256(document.content.encode("utf-8")).hexdigest()

    @staticmethod
    def _acl_scope_payload(
        owner_user_id: str | None,
        shared_scope: str | None,
    ) -> dict[str, Any]:
        """Build the serialized owner/shared ACL stored in downstream payloads."""
        return {
            "owner_user_id": owner_user_id or None,
            "shared_scope": shared_scope or None,
        }

    @classmethod
    def _document_event_payload(
        cls,
        document: Document,
        *,
        chunk_count: int,
    ) -> dict[str, Any]:
        """Shared payload for ``DOCUMENT_INGESTED`` and repair re-queues."""
        source_kind = str(document.metadata.get("source_kind", "document") or "document")
        url = document.metadata.get("url") or (
            document.provenance.source_uri if source_kind == "web" else None
        )
        fetched_at = cls._parse_optional_datetime(document.metadata.get("fetched_at"))
        owner = document.owner_user_id or document.acl_scope.owner_user_id
        return {
            "doc_id": document.doc_id,
            "title": document.title,
            "version": document.version,
            "chunk_count": chunk_count,
            "owner_user_id": owner,
            "shared_scope": document.acl_scope.shared_scope,
            "acl_scope": cls._acl_scope_payload(owner, document.acl_scope.shared_scope),
            "source_uri": document.provenance.source_uri,
            "source_kind": source_kind,
            "url": str(url) if url else None,
            "fetched_at": fetched_at.isoformat() if fetched_at else None,
            "content_hash": cls._effective_content_hash(document),
        }

    @classmethod
    def _chunk_event_payload(cls, chunk: Chunk, document: Document) -> dict[str, Any]:
        """Shared payload for ``CHUNK_UPSERTED`` and repair re-queues.

        Qdrant stores everything graph retrieval needs: chunk text plus document
        identity, owner ACL, source kind, title, and URL. The document checksum
        lets the reconciler detect stale points without a second Postgres lookup.
        """
        owner = chunk.owner_user_id or document.owner_user_id or chunk.acl_scope.owner_user_id
        source_kind = str(chunk.metadata.get("source_kind", "document") or "document")
        return {
            "chunk_id": chunk.chunk_id,
            "doc_id": chunk.doc_id,
            "index": chunk.index,
            "text": chunk.text,
            "tokens": chunk.tokens,
            "owner_user_id": owner,
            "acl_scope": chunk.acl_scope.model_dump(mode="json"),
            "ingested_at": chunk.ingested_at.isoformat(),
            "source_tier": int(chunk.provenance.tier),
            "source_kind": source_kind,
            "source_uri": chunk.provenance.source_uri,
            "title": document.title,
            "url": chunk.metadata.get("url"),
            "fetched_at": chunk.metadata.get("fetched_at"),
            "doc_checksum": cls._effective_content_hash(document),
            "entities": chunk.metadata.get("entities", []),
            "relations": chunk.metadata.get("relations", []),
        }

    @staticmethod
    def _index_fingerprint(document: Document) -> tuple[Any, ...]:
        """Fields that change downstream index state when they change.

        Chunk text is derived from content and ACL payloads are derived from the
        document scope, so an unchanged fingerprint means the existing chunks
        and index records are still valid.
        """
        return (
            DocumentRepository._effective_content_hash(document),
            document.owner_user_id or document.acl_scope.owner_user_id,
            document.acl_scope.shared_scope,
        )

    @classmethod
    async def save_document(
        cls,
        session: AsyncSession,
        document: Document,
    ) -> DocumentRecord:
        """Atomically persist a document, replace chunks, and stage outbox events.

        Re-saving a document whose content and index-relevant ACL fields are
        unchanged is a no-op for chunks and downstream indexing: no
        ``DOCUMENT_INGESTED``, ``CHUNK_UPSERTED``, or ``CACHE_INVALIDATED`` events
        are staged, so retries and duplicate ingest jobs cannot flood the outbox
        or re-embed identical chunks.
        """
        _assert_writable_session(session)
        stmt = (
            select(DocumentRecord)
            .options(selectinload(DocumentRecord.chunks))
            .where(DocumentRecord.doc_id == document.doc_id)
        )
        result = await session.execute(stmt)
        existing_doc = result.scalar_one_or_none()
        source_kind = str(document.metadata.get("source_kind", "document") or "document")
        url = document.metadata.get("url") or (
            document.provenance.source_uri if source_kind == "web" else None
        )
        fetched_at = cls._parse_optional_datetime(document.metadata.get("fetched_at"))

        if existing_doc is not None:
            existing_fingerprint = (
                existing_doc.content_hash
                or hashlib.sha256(existing_doc.content.encode("utf-8")).hexdigest(),
                getattr(existing_doc, "owner_user_id", None),
                getattr(existing_doc, "shared_scope", None),
            )
            if existing_fingerprint == cls._index_fingerprint(document):
                # Content and index-relevant metadata are unchanged: keep chunks
                # and outbox state untouched, but still persist display-only
                # fields such as title, version, and metadata.
                existing_doc.title = document.title
                existing_doc.version = document.version
                existing_doc.owner_user_id = (
                    document.owner_user_id or document.acl_scope.owner_user_id
                )
                existing_doc.shared_scope = document.acl_scope.shared_scope
                existing_doc.content_hash = cls._effective_content_hash(document)
                existing_doc.metadata_json = document.metadata
                existing_doc.source_version = document.source_version
                existing_doc.source_tier = int(document.provenance.tier)
                existing_doc.source_uri = document.provenance.source_uri
                existing_doc.source_kind = source_kind
                existing_doc.url = str(url) if url else None
                existing_doc.fetched_at = fetched_at
                existing_doc.provenance_confidence = document.provenance.confidence
                existing_doc.provenance_verified = document.provenance.verified
                logger.debug("Document %s unchanged; skipping re-index", document.doc_id)
                return existing_doc

        if existing_doc is None:
            doc_record = DocumentRecord(
                doc_id=document.doc_id,
                title=document.title,
                content=document.content,
                version=document.version,
                content_hash=cls._effective_content_hash(document),
                owner_user_id=document.owner_user_id or document.acl_scope.owner_user_id,
                shared_scope=document.acl_scope.shared_scope,
                ingested_at=document.ingested_at,
                source_version=document.source_version,
                source_tier=int(document.provenance.tier),
                source_uri=document.provenance.source_uri,
                source_kind=source_kind,
                url=str(url) if url else None,
                fetched_at=fetched_at,
                provenance_confidence=document.provenance.confidence,
                provenance_verified=document.provenance.verified,
                metadata_json=document.metadata,
            )
            session.add(doc_record)
        else:
            doc_record = existing_doc
            doc_record.title = document.title
            doc_record.content = document.content
            doc_record.version = document.version
            doc_record.owner_user_id = document.owner_user_id or document.acl_scope.owner_user_id
            doc_record.content_hash = cls._effective_content_hash(document)
            doc_record.shared_scope = document.acl_scope.shared_scope
            doc_record.source_version = document.source_version
            doc_record.source_tier = int(document.provenance.tier)
            doc_record.source_uri = document.provenance.source_uri
            doc_record.source_kind = source_kind
            doc_record.url = str(url) if url else None
            doc_record.fetched_at = fetched_at
            doc_record.provenance_confidence = document.provenance.confidence
            doc_record.provenance_verified = document.provenance.verified
            doc_record.metadata_json = document.metadata

            # Clear old chunks for clean replacement. Mentions are managed by the
            # ingestion pipeline in explicit order: save doc -> delete old mentions -> insert new.
            await session.execute(delete(ChunkRecord).where(ChunkRecord.doc_id == document.doc_id))

        # Insert new chunks
        for chunk in document.chunks:
            chunk_rec = cls._chunk_to_record(chunk)
            session.add(chunk_rec)

        # Stage DOCUMENT_INGESTED outbox event
        doc_payload = cls._document_event_payload(document, chunk_count=len(document.chunks))
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.DOCUMENT_INGESTED,
            aggregate_type="document",
            aggregate_id=document.doc_id,
            payload=doc_payload,
        )

        # Stage CHUNK_UPSERTED outbox events for downstream Qdrant / Neo4j indexers
        for chunk in document.chunks:
            chunk_payload = cls._chunk_event_payload(chunk, document)
            OutboxService.stage_event(
                session=session,
                event_type=OutboxEventType.CHUNK_UPSERTED,
                aggregate_type="chunk",
                aggregate_id=chunk.chunk_id,
                payload=chunk_payload,
            )

        # Stage the version bump last: the worker sees indexed chunks before it
        # invalidates answers produced by the previous index version.
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.CACHE_INVALIDATED,
            aggregate_type="cache",
            aggregate_id=document.doc_id,
            payload={
                "doc_id": document.doc_id,
                "reason": (
                    "document_content_changed" if existing_doc is not None else "document_indexed"
                ),
                "owner_user_id": document.owner_user_id or document.acl_scope.owner_user_id,
                "shared_scope": document.acl_scope.shared_scope,
            },
        )

        return doc_record

    @classmethod
    async def purge_history_citations(
        cls,
        session: AsyncSession,
        doc_id: str,
    ) -> int:
        """Remove evidence snippets for ``doc_id`` from stored answers.

        Answer history outlives documents and ACL grants. When a document is
        deleted or its audience changes, retained citation text becomes stale
        and can expose a passage the viewer can no longer retrieve. Purge the
        citation payload, archived generations, evidence IDs, and subgraph
        nodes in the same transaction as the source mutation.
        """
        _assert_writable_session(session)
        removed = 0

        messages = (await session.execute(select(MessageRecord))).scalars().all()
        for message in messages:
            citations = list(message.citations or [])
            stale_chunk_ids = {
                str(c.get("chunk_id"))
                for c in citations
                if c.get("doc_id") == doc_id and c.get("chunk_id")
            }
            kept = [c for c in citations if c.get("doc_id") != doc_id]
            removed += len(citations) - len(kept)
            message.citations = kept

            generations: list[dict[str, Any]] = []
            for generation in list(message.generations or []):
                updated = dict(generation)
                gen_citations = list(updated.get("citations") or [])
                gen_kept = [c for c in gen_citations if c.get("doc_id") != doc_id]
                removed += len(gen_citations) - len(gen_kept)
                updated["citations"] = gen_kept
                generations.append(updated)
            message.generations = generations

            if stale_chunk_ids:
                message.subgraph_nodes = [
                    node for node in (message.subgraph_nodes or []) if node not in stale_chunk_ids
                ]

        answers = (await session.execute(select(AnswerRecord))).scalars().all()
        for answer in answers:
            citations = list(answer.citations or [])
            stale_evidence_ids = {
                str(c.get("evidence_id"))
                for c in citations
                if c.get("doc_id") == doc_id and c.get("evidence_id")
            }
            kept = [c for c in citations if c.get("doc_id") != doc_id]
            removed += len(citations) - len(kept)
            answer.citations = kept
            if stale_evidence_ids:
                answer.evidence_ids = [
                    evidence_id
                    for evidence_id in (answer.evidence_ids or [])
                    if evidence_id not in stale_evidence_ids
                ]

        if removed:
            await session.flush()
        return removed

    @classmethod
    async def update_document_acl(
        cls,
        session: AsyncSession,
        doc_id: str,
        *,
        owner_user_id: str | None,
        shared_scope: str | None,
    ) -> DocumentRecord | None:
        """Change a document's audience and atomically stage downstream ACL syncs.

        Chunks carry their own ACL columns and Qdrant payloads, so every chunk
        must be updated and re-staged; the document event refreshes Neo4j node,
        entity, and edge ACL properties. A final cache event invalidates answers
        produced under the previous audience.
        """
        _assert_writable_session(session)
        stmt = (
            select(DocumentRecord)
            .options(selectinload(DocumentRecord.chunks))
            .where(DocumentRecord.doc_id == doc_id)
        )
        record = (await session.execute(stmt)).scalar_one_or_none()
        if record is None:
            return None

        changed = record.owner_user_id != owner_user_id or record.shared_scope != shared_scope
        record.owner_user_id = owner_user_id
        record.shared_scope = shared_scope
        doc_meta = dict(record.metadata_json or {})
        doc_meta["acl_scope"] = cls._acl_scope_payload(owner_user_id, shared_scope)
        record.metadata_json = doc_meta
        for chunk in record.chunks:
            chunk.owner_user_id = owner_user_id
            chunk.shared_scope = shared_scope
            chunk_meta = dict(chunk.metadata_json or {})
            chunk_meta["acl_scope"] = cls._acl_scope_payload(owner_user_id, shared_scope)
            chunk.metadata_json = chunk_meta
        await session.flush()

        if not changed:
            return record

        await cls.purge_history_citations(session=session, doc_id=doc_id)
        domain = cls._record_to_domain_doc(record)
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.DOCUMENT_INGESTED,
            aggregate_type="document",
            aggregate_id=doc_id,
            payload=cls._document_event_payload(domain, chunk_count=len(domain.chunks)),
        )
        for domain_chunk in domain.chunks:
            OutboxService.stage_event(
                session=session,
                event_type=OutboxEventType.CHUNK_UPSERTED,
                aggregate_type="chunk",
                aggregate_id=domain_chunk.chunk_id,
                payload=cls._chunk_event_payload(domain_chunk, domain),
            )
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.CACHE_INVALIDATED,
            aggregate_type="cache",
            aggregate_id=doc_id,
            payload={
                "doc_id": doc_id,
                "reason": "document_acl_changed",
                "owner_user_id": owner_user_id,
                "shared_scope": shared_scope,
            },
        )
        return record

    @classmethod
    async def get_document(
        cls,
        session: AsyncSession,
        doc_id: str,
    ) -> Document | None:
        """Fetch document and its chunks by ID, reconstructed into a Domain model."""
        stmt = (
            select(DocumentRecord)
            .options(selectinload(DocumentRecord.chunks))
            .where(DocumentRecord.doc_id == doc_id)
        )
        result = await session.execute(stmt)
        record = result.scalar_one_or_none()
        if record is None:
            return None
        return cls._record_to_domain_doc(record)

    @classmethod
    async def delete_document(
        cls,
        session: AsyncSession,
        doc_id: str,
    ) -> bool:
        """Delete document and stage deletion and cache invalidation outbox events."""
        _assert_writable_session(session)
        stmt = select(DocumentRecord).where(DocumentRecord.doc_id == doc_id)
        result = await session.execute(stmt)
        record = result.scalar_one_or_none()
        if record is None:
            return False

        await cls.purge_history_citations(session=session, doc_id=doc_id)

        # Stage DOCUMENT_DELETED outbox event
        owner_user_id = record.owner_user_id
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.DOCUMENT_DELETED,
            aggregate_type="document",
            aggregate_id=doc_id,
            payload={"doc_id": doc_id, "owner_user_id": owner_user_id},
        )

        # Stage CACHE_INVALIDATED outbox event after the downstream delete.
        OutboxService.stage_event(
            session=session,
            event_type=OutboxEventType.CACHE_INVALIDATED,
            aggregate_type="cache",
            aggregate_id=doc_id,
            payload={
                "doc_id": doc_id,
                "reason": "document_deletion",
                "owner_user_id": owner_user_id,
                "shared_scope": record.shared_scope,
            },
        )

        await session.delete(record)
        return True
