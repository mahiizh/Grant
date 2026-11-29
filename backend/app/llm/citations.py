import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.domain import Evidence


@dataclass
class CitationCheckResult:
    """Outcome of validating claim-level citations in synthesized answers."""

    is_valid: bool
    cited_chunk_ids: list[str] = field(default_factory=list)
    invalid_chunk_ids: list[str] = field(default_factory=list)
    reason: str = "Citations verified successfully"


_BRACKETED_CITATION = re.compile(r"\[([^\]]+)\]")
# Evidence IDs can contain URL-derived text (for example web chunk IDs). Match
# any bracket token and validate it against retrieved evidence below instead of
# rejecting valid citations with an overly narrow ID pattern.
_CITATION_TOKEN = re.compile(r"[^\]\s,]+")


def extract_citations(text: str) -> list[str]:
    """Extract chunk IDs and URLs used as answer citations inside brackets.

    A single bracket may contain several comma-separated citations; each token
    is validated independently so a valid answer with grouped citations still
    populates the exact cache.
    """
    matches: list[str] = []
    for bracket in _BRACKETED_CITATION.findall(text):
        for token in re.split(r"[,\s]+", bracket.strip()):
            if _CITATION_TOKEN.fullmatch(token.strip("\"'")):
                matches.append(token.strip("\"'"))
    return list(dict.fromkeys(matches))  # Preserve order, remove duplicates


def verify_claim_citations(
    answer_text: str,
    evidence_list: Sequence[Evidence],
    is_abstention: bool = False,
    require_citations: bool = True,
) -> CitationCheckResult:
    """Verify that claims cite valid retrieved chunks and cite only provided evidence."""
    # If the system deliberately abstained, citations are not required
    if is_abstention:
        return CitationCheckResult(is_valid=True, reason="Abstention answer; no citations required")

    cited_ids = extract_citations(answer_text)

    if require_citations and not cited_ids:
        return CitationCheckResult(
            is_valid=False,
            cited_chunk_ids=[],
            invalid_chunk_ids=[],
            reason="Answer contains claims but provides zero claim-level citations.",
        )

    # Check that all cited chunks/URLs actually exist in the retrieved evidence set.
    valid_evidence_ids = {ev.chunk_id for ev in evidence_list}
    valid_uris = {ev.provenance.source_uri for ev in evidence_list}
    invalid_ids = [
        citation
        for citation in cited_ids
        if citation not in valid_evidence_ids and citation not in valid_uris
    ]

    if invalid_ids:
        return CitationCheckResult(
            is_valid=False,
            cited_chunk_ids=cited_ids,
            invalid_chunk_ids=invalid_ids,
            reason=f"Answer cited sources not present in retrieved context: {invalid_ids}",
        )

    return CitationCheckResult(
        is_valid=True,
        cited_chunk_ids=cited_ids,
        invalid_chunk_ids=[],
        reason="All cited sources verified against retrieved evidence.",
    )
