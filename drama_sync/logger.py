"""北京时间日志系统，带自动敏感信息脱敏保护。"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, List
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

_URL_RE = re.compile(r"https?://[^\s\)\]>\"']+", re.IGNORECASE)
_HOST_KV_RE = re.compile(r"(host\s*=\s*['\"]?)([^'\",\s\)]+)(['\"]?)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def sanitize_text(text: str, secrets: Iterable[str]) -> str:
    """将文本中的敏感凭证（含 URL 编码变体）替换为 ***REDACTED***。"""
    result = text
    for secret in secrets:
        if not secret:
            continue
        if secret in result:
            result = result.replace(secret, "***REDACTED***")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret and encoded in result:
            result = result.replace(encoded, "***REDACTED***")
    return result


def sanitize_public_text(
    text: str,
    secrets: Iterable[str] = (),
    urls_or_hosts: Iterable[str] = (),
    emails: Iterable[str] = (),
) -> str:
    """面向公开仓库的强脱敏：除密钥外，额外屏蔽接口域名、主机名、URL 与邮箱地址。"""
    result = sanitize_text(text, secrets)

    host_candidates: List[str] = []
    for item in urls_or_hosts:
        raw = (item or "").strip()
        if not raw:
            continue
        if raw in result:
            result = result.replace(raw, "***REDACTED_URL***")
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        if parsed.netloc:
            host_candidates.append(parsed.netloc)
        if parsed.hostname:
            host_candidates.append(parsed.hostname)

    for host in sorted(set(h for h in host_candidates if h and len(h) >= 3), key=len, reverse=True):
        if host in result:
            result = result.replace(host, "***REDACTED_HOST***")

    for addr in emails:
        clean = (addr or "").strip()
        if clean and clean in result:
            result = result.replace(clean, "***REDACTED_EMAIL***")

    result = _URL_RE.sub("***REDACTED_URL***", result)
    result = _HOST_KV_RE.sub(r"\1***REDACTED_HOST***\3", result)
    result = _EMAIL_RE.sub("***REDACTED_EMAIL***", result)
    return result


def cleanup_old_logs(log_dir: Path, keep_days: int = 14) -> int:
    """清理超过指定天数的历史本地日志与邮件预览文件，避免占满 VPS 磁盘。"""
    if keep_days <= 0 or not log_dir.is_dir():
        return 0
    cutoff = time.time() - (keep_days * 86400)
    removed = 0
    for entry in log_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.suffix not in {".log", ".html"}:
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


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
    cleanup_old_logs(log_dir, keep_days=14)
    log_name = f"dry_run_{date_str}.log" if dry_run else f"sync_{date_str}.log"
    file_handler = logging.FileHandler(log_dir / log_name, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger
