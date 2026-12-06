"""通用工具函数：北京时间、剧名清洗、集数解析、磁盘与格式化工具。"""

from __future__ import annotations

import os
import re
import shutil
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".ts",
    ".flv",
    ".mov",
    ".avi",
    ".m4v",
    ".webm",
}

_STATUS_SUFFIX_PATTERNS = [
    re.compile(r"[\[\(（【]\s*(连载中|已完结|更新中|完结|连载|全集|全\d+集)\s*[\]\)）】]", re.IGNORECASE),
    re.compile(r"(?:^|\s)[-_]?\s*(连载中|已完结|更新中)\s*$", re.IGNORECASE),
]

_ENDED_HINTS = re.compile(r"(已完结|完结|全集|全\d+集)", re.IGNORECASE)
_ONGOING_HINTS = re.compile(r"(连载中|更新中|连载)", re.IGNORECASE)

_EP_EXPLICIT_PATTERNS = [
    re.compile(r"第\s*0*(\d+)\s*[集话期章节]"),
    re.compile(r"\bEP?\s*0*(\d+)\b", re.IGNORECASE),
]

_EP_FALLBACK_PATTERN = re.compile(r"(?:^|[_\-\s\.])0*(\d{1,4})(?=\.[a-zA-Z0-9]+$|$)")
_NON_EPISODE_NUMBERS = {360, 480, 540, 720, 1080, 1440, 2160, 4320}


def now_cst(tz_name: str = "Asia/Shanghai") -> datetime:
    """获取指定时区当前时间（默认北京时间）。"""
    return datetime.now(ZoneInfo(tz_name))


def today_str(tz_name: str = "Asia/Shanghai") -> str:
    """获取指定时区当前日期 YYYY-MM-DD。"""
    return now_cst(tz_name).strftime("%Y-%m-%d")


def format_dt(dt: datetime) -> str:
    """格式化日期时间为 YYYY-MM-DD HH:MM:SS。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: float) -> str:
    """将秒数格式化为可读中文耗时。"""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}小时{minutes}分{secs}秒"
    if minutes > 0:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


_FULLWIDTH_BRACKETS = str.maketrans(
    {
        "（": "(",
        "）": ")",
        "【": "[",
        "】": "]",
        "［": "[",
        "］": "]",
        "：": ":",
        "，": ",",
        "！": "!",
        "？": "?",
        "　": " ",
    }
)


def unify_punctuation(text: str) -> str:
    """统一全角/半角标点符号并折叠多余空白字符。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = normalized.translate(_FULLWIDTH_BRACKETS)
    return re.sub(r"\s+", " ", normalized).strip()


def normalize_drama_title(raw_name: str) -> Tuple[str, Optional[bool]]:
    """清洗剧集文件夹名中的状态后缀和多余空格，返回 (正式剧名, 是否已完结或None)。"""
    name = unify_punctuation(raw_name)
    is_ended: Optional[bool] = None
    if _ENDED_HINTS.search(name):
        is_ended = True
    elif _ONGOING_HINTS.search(name):
        is_ended = False

    cleaned = name
    for pattern in _STATUS_SUFFIX_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_\t\r\n")
    if not cleaned:
        cleaned = name
    return cleaned, is_ended


def drama_match_key(raw_name: str) -> str:
    """生成用于双盘去重与源站反查的标准化比对键（剥离状态标签并统一全角/半角标点）。"""
    cleaned, _ = normalize_drama_title(raw_name)
    key = unify_punctuation(cleaned).lower()
    # 剥离标点差异与空格，保留中英文及数字
    key = re.sub(r"[\s\-_·•.:,;!?()\[\]{}'\"`~、。，《》〈〉「」『』]+", "", key)
    return key or unify_punctuation(cleaned).lower()


def format_target_folder_name(
    canonical_title: str,
    is_ended: Optional[bool],
    default_ended: bool = False,
) -> str:
    """生成规范的目标归档文件夹名称：严格为 `<正式剧名> [连载中]` 或 `<正式剧名> [已完结]`。"""
    ended = default_ended if is_ended is None else is_ended
    suffix = "[已完结]" if ended else "[连载中]"
    return f"{canonical_title} {suffix}"


def is_video_filename(filename: str) -> bool:
    """判断文件名是否为支持的视频文件。"""
    return Path(filename).suffix.lower() in VIDEO_EXTENSIONS


def parse_episode_number(filename: str) -> Optional[int]:
    """从文件名或标题中提取集数编号，无法识别返回 None。"""
    stem = Path(filename).name
    for pattern in _EP_EXPLICIT_PATTERNS:
        match = pattern.search(stem)
        if match:
            try:
                num = int(match.group(1))
                if num > 0:
                    return num
            except ValueError:
                continue

    # 仅数字兜底匹配时过滤明显的年份（1900~2099）及常见分辨率数字
    match = _EP_FALLBACK_PATTERN.search(stem)
    if match:
        try:
            num = int(match.group(1))
            if num <= 0:
                return None
            if 1900 <= num <= 2099 or num in _NON_EPISODE_NUMBERS:
                return None
            return num
        except ValueError:
            return None
    return None


def format_episode_filename(ep_num: int, ext: str = ".mp4", total_hint: int = 0) -> str:
    """生成统一的三位前导零视频分集文件名，如 第001集.mp4、第099集.mp4、第100集.mp4。"""
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    if not clean_ext or clean_ext == ".":
        clean_ext = ".mp4"
    return f"第{ep_num:03d}集{clean_ext.lower()}"


def format_episode_ranges(episodes: Iterable[int]) -> str:
    """将离散集数列表压缩为易读区间文本，如 第1~5集, 第8集。"""
    nums = sorted(set(int(x) for x in episodes if int(x) > 0))
    if not nums:
        return "无"
    ranges: List[str] = []
    start = prev = nums[0]
    for num in nums[1:]:
        if num == prev + 1:
            prev = num
        else:
            ranges.append(f"第{start}集" if start == prev else f"第{start}~{prev}集")
            start = prev = num
    ranges.append(f"第{start}集" if start == prev else f"第{start}~{prev}集")
    return ", ".join(ranges)


def bytes_to_gb(num_bytes: int) -> float:
    return num_bytes / (1024 ** 3)


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 ** 2:
        return f"{num_bytes / 1024:.2f} KB"
    if num_bytes < 1024 ** 3:
        return f"{num_bytes / (1024 ** 2):.2f} MB"
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def dir_size_bytes(path: Path) -> int:
    """统计本地目录当前已占用字节数。"""
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            fp = Path(root) / name
            try:
                total += fp.stat().st_size
            except OSError:
                continue
    return total


def free_disk_bytes(path: Path) -> int:
    """查询目录所在磁盘可用空间字节数。"""
    target = path if path.exists() else path.parent
    target.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(target).free


def safe_filename(name: str) -> str:
    """清洗本地临时文件名中的非法路径字符。"""
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "unnamed"
