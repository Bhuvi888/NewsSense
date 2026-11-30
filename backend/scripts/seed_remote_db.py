"""Copy articles from the local database into the deployed TiDB/MySQL database.

Run from backend/:

    TARGET_DATABASE_URL='mysql+pymysql://user:pass@host:4000/newsense?charset=utf8mb4' \
    TARGET_DATABASE_SSL_CA='/path/to/isrgrootx1.pem' \
    python scripts/seed_remote_db.py

LOCAL_DATABASE_URL defaults to DATABASE_URL from .env. Existing ids are
skipped, so re-running is safe.
"""

import os
import sys
from pathlib import Path
from typing import Any

# Make `python scripts/seed_remote_db.py` work from backend/ without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, normalize_database_url
from app.models import Article


BATCH_SIZE = 200


def _engine_kwargs(ssl_ca: str) -> dict[str, Any]:
    if not ssl_ca:
        return {}
    return {"connect_args": {"ssl": {"ca": ssl_ca}}}


def main() -> int:
    target_url = normalize_database_url(
        os.environ.get("TARGET_DATABASE_URL", "").strip()
    )
    if not target_url:
        print("TARGET_DATABASE_URL is required.", file=sys.stderr)
        return 2

    source_url = normalize_database_url(
        os.environ.get("LOCAL_DATABASE_URL", "").strip()
        or settings.database_url
    )
    target_ca = os.environ.get("TARGET_DATABASE_SSL_CA", "").strip()

    source_engine = create_engine(source_url)
    target_engine = create_engine(
        target_url,
        pool_pre_ping=True,
        **_engine_kwargs(target_ca),
    )

    print(
        "source:",
        make_url(source_url).render_as_string(hide_password=True),
    )
    print(
        "target:",
        make_url(target_url).render_as_string(hide_password=True),
    )

    Base.metadata.create_all(bind=target_engine)

    copied = 0
    with Session(source_engine) as source, Session(target_engine) as target:
        existing_ids = set(target.scalars(select(Article.id)))
        print("rows already in target:", len(existing_ids), flush=True)

        for article in source.scalars(select(Article)):
            if article.id in existing_ids:
                continue

            target.add(
                Article(
                    **{
                        column.name: getattr(article, column.name)
                        for column in Article.__table__.columns
                    }
                )
            )
            copied += 1
            if copied % BATCH_SIZE == 0:
                target.commit()
                print(f"copied {copied}...", flush=True)

        target.commit()
        target_count = target.scalar(
            select(func.count()).select_from(Article)
        )

    print(f"done: copied={copied}, target_rows={target_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())