from datetime import UTC, datetime

from app.core.acl import ACLScope
from app.domain import Chunk, Provenance
from app.domain.ids import generate_chunk_id
from app.ingestion.parse import ParsedDocument


def estimate_tokens(text: str) -> int:
    """Rough estimation of token count using word-ratio multiplier (~1.3 tokens per word)."""
    words = text.split()
    return max(1, int(len(words) * 1.3))


def _split_text_windows(
    text: str,
    *,
    max_tokens: int = 400,
    overlap_tokens: int = 60,
) -> list[str]:
    """Split oversized sections into overlapping token-bounded windows."""
    cleaned = text.strip()
    if not cleaned:
        return []
    words = cleaned.split()
    max_words = max(40, int(max_tokens / 1.3))
    overlap_words = min(max_words // 3, max(0, int(overlap_tokens / 1.3)))
    if len(words) <= max_words:
        return [cleaned]
    step = max(1, max_words - overlap_words)
    windows: list[str] = []
    for start in range(0, len(words), step):
        windows.append(" ".join(words[start : start + max_words]))
        if start + max_words >= len(words):
            break
    return windows


def chunk_parsed_document(
    parsed: ParsedDocument,
    source_uri: str,
    acl_scope: ACLScope | None = None,
    *,
    max_tokens: int = 400,
    overlap_tokens: int = 60,
) -> list[Chunk]:
    """Structure-aware chunker converting document sections into token-bounded Domain Chunks."""
    scope = acl_scope or ACLScope.public()
    ingested_at = datetime.now(UTC)
    prov = Provenance.from_document(
        source_uri=source_uri,
        source_version=1,
    )

    chunks: list[Chunk] = []
    global_idx = 0

    for sec_idx, section in enumerate(parsed.sections):
        section_heading = section.heading.strip()
        windows = _split_text_windows(
            section.content,
            max_tokens=max_tokens,
            overlap_tokens=overlap_tokens,
        )
        for win_idx, body in enumerate(windows):
            chunk_id = generate_chunk_id(
                doc_id=parsed.doc_id,
                chunk_index=global_idx,
                text_content=body,
            )

            chunk = Chunk(
                chunk_id=chunk_id,
                doc_id=parsed.doc_id,
                index=global_idx,
                text=body,
                tokens=estimate_tokens(body),
                acl_scope=scope,
                ingested_at=ingested_at,
                provenance=prov,
                metadata={
                    "heading": section_heading,
                    "level": section.level,
                    "section_index": sec_idx,
                    "sub_chunk_index": win_idx,
                    **parsed.metadata,
                },
            )
            chunks.append(chunk)
            global_idx += 1

    return chunks
