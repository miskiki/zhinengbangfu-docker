import logging
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler

from app.config import settings


request_id = ContextVar("request_id", default="-")


class RequestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


def configure_logging() -> None:
    logger = logging.getLogger("app")
    if logger.handlers:
        return

    directory = settings.STORAGE_ROOT / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s"
    )
    handlers = (
        logging.StreamHandler(),
        RotatingFileHandler(
            directory / "backend.log", maxBytes=5 * 1024 * 1024, backupCount=4, encoding="utf-8"
        ),
    )
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(RequestLogFilter())
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def close_logging() -> None:
    logger = logging.getLogger("app")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
