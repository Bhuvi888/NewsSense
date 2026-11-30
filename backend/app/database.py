from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


def normalize_database_url(url: str) -> str:
    """A bare mysql:// URL makes SQLAlchemy import MySQLdb; this app ships PyMySQL."""
    if url.startswith("mysql://"):
        return "mysql+pymysql://" + url[len("mysql://") :]
    return url


engine_kwargs = {
    "pool_pre_ping": True,
    "pool_recycle": settings.db_pool_recycle,
}

if settings.database_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    if settings.database_ssl_ca:
        engine_kwargs["connect_args"] = {
            "ssl": {"ca": settings.database_ssl_ca}
        }
    engine_kwargs.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )

engine = create_engine(
    normalize_database_url(settings.database_url),
    **engine_kwargs,
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


def get_db():
    db = SessionLocal()

    try:
        yield db
    finally:
        db.close()
