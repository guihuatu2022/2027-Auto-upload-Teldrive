"""按北京时间持久化的 TG 每日写入配额账本 (daily_quota.json) 与防封号红线控制。"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import AppConfig
from .utils import bytes_to_gb, format_dt, now_cst, today_str


class QuotaExceededStop(RuntimeError):
    """触及单日写入体积或文件数上限，需立即收工。"""


class QuotaLedger:
    """每日配额持久化账本（15 GB / 80 视频文件共享配额池）。"""

    def __init__(self, config: AppConfig, date_key: Optional[str] = None) -> None:
        self.config = config
        self.ledger_path: Path = config.quota_ledger_path
        self.date_key = date_key or today_str(config.tz_name)
        self.data: Dict[str, Any] = self._load_all()
        self.today: Dict[str, Any] = self._ensure_day(self.date_key)

    def _load_all(self) -> Dict[str, Any]:
        if self.ledger_path.is_file():
            try:
                loaded = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                pass
        return {"days": {}}

    def _ensure_day(self, date_key: str) -> Dict[str, Any]:
        days = self.data.setdefault("days", {})
        day = days.get(date_key)
        if not isinstance(day, dict):
            day = {
                "date": date_key,
                "written_bytes": 0,
                "written_files": 0,
                "aux_written_files": 0,
                "status": "idle",
                "stop_reason": "",
                "consecutive_failures": 0,
                "new_dramas": {},
                "updated_dramas": {},
                "legacy_migrated": {},
                "runs": [],
            }
            days[date_key] = day
        return day

    def save(self) -> None:
        """原子写入 daily_quota.json。"""
        # 仅保留最近 30 天记录避免账本无限膨胀
        days = self.data.get("days", {})
        if len(days) > 30:
            for old_key in sorted(days.keys())[:-30]:
                days.pop(old_key, None)

        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.ledger_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.ledger_path)

    @property
    def written_bytes(self) -> int:
        return int(self.today.get("written_bytes") or 0)

    @property
    def written_files(self) -> int:
        return int(self.today.get("written_files") or 0)

    @property
    def aux_written_files(self) -> int:
        return int(self.today.get("aux_written_files") or 0)

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.config.daily_max_bytes - self.written_bytes)

    @property
    def remaining_files(self) -> int:
        return max(0, self.config.daily_max_files - self.written_files)

    @property
    def written_gb(self) -> float:
        return bytes_to_gb(self.written_bytes)

    @property
    def gb_ratio_pct(self) -> float:
        return min(100.0, (self.written_bytes / self.config.daily_max_bytes) * 100.0)

    @property
    def files_ratio_pct(self) -> float:
        return min(100.0, (self.written_files / self.config.daily_max_files) * 100.0)

    def can_write(self, expected_bytes: int = 0, is_video: bool = True) -> Tuple[bool, str]:
        """写入前预判是否触及或即将超出每日 GB / 文件数红线。"""
        if is_video and self.written_files + 1 > self.config.daily_max_files:
            return (
                False,
                f"已达单日最大写入文件数红线 ({self.written_files}/{self.config.daily_max_files} 集)",
            )
        if self.written_bytes >= self.config.daily_max_bytes:
            return (
                False,
                f"已达单日最大写入体积红线 ({self.written_gb:.2f}/{self.config.daily_max_gb:.2f} GB)",
            )
        if expected_bytes > 0 and self.written_bytes + expected_bytes > self.config.daily_max_bytes:
            projected = bytes_to_gb(self.written_bytes + expected_bytes)
            return (
                False,
                f"下一文件预计使今日写入达 {projected:.2f} GB，将超出红线 ({self.config.daily_max_gb:.2f} GB)，提前安全收工",
            )
        return True, ""

    def record_write(
        self,
        tier: str,
        drama_title: str,
        file_bytes: int,
        ep_num: Optional[int] = None,
        is_video: bool = True,
        extra_name: Optional[str] = None,
        is_colocated: bool = False,
        persist: bool = True,
    ) -> None:
        """累加今日配额并记录逐部战果。"""
        self.today["written_bytes"] = self.written_bytes + max(0, int(file_bytes))
        if is_video:
            self.today["written_files"] = self.written_files + 1
        else:
            self.today["aux_written_files"] = self.aux_written_files + 1
        self.today["consecutive_failures"] = 0

        if tier == "new":
            bucket = self.today["new_dramas"].setdefault(
                drama_title, {"episodes": [], "extra_files": [], "bytes": 0}
            )
            bucket["bytes"] += file_bytes
            if ep_num is not None and ep_num not in bucket["episodes"]:
                bucket["episodes"].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)
        elif tier == "update":
            bucket = self.today["updated_dramas"].setdefault(
                drama_title,
                {"new_episodes": [], "migrated_episodes": [], "extra_files": [], "bytes": 0},
            )
            bucket["bytes"] += file_bytes
            target_key = "migrated_episodes" if is_colocated else "new_episodes"
            if ep_num is not None and ep_num not in bucket[target_key]:
                bucket[target_key].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)
        elif tier == "legacy":
            bucket = self.today["legacy_migrated"].setdefault(
                drama_title, {"episodes": [], "extra_files": [], "bytes": 0}
            )
            bucket["bytes"] += file_bytes
            if ep_num is not None and ep_num not in bucket["episodes"]:
                bucket["episodes"].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)

        if persist:
            self.save()

    def record_failure(self, persist: bool = True) -> int:
        count = int(self.today.get("consecutive_failures") or 0) + 1
        self.today["consecutive_failures"] = count
        if persist:
            self.save()
        return count

    def reset_failures(self, persist: bool = True) -> None:
        self.today["consecutive_failures"] = 0
        if persist:
            self.save()

    def mark_run_started(self, started_at: str, persist: bool = True) -> None:
        self.today["status"] = "running"
        self.today["last_started_at"] = started_at
        if persist:
            self.save()

    def mark_run_finished(
        self,
        status: str,
        stop_reason: str,
        started_at: str,
        ended_at: str,
        duration_sec: float,
        persist: bool = True,
    ) -> None:
        self.today["status"] = status
        self.today["stop_reason"] = stop_reason
        self.today["runs"].append(
            {
                "started_at": started_at,
                "ended_at": ended_at,
                "duration_sec": round(duration_sec, 2),
                "status": status,
                "stop_reason": stop_reason,
                "written_bytes": self.written_bytes,
                "written_files": self.written_files,
            }
        )
        if persist:
            self.save()

    def sleep_after_upload(self) -> None:
        """遵守 TG 防封号红线：每个文件写入完成后随机停顿 2~4 秒。"""
        delay = random.uniform(self.config.upload_delay_min, self.config.upload_delay_max)
        if delay > 0:
            time.sleep(delay)
