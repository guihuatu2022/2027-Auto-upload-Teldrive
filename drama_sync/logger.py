"""北京时间日志系统，带自动敏感信息脱敏保护。"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Iterable, List
from zoneinfo import ZoneInfo


def sanitize_text(text: str, secrets: Iterable[str]) -> str:
    """将文本中的敏感凭证替换为 ***REDACTED***。"""
    result = text
    for secret in secrets:
        if secret and secret in result:
            result = result.replace(secret, "***REDACTED***")
    return result


class RedactingFormatter(logging.Formatter):
    """使用指定时区时间戳并自动脱敏的日志格式化器。"""

    def __init__(self, fmt: str, tz_name: str = "Asia/Shanghai", secrets: Iterable[str] = ()) -> None:
        super().__init__(fmt)
        self.tz = ZoneInfo(tz_name)
        self.secrets: List[str] = [s for s in secrets if s]

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=self.tz)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return sanitize_text(rendered, self.secrets)


def setup_logger(
    log_dir: Path,
    date_str: str,
    tz_name: str = "Asia/Shanghai",
    secrets: Iterable[str] = (),
    dry_run: bool = False,
) -> logging.Logger:
    """初始化控制台与本地文件日志（本地日志目录受 .gitignore 保护）。"""
    logger = logging.getLogger("drama_sync")
    logger.setLevel(logging.INFO)
    for old_handler in list(logger.handlers):
        old_handler.close()
    logger.handlers.clear()
    logger.propagate = False

    formatter = RedactingFormatter(
        fmt="[%(asctime)s] [%(levelname)s] %(message)s",
        tz_name=tz_name,
        secrets=secrets,
    )

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    log_dir.mkdir(parents=True, exist_ok=True)
    log_name = f"dry_run_{date_str}.log" if dry_run else f"sync_{date_str}.log"
    file_handler = logging.FileHandler(log_dir / log_name, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger
