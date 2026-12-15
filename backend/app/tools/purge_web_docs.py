"""Dry-run-by-default tool to purge legacy web-grounded documents from stores.

Finds documents with ``source_kind == 'web'`` or HTTP(S) ``source_uri`` values
plus any leftover ``WEB_WRITE_BACK`` outbox rows. Writes nothing unless
``--apply`` is explicitly passed (guarded by ``store_guard``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass

from sqlalchemy import delete, func, or_, select

from app.core.config import get_settings
from app.core.store_guard import assert_writable_stores
from app.db.models import ChunkRecord, DocumentRecord, EntityMentionRecord, OutboxEventRecord
from app.db.postgres import DocumentRepository, get_session
from app.indexing.outbox_worker import OutboxWorker


@dataclass(frozen=True)
class PurgeSummary:
    apply: bool
    web_document_ids: list[str]
    web_documents: int
    web_chunks: int
    web_mentions: int
    web_outbox_events: int
    purged_documents: int = 0
    drained_outbox_events: int = 0


def _web_document_clause():
    return or_(
        DocumentRecord.source_kind == "web",
        DocumentRecord.source_uri.like("http://%"),
        DocumentRecord.source_uri.like("https://%"),
    )


async def purge_web_documents(*, apply: bool = False) -> PurgeSummary:
    """Inspect (and optionally delete) legacy web documents and outbox rows."""
    settings = get_settings()
    if apply:
        assert_writable_stores(settings)

    async with get_session() as session:
        doc_rows = (
            (
                await session.execute(
                    select(DocumentRecord.doc_id)
                    .where(_web_document_clause())
                    .order_by(DocumentRecord.doc_id)
                )
            )
            .scalars()
            .all()
        )
        doc_ids = [str(doc_id) for doc_id in doc_rows]

        chunk_count = 0
        mention_count = 0
        if doc_ids:
            chunk_count = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(ChunkRecord)
                        .where(ChunkRecord.doc_id.in_(doc_ids))
                    )
                ).scalar_one()
                or 0
            )
            mention_count = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(EntityMentionRecord)
                        .where(EntityMentionRecord.doc_id.in_(doc_ids))
                    )
                ).scalar_one()
                or 0
            )

        outbox_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(OutboxEventRecord)
                    .where(OutboxEventRecord.event_type == "WEB_WRITE_BACK")
                )
            ).scalar_one()
            or 0
        )

        if not apply:
            return PurgeSummary(
                apply=False,
                web_document_ids=doc_ids,
                web_documents=len(doc_ids),
                web_chunks=chunk_count,
                web_mentions=mention_count,
                web_outbox_events=outbox_count,
            )

        purged = 0
        for doc_id in doc_ids:
            if await DocumentRepository.delete_document(session=session, doc_id=doc_id):
                purged += 1

        if outbox_count:
            await session.execute(
                delete(OutboxEventRecord).where(OutboxEventRecord.event_type == "WEB_WRITE_BACK")
            )
        await session.commit()

    drained = 0
    if purged > 0:
        worker = OutboxWorker()
        try:
            drained = await worker.drain()
        finally:
            await worker.qdrant.close()
            await worker.neo4j.close()
            await worker.entity_indexer.close()

    return PurgeSummary(
        apply=True,
        web_document_ids=doc_ids,
        web_documents=len(doc_ids),
        web_chunks=chunk_count,
        web_mentions=mention_count,
        web_outbox_events=outbox_count,
        purged_documents=purged,
        drained_outbox_events=drained,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Purge legacy web-grounded documents (dry-run by default)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete web documents across Postgres, Qdrant, and Neo4j.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON summary.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    summary = asyncio.run(purge_web_documents(apply=bool(args.apply)))
    if args.json:
        print(json.dumps(asdict(summary), indent=2))
    else:
        mode = "APPLIED" if summary.apply else "DRY RUN"
        print(
            f"[{mode}] web_documents={summary.web_documents} "
            f"web_chunks={summary.web_chunks} web_mentions={summary.web_mentions} "
            f"web_outbox_events={summary.web_outbox_events} "
            f"purged={summary.purged_documents} drained={summary.drained_outbox_events}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
