import logging
import secrets
import threading

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.services.ingestion_service import (
    run_ingestion,
    get_ingestion_status,
    backfill_vectors,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/ingestion",
    tags=["Ingestion"],
)

# Only one ingestion/backfill run at a time: both saturate the CPU and a
# concurrently running ingestion would race on the unique source_url.
_job_lock = threading.Lock()


def require_admin_token(
    x_admin_token: str = Header(default=""),
) -> None:
    expected = settings.admin_token
    if not expected or not secrets.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=401, detail="Invalid admin token.")


def _run_job(job_name: str, job) -> None:
    try:
        db = SessionLocal()
        try:
            stats = job(db)
        finally:
            db.close()
        logger.info("%s finished: %s", job_name, stats)
    except Exception:
        logger.exception("%s failed", job_name)
    finally:
        _job_lock.release()


def _start_job(
    background_tasks: BackgroundTasks,
    job_name: str,
    job,
) -> None:
    if not _job_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="An ingestion job is already running.",
        )
    # Background tasks keep the HTTP response fast enough for the HF Spaces
    # proxy and the scheduled GitHub Actions caller.
    background_tasks.add_task(_run_job, job_name, job)


@router.post(
    "/run",
    status_code=202,
    dependencies=[Depends(require_admin_token)],
)
def run_ingestion_route(background_tasks: BackgroundTasks):
    _start_job(background_tasks, "Ingestion run", run_ingestion)
    return {"status": "started"}


@router.get("/status")
def ingestion_status_route(db: Session = Depends(get_db)):
    return get_ingestion_status(db)


@router.post(
    "/backfill-vectors",
    status_code=202,
    dependencies=[Depends(require_admin_token)],
)
def backfill_vectors_route(background_tasks: BackgroundTasks):
    _start_job(background_tasks, "Vector backfill", backfill_vectors)
    return {"status": "started"}