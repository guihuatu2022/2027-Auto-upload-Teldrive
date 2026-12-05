"""进程文件锁与运行状态管理（防重入、支持 SSH 断线后状态查询）。"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from .utils import format_dt, now_cst


class AlreadyRunningError(RuntimeError):
    """已有同步任务正在运行。"""


class ProcessLock:
    """基于 fcntl.flock 的非阻塞文件锁。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp: Optional[Any] = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.seek(0)
            holder = fp.read().strip()
            fp.close()
            raise AlreadyRunningError(
                f"检测到已有同步任务正在运行（锁文件：{self.lock_path}，持有信息：{holder or '未知'}），本次不重复启动。"
            ) from exc

        fp.seek(0)
        fp.truncate(0)
        fp.write(f"pid={os.getpid()} started_at={format_dt(now_cst())}\n")
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        finally:
            self._fp.close()
            self._fp = None


@contextmanager
def acquire_run_lock(lock_path: Path) -> Iterator[None]:
    """上下文管理器形式获取运行锁。"""
    lock = ProcessLock(lock_path)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def write_run_status(status_path: Path, payload: Dict[str, Any]) -> None:
    """原子更新本地运行状态快照（用于 detached 模式状态探测）。"""
    status_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = status_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(status_path)


def read_run_status(status_path: Path) -> Dict[str, Any]:
    """读取运行状态文件。"""
    if not status_path.is_file():
        return {}
    try:
        return json.loads(status_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
