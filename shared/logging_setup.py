"""로깅 설정 - 콘솔 + 날짜별 회전 로그 파일(logs/<name>.log)."""

import logging
import os
from logging.handlers import TimedRotatingFileHandler

from shared.config import LOG_DIR, LOG_RETENTION_DAYS

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_configured = False


def setup_logging(name: str, level: int = logging.INFO, console: bool = True) -> None:
    """루트 로거에 콘솔/파일 핸들러를 한 번만 등록한다."""
    global _configured
    if _configured:
        return
    _configured = True

    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            os.path.join(LOG_DIR, f"{name}.log"),
            when="midnight",
            backupCount=LOG_RETENTION_DAYS,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as e:
        root.warning(f"로그 파일을 열 수 없어 콘솔 로그만 사용합니다: {e}")

    # 외부 라이브러리의 과도한 로그 억제
    for noisy in ("httpx", "chromadb", "urllib3", "sentence_transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
