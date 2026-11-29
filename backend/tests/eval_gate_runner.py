"""Launcher for the CI zero-leak eval gate against isolated test stores.

``app.tools.eval_cli`` already switches PostgreSQL/Qdrant/Redis to dedicated
eval targets. This wrapper additionally pins Neo4j to the isolated test port so
a developer shell exporting the dev Neo4j URI cannot redirect the gate.
"""

import os
import sys

os.environ["NEO4J_URI"] = os.environ.get("NEO4J_TEST_URI", "bolt://localhost:7688")

from app.tools import eval_cli  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    return eval_cli.main(argv if argv is not None else sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
