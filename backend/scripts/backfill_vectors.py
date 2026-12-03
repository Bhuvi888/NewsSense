"""Rebuild the Qdrant index from the configured database.

Runs without --reset by default: point ids are deterministic, so re-running
only fills in what is missing. That matters on the free embedding tier, where
a full backfill can take hours and rate-limit errors are expected.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.database import SessionLocal
from app.services.embedding_service import EmbeddingQuotaExhausted
from app.services.ingestion_service import backfill_vectors


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete the collection first (use when changing embedding model or dimensions).",
    )
    args = parser.parse_args()

    if settings.embedding_provider == "gemini":
        embedding = settings.gemini_embedding_model
    else:
        embedding = settings.embedding_model_name

    print(f"Embedding provider: {settings.embedding_provider} ({embedding})")
    print(f"Vector backend: {settings.vector_store_backend}")
    print(f"Reset collection: {args.reset}")

    db = SessionLocal()
    try:
        print(backfill_vectors(db, reset=args.reset))
    except EmbeddingQuotaExhausted as exc:
        print(f"\nSTOPPED: {exc}", file=sys.stderr)
        sys.exit(2)
    finally:
        db.close()


if __name__ == "__main__":
    main()