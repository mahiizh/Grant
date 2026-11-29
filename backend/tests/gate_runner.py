"""Cross-platform pytest launcher for ``make test-gate``.

The store guard in ``tests/conftest.py`` uses ``setdefault`` so a caller can
still prove that dev-store values abort collection. A developer shell may
already export those dev values, however, so the gate must set its own test
store names *before* conftest runs. Doing it here keeps the Makefile free of
shell-specific ``env VAR=...`` syntax on Windows and POSIX alike.
"""

import os
import sys

TEST_STORE_ENV = {
    "POSTGRES_DB": "graphrag_lab_test",
    "QDRANT_COLLECTION": "grant_chunks_test",
    "QDRANT_ENTITY_COLLECTION": "grant_entities_test",
    "NEO4J_URI": "bolt://localhost:7688",
    "REDIS_DB": "1",
}


def main(argv: list[str] | None = None) -> int:
    os.environ.update(TEST_STORE_ENV)

    import pytest

    return pytest.main(argv if argv is not None else sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
