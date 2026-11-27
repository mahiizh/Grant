from typing import Any

from app.core.config import get_settings
from app.ingestion.gliner_extraction import GLiNEREntityExtractor


class FakeGLiNER:
    """Minimal GLiNER stand-in so filtering tests never load a model."""

    def __init__(self, predictions: list[dict[str, Any]]) -> None:
        self.predictions = predictions

    def predict_entities(
        self, window: str, labels: list[str], threshold: float
    ) -> list[dict[str, Any]]:
        return [dict(prediction) for prediction in self.predictions]


def _extractor(predictions: list[tuple[str, str]]) -> GLiNEREntityExtractor:
    extractor = GLiNEREntityExtractor()
    extractor._model = FakeGLiNER(
        [
            {
                "text": text,
                "label": label,
                "score": 0.9,
                "start": 0,
                "end": len(text),
            }
            for text, label in predictions
        ]
    )
    return extractor


def _texts(predictions: list[tuple[str, str]], window: str | None = None) -> list[str]:
    extractor = _extractor(predictions)
    return [
        mention.text
        for mention in extractor.extract_mentions(window or "", windows=[window or ""])
    ]


def test_drops_numbers_section_refs_and_dates_but_keeps_standards() -> None:
    predictions = [
        ("42", "Concept"),
        ("6.1.2", "Concept"),
        ("2022-10", "Concept"),
        ("January 15, 2022", "Concept"),
        ("ISO/IEC 27001:2013", "Standard"),
        ("ISO 31000:2018", "Standard"),
    ]

    assert _texts(predictions) == ["ISO/IEC 27001:2013", "ISO 31000:2018"]


def test_drops_configured_stoplist_entries() -> None:
    predictions = [
        ("author", "Person"),
        ("access", "Concept"),
        ("this document", "Document"),
        ("document", "Document"),
        ("requirements", "Concept"),
        ("organization", "Organization"),
        ("process", "Process"),
        ("Aurora Key", "Concept"),
    ]

    assert _texts(predictions) == ["Aurora Key"]
    stoplist = get_settings().GLINER_STOPLIST
    assert {"author", "access"} <= set(stoplist)


def test_person_and_organization_candidates_require_capitalized_proper_noun() -> None:
    predictions = [
        ("Aurora Key", "Person"),
        ("International Organization for Standardization", "Organization"),
        ("World Trade Organization", "Organization"),
        ("author", "Person"),
        ("tester", "Person"),
        ("organizations", "Organization"),
        ("Supporting utilities", "Organization"),
    ]

    assert _texts(predictions) == [
        "Aurora Key",
        "International Organization for Standardization",
        "World Trade Organization",
    ]


def test_drops_non_english_and_mojibake_heading_lines_only() -> None:
    window = (
        "# Sécurité de l'information\n\n"
        "Exigences\n\n"
        "ISO/IEC 27001:2013 covers controls.\n\n"
        "ΓÇö\n"
    )
    predictions = [
        ("Exigences", "Concept"),
        ("ISO/IEC 27001:2013", "Standard"),
        ("ΓÇö", "Document"),
    ]

    assert _texts(predictions, window) == ["ISO/IEC 27001:2013"]
