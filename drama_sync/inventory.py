"""双盘联合盘点与去重总账 (manifest.json) 模块。"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .config import AppConfig
from .openlist_client import OpenListClient, OpenListEntry
from .utils import (
    drama_match_key,
    format_bytes,
    format_dt,
    is_video_filename,
    normalize_drama_title,
    now_cst,
    parse_episode_number,
)


@dataclass
class EpisodeFile:
    """网盘上的单个视频文件信息。"""

    name: str
    remote_path: str
    size: int
    ep_num: Optional[int]


@dataclass
class DiskDramaSide:
    """某部剧在单个网盘侧的存储快照。"""

    folder_name: str
    folder_path: str
    is_ended: Optional[bool]
    canonical_title: str = ""
    match_key: str = ""
    episodes: Dict[int, EpisodeFile] = field(default_factory=dict)
    extra_videos: List[EpisodeFile] = field(default_factory=list)
    aux_files: List[OpenListEntry] = field(default_factory=list)
    total_bytes: int = 0

    @property
    def video_count(self) -> int:
        return len(self.episodes) + len(self.extra_videos)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "folder_name": self.folder_name,
            "folder_path": self.folder_path,
            "is_ended": self.is_ended,
            "episodes": sorted(self.episodes.keys()),
            "extra_videos": [v.name for v in self.extra_videos],
            "aux_files": [a.name for a in self.aux_files],
            "video_count": self.video_count,
            "total_bytes": self.total_bytes,
        }


@dataclass
class ManifestDrama:
    """双盘合并后的单部短剧总账条目。"""

    canonical_title: str
    match_key: str = ""
    teldrive: Optional[DiskDramaSide] = None
    legacy: Optional[DiskDramaSide] = None

    @property
    def owned(self) -> bool:
        return self.teldrive is not None or self.legacy is not None

    @property
    def all_episode_nums(self) -> Set[int]:
        nums: Set[int] = set()
        if self.teldrive:
            nums.update(self.teldrive.episodes.keys())
        if self.legacy:
            nums.update(self.legacy.episodes.keys())
        return nums

    @property
    def max_episode(self) -> int:
        nums = self.all_episode_nums
        return max(nums) if nums else 0

    @property
    def is_ended(self) -> Optional[bool]:
        if self.teldrive and self.teldrive.is_ended is not None:
            return self.teldrive.is_ended
        if self.legacy and self.legacy.is_ended is not None:
            return self.legacy.is_ended
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "canonical_title": self.canonical_title,
            "match_key": self.match_key,
            "owned": self.owned,
            "is_ended": self.is_ended,
            "all_episodes": sorted(self.all_episode_nums),
            "teldrive": self.teldrive.to_dict() if self.teldrive else None,
            "legacy": self.legacy.to_dict() if self.legacy else None,
        }


@dataclass
class InventorySnapshot:
    """双盘盘点快照。"""

    scanned_at: str
    target_dir: str
    legacy_dir: str
    dramas: Dict[str, ManifestDrama] = field(default_factory=dict)

    @property
    def teldrive_drama_count(self) -> int:
        return sum(1 for d in self.dramas.values() if d.teldrive is not None)

    @property
    def teldrive_episode_count(self) -> int:
        return sum(d.teldrive.video_count for d in self.dramas.values() if d.teldrive is not None)

    @property
    def legacy_drama_count(self) -> int:
        return sum(1 for d in self.dramas.values() if d.legacy is not None and d.legacy.video_count > 0)

    @property
    def legacy_episode_count(self) -> int:
        return sum(d.legacy.video_count for d in self.dramas.values() if d.legacy is not None)

    @property
    def legacy_total_bytes(self) -> int:
        return sum(d.legacy.total_bytes for d in self.dramas.values() if d.legacy is not None)

    def has_drama(self, title_or_key: str) -> bool:
        key = drama_match_key(title_or_key)
        return key in self.dramas or title_or_key in self.dramas

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scanned_at": self.scanned_at,
            "target_dir": self.target_dir,
            "legacy_dir": self.legacy_dir,
            "summary": {
                "total_unique_dramas": len(self.dramas),
                "teldrive_dramas": self.teldrive_drama_count,
                "teldrive_videos": self.teldrive_episode_count,
                "legacy_remaining_dramas": self.legacy_drama_count,
                "legacy_remaining_videos": self.legacy_episode_count,
                "legacy_remaining_bytes": self.legacy_total_bytes,
                "legacy_remaining_human": format_bytes(self.legacy_total_bytes),
            },
            "dramas": {
                drama.canonical_title: drama.to_dict()
                for drama in sorted(self.dramas.values(), key=lambda d: d.canonical_title)
            },
        }


def _scan_side_root(
    client: OpenListClient,
    root_dir: str,
    logger: logging.Logger,
    side_label: str,
) -> Dict[str, DiskDramaSide]:
    """扫描单侧网盘根目录下的全部短剧文件夹与分集文件。"""
    logger.info("正在扫描 %s 目录: %s", side_label, root_dir)
    root_entries = client.list_dir(root_dir)
    folders = [entry for entry in root_entries if entry.is_dir]
    logger.info("%s 目录下发现 %d 个剧集文件夹，开始逐个盘点分集...", side_label, len(folders))

    result: Dict[str, DiskDramaSide] = {}
    for folder in folders:
        folder_path = f"{root_dir.rstrip('/')}/{folder.name}"
        canonical_title, is_ended = normalize_drama_title(folder.name)
        mkey = drama_match_key(folder.name)
        # 根目录用配置决定是否强刷，500+ 子目录默认复用 OpenList 缓存大幅提速
        children = client.list_dir(folder_path, refresh=False)

        side = result.get(mkey)
        if side is None:
            side = DiskDramaSide(
                folder_name=folder.name,
                folder_path=folder_path,
                is_ended=is_ended,
                canonical_title=canonical_title,
                match_key=mkey,
            )
            result[mkey] = side
        elif side.is_ended is None and is_ended is not None:
            side.is_ended = is_ended

        for child in children:
            if child.is_dir:
                continue
            child_path = f"{folder_path}/{child.name}"
            if is_video_filename(child.name):
                ep_num = parse_episode_number(child.name)
                ep_file = EpisodeFile(
                    name=child.name,
                    remote_path=child_path,
                    size=child.size,
                    ep_num=ep_num,
                )
                if ep_num is not None:
                    existing = side.episodes.get(ep_num)
                    if existing is None or ep_file.size > existing.size:
                        side.episodes[ep_num] = ep_file
                else:
                    side.extra_videos.append(ep_file)
                side.total_bytes += child.size
            else:
                side.aux_files.append(child)
                side.total_bytes += child.size

    return result


def build_dual_inventory(
    client: OpenListClient,
    config: AppConfig,
    logger: logging.Logger,
    save_manifest: bool = True,
) -> InventorySnapshot:
    """联合扫描目标盘与老存货盘，合并生成去重总账 manifest.json。"""
    teldrive_map = _scan_side_root(client, config.openlist_target_dir, logger, "目标归档盘(TG)")
    legacy_map = _scan_side_root(client, config.openlist_legacy_dir, logger, "存量待迁移盘(OneDrive)")

    all_keys = sorted(set(teldrive_map.keys()) | set(legacy_map.keys()))
    dramas: Dict[str, ManifestDrama] = {}
    for mkey in all_keys:
        tel_side = teldrive_map.get(mkey)
        leg_side = legacy_map.get(mkey)
        canonical = (
            (tel_side.canonical_title if tel_side else "")
            or (leg_side.canonical_title if leg_side else "")
            or mkey
        )
        dramas[mkey] = ManifestDrama(
            canonical_title=canonical,
            match_key=mkey,
            teldrive=tel_side,
            legacy=leg_side,
        )

    snapshot = InventorySnapshot(
        scanned_at=format_dt(now_cst(config.tz_name)),
        target_dir=config.openlist_target_dir,
        legacy_dir=config.openlist_legacy_dir,
        dramas=dramas,
    )

    logger.info(
        "双盘盘点完成：去重总剧数 %d 部｜目标盘 %d 部 (%d 集)｜待迁移盘 %d 部 (%d 集, %s)",
        len(snapshot.dramas),
        snapshot.teldrive_drama_count,
        snapshot.teldrive_episode_count,
        snapshot.legacy_drama_count,
        snapshot.legacy_episode_count,
        format_bytes(snapshot.legacy_total_bytes),
    )

    if save_manifest:
        save_manifest_file(config.manifest_path, snapshot)
        logger.info("已更新双盘去重总账: %s", config.manifest_path)

    return snapshot


def save_manifest_file(manifest_path: Path, snapshot: InventorySnapshot) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(manifest_path)
