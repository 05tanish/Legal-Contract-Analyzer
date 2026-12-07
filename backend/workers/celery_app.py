from celery import Celery
from celery.signals import setup_logging
from app.core.config import settings
from app.core.observability import configure_logging


@setup_logging.connect
def configure_celery_logging(**_kwargs):
    """Send worker logs to stdout using the same JSON schema as the API."""
    configure_logging()

celery = Celery(
    "legal_contract_worker",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL
)

celery.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    broker_connection_retry_on_startup=True,
)
