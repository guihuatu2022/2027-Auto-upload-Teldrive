"""三层优先级同步引擎：连载追更与合拢 -> 老存货搬运 -> 按余量补新剧。"""

from __future__ import annotations

import json
import logging
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .config import AppConfig
from .inventory import (
    DiskDramaSide,
    EpisodeFile,
    InventorySnapshot,
    ManifestDrama,
    build_dual_inventory,
    save_manifest_file,
)
from .lock import write_run_status
from .openlist_client import OpenListClient, OpenListEntry, OpenListError, RateLimitCircuitBreakerError
from .quota import QuotaExceededStop, QuotaLedger
from .source_api import (
    QuotaPrecheckExceededError,
    SourceApiClient,
    SourceApiError,
    SourceDrama,
    SourceEpisode,
    SourceRateLimitError,
)
from .utils import (
    bytes_to_gb,
    dir_size_bytes,
    drama_match_key,
    format_bytes,
    format_dt,
    format_duration,
    format_episode_filename,
    format_episode_ranges,
    format_target_folder_name,
    free_disk_bytes,
    now_cst,
    safe_filename,
)


def render_drama_readme(
    title: str,
    is_ended: Optional[bool],
    total_episodes: int,
    rating: str = "",
    tags: Optional[List[str]] = None,
    updated_at: str = "",
    description: str = "",
    default_ended: bool = False,
    tz_name: str = "Asia/Shanghai",
) -> str:
    """生成与 Teldrive[短剧] 样式一致的卡片式 README.md。"""
    ended_flag = default_ended if is_ended is None else is_ended
    status_label = "已完结" if ended_flag else "连载中"
    rating_text = rating.strip() if rating and rating.strip() else "暂无评分"
    tags_text = "、".join(t for t in (tags or []) if t.strip()) or "短剧"
    update_text = updated_at.strip() if updated_at and updated_at.strip() else format_dt(now_cst(tz_name))
    desc_text = description.strip() if description and description.strip() else "暂无剧情简介。"

    return (
        f"# 《{title}》\n\n"
        f"![封面](./poster.jpg)\n\n"
        f"| 项目 | 信息 |\n"
        f"| :--- | :--- |\n"
        f"| **连载状态** | {status_label} |\n"
        f"| **总集数** | {total_episodes} 集 |\n"
        f"| **评分** | {rating_text} |\n"
        f"| **分类/标签** | {tags_text} |\n"
        f"| **更新时间** | {update_text} |\n\n"
        f"## 剧情简介\n\n"
        f"{desc_text}\n"
    )


@dataclass
class RunExecutionResult:
    """单次执行或演习的汇总结果（供日志归档、邮件战报与终端输出使用）。"""

    date_str: str
    started_at: str
    ended_at: str
    duration_sec: float
    dry_run: bool
    status: str  # completed | quota_reached | circuit_broken | error | dry_run
    stop_reason: str

    # 双盘库存快照
    teldrive_dramas_before: int = 0
    teldrive_videos_before: int = 0
    legacy_dramas_before: int = 0
    legacy_videos_before: int = 0
    legacy_bytes_before: int = 0

    teldrive_dramas_after: int = 0
    teldrive_videos_after: int = 0
    legacy_dramas_after: int = 0
    legacy_videos_after: int = 0
    legacy_bytes_after: int = 0

    # 本次运行战果（实际写入或演习计划）
    run_written_bytes: int = 0
    run_written_files: int = 0
    run_aux_files: int = 0

    # 当日累计配额（含同日早些时候的运行）
    day_written_bytes: int = 0
    day_written_files: int = 0
    daily_max_bytes: int = 0
    daily_max_files: int = 0

    # 明细
    new_dramas: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    updated_dramas: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    legacy_migrated: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    dedup_cleaned: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    dry_run_plan_lines: List[str] = field(default_factory=list)
    api_probe_report: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_alert(self) -> bool:
        return self.status in {"circuit_broken", "error"}

    @property
    def duration_human(self) -> str:
        return format_duration(self.duration_sec)


class DiskProtectionError(RuntimeError):
    """本地临时缓存空间触发安全线。"""


class SyncEngine:
    """短剧双盘去重、迁移与追更核心调度器。"""

    def __init__(
        self,
        config: AppConfig,
        openlist: OpenListClient,
        source_api: Optional[SourceApiClient],
        quota: QuotaLedger,
        logger: logging.Logger,
    ) -> None:
        self.config = config
        self.openlist = openlist
        self.source_api = source_api
        self.quota = quota
        self.logger = logger

    def _cleanup_stale_cache(self) -> None:
        if not self.config.cache_dir.exists():
            return
        for item in self.config.cache_dir.iterdir():
            try:
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
            except OSError:
                pass

    def _ensure_local_disk_safe(self, needed_bytes: int = 0) -> None:
        cache_used = dir_size_bytes(self.config.cache_dir)
        if cache_used >= self.config.local_cache_max_bytes:
            self._cleanup_stale_cache()
            cache_used = dir_size_bytes(self.config.cache_dir)
            if cache_used >= self.config.local_cache_max_bytes:
                raise DiskProtectionError(
                    f"本地临时缓存目录已占用 {format_bytes(cache_used)}，达到上限 {self.config.local_cache_max_gb:.1f} GB，暂停下载等待清理。"
                )

        free_bytes = free_disk_bytes(self.config.cache_dir)
        min_headroom = max(512 * 1024 * 1024, needed_bytes + 256 * 1024 * 1024)
        if free_bytes < min_headroom:
            raise DiskProtectionError(
                f"VPS 磁盘剩余空间不足（剩余 {format_bytes(free_bytes)}），已触发安全保护停止下载。"
            )

    def _resolve_target_folder(
        self,
        canonical_title: str,
        teldrive_side: Optional[DiskDramaSide],
        is_ended: Optional[bool],
        created_folders: Dict[str, str],
        default_ended: bool = False,
        dry_run: bool = False,
        create_remote: bool = True,
    ) -> str:
        """确定目标网盘上的剧集文件夹路径，并在完结状态变化时自动重命名文件夹。"""
        desired_name = format_target_folder_name(canonical_title, is_ended, default_ended=default_ended)
        if teldrive_side is not None:
            should_rename = False
            if teldrive_side.folder_name != desired_name:
                if is_ended is True and not teldrive_side.folder_name.endswith("[已完结]"):
                    should_rename = True
                elif not (
                    teldrive_side.folder_name.endswith("[连载中]")
                    or teldrive_side.folder_name.endswith("[已完结]")
                ):
                    should_rename = True

            if should_rename and not dry_run:
                old_path = teldrive_side.folder_path
                new_path = f"{self.config.openlist_target_dir.rstrip('/')}/{desired_name}"
                try:
                    self.openlist.rename(old_path, desired_name)
                    self.logger.info("[目录状态同步] 已自动重命名文件夹: %s -> %s", teldrive_side.folder_name, desired_name)
                    teldrive_side.folder_name = desired_name
                    teldrive_side.folder_path = new_path
                    if is_ended is not None:
                        teldrive_side.is_ended = is_ended
                    for ep_file in teldrive_side.episodes.values():
                        ep_file.remote_path = f"{new_path}/{ep_file.name}"
                    for extra_vid in teldrive_side.extra_videos:
                        extra_vid.remote_path = f"{new_path}/{extra_vid.name}"
                except OpenListError as exc:
                    self.logger.warning("重命名目录 %s -> %s 失败（沿用原目录）: %s", old_path, desired_name, exc)
            return teldrive_side.folder_path

        mkey = drama_match_key(canonical_title)
        if mkey in created_folders:
            return created_folders[mkey]

        folder_path = f"{self.config.openlist_target_dir.rstrip('/')}/{desired_name}"
        if not dry_run and create_remote:
            self.openlist.mkdir(folder_path)
            created_folders[mkey] = folder_path
        elif dry_run:
            created_folders[mkey] = folder_path
        return folder_path

    def _upload_and_verify(
        self,
        local_file: Path,
        remote_path: str,
        expected_size: int,
        ignore_exist_failure: bool = False,
    ) -> None:
        try:
            self.openlist.put_file(remote_path, local_file)
            if not self.openlist.verify_remote_file(remote_path, expected_size=expected_size):
                raise OpenListError(f"上传校验失败，目标端文件不存在或大小不一致: {remote_path}")
        except RateLimitCircuitBreakerError:
            raise
        except OpenListError as exc:
            msg_low = str(exc).lower()
            if ignore_exist_failure and ("exist" in msg_low or "已存在" in str(exc)):
                raise
            failures = self.quota.record_failure(persist=True)
            if failures >= self.config.circuit_breaker_max_failures:
                raise RateLimitCircuitBreakerError(
                    f"连续上传失败达 {failures} 次，触发熔断停止今日任务。最后错误: {exc}"
                ) from exc
            raise

    def _ensure_snapshot_teldrive(
        self,
        snapshot: Optional[InventorySnapshot],
        drama_title: str,
        target_folder: str,
        is_ended: Optional[bool],
    ) -> Optional[DiskDramaSide]:
        if snapshot is None:
            return None
        mkey = drama_match_key(drama_title)
        drama_entry = snapshot.dramas.get(mkey)
        if drama_entry is None:
            drama_entry = ManifestDrama(canonical_title=drama_title, match_key=mkey)
            snapshot.dramas[mkey] = drama_entry
        if drama_entry.teldrive is None:
            drama_entry.teldrive = DiskDramaSide(
                folder_name=Path(target_folder).name,
                folder_path=target_folder,
                is_ended=is_ended,
                canonical_title=drama_title,
                match_key=mkey,
            )
        return drama_entry.teldrive

    @staticmethod
    def _remove_from_legacy_snapshot(
        snapshot: Optional[InventorySnapshot],
        drama_title: str,
        ep_num: Optional[int],
        file_name: str,
        file_size: int,
        is_aux: bool = False,
    ) -> None:
        if snapshot is None:
            return
        drama_entry = snapshot.dramas.get(drama_match_key(drama_title))
        if not drama_entry or not drama_entry.legacy:
            return
        leg = drama_entry.legacy
        if is_aux:
            leg.aux_files = [a for a in leg.aux_files if a.name != file_name]
        elif ep_num is not None and ep_num in leg.episodes:
            leg.episodes.pop(ep_num, None)
        else:
            leg.extra_videos = [v for v in leg.extra_videos if v.name != file_name]
        leg.total_bytes = max(0, leg.total_bytes - max(0, file_size))

    def _migrate_one_legacy_file(
        self,
        ep_file: EpisodeFile,
        target_folder: str,
        target_filename: str,
        drama_title: str,
        legacy_folder_path: str,
        tier: str,
        is_colocated: bool,
        existing_teldrive_eps: Dict[int, EpisodeFile],
        result: RunExecutionResult,
        snapshot: Optional[InventorySnapshot] = None,
    ) -> None:
        """搬运单个 OneDrive 文件到 Teldrive，并在校验成功后删除 OneDrive 源文件。"""
        # 若目标盘已有同集且大小一致，直接去重清理 OneDrive 副本
        if ep_file.ep_num is not None and ep_file.ep_num in existing_teldrive_eps:
            existing = existing_teldrive_eps[ep_file.ep_num]
            if existing.size > 0 and (ep_file.size <= 0 or existing.size == ep_file.size):
                if self.openlist.verify_remote_file(existing.remote_path, expected_size=existing.size):
                    self.openlist.remove(legacy_folder_path, [ep_file.name])
                    self._remove_from_legacy_snapshot(
                        snapshot, drama_title, ep_file.ep_num, ep_file.name, ep_file.size, is_aux=False
                    )
                    msg = f"{drama_title} - {ep_file.name}（目标盘已存在，清理重复源文件）"
                    result.dedup_cleaned.append(msg)
                    self.logger.info("目标盘已存在 %s，已清理 OneDrive 冗余文件: %s", existing.remote_path, ep_file.name)
                    return

        ok, reason = self.quota.can_write(expected_bytes=ep_file.size, is_video=True)
        if not ok:
            raise QuotaExceededStop(reason)

        self._ensure_local_disk_safe(needed_bytes=ep_file.size)
        local_temp = self.config.cache_dir / safe_filename(f"legacy_{drama_title}_{target_filename}")
        remote_target_path = f"{target_folder.rstrip('/')}/{target_filename}"

        try:
            self.logger.info("[搬运] 从 OneDrive 下载: %s (%s)", ep_file.remote_path, format_bytes(ep_file.size))
            downloaded = self.openlist.download_file(ep_file.remote_path, local_temp, expected_size=ep_file.size or None)
            self._upload_and_verify(local_temp, remote_target_path, expected_size=downloaded)
            self.openlist.remove(legacy_folder_path, [ep_file.name])
        finally:
            if local_temp.exists():
                local_temp.unlink(missing_ok=True)

        tel_side = self._ensure_snapshot_teldrive(snapshot, drama_title, target_folder, None)
        if tel_side is not None:
            new_ep = EpisodeFile(name=target_filename, remote_path=remote_target_path, size=downloaded, ep_num=ep_file.ep_num)
            if ep_file.ep_num is not None:
                tel_side.episodes[ep_file.ep_num] = new_ep
            else:
                tel_side.extra_videos.append(new_ep)
            tel_side.total_bytes += downloaded
        self._remove_from_legacy_snapshot(snapshot, drama_title, ep_file.ep_num, ep_file.name, ep_file.size, is_aux=False)

        self.quota.record_write(
            tier=tier,
            drama_title=drama_title,
            file_bytes=downloaded,
            ep_num=ep_file.ep_num,
            is_video=True,
            extra_name=None if ep_file.ep_num is not None else ep_file.name,
            is_colocated=is_colocated,
            persist=True,
        )
        result.run_written_bytes += downloaded
        result.run_written_files += 1
        self._record_result_item(
            result=result,
            tier=tier,
            drama_title=drama_title,
            file_bytes=downloaded,
            ep_num=ep_file.ep_num,
            extra_name=None if ep_file.ep_num is not None else ep_file.name,
            is_colocated=is_colocated,
        )
        self.logger.info(
            "[搬运成功] %s -> %s (%s)｜今日累计: %.2f/%.2f GB (%d/%d 集)",
            ep_file.name,
            remote_target_path,
            format_bytes(downloaded),
            self.quota.written_gb,
            self.config.daily_max_gb,
            self.quota.written_files,
            self.config.daily_max_files,
        )
        self.quota.sleep_after_upload()

    def _migrate_aux_files(
        self,
        legacy_side: DiskDramaSide,
        target_folder: str,
        drama_title: str,
        tier: str,
        is_colocated: bool,
        existing_teldrive_aux: Dict[str, OpenListEntry],
        result: RunExecutionResult,
        snapshot: Optional[InventorySnapshot] = None,
    ) -> None:
        if not self.config.migrate_aux_files:
            return
        for aux in list(legacy_side.aux_files):
            remote_target_path = f"{target_folder.rstrip('/')}/{aux.name}"
            existing_entry = existing_teldrive_aux.get(aux.name)
            if existing_entry is not None:
                size_ok = existing_entry.size > 0 and (aux.size <= 0 or existing_entry.size == aux.size)
                if size_ok and self.openlist.verify_remote_file(remote_target_path, expected_size=existing_entry.size):
                    self.openlist.remove(legacy_side.folder_path, [aux.name])
                    self._remove_from_legacy_snapshot(snapshot, drama_title, None, aux.name, aux.size, is_aux=True)
                    continue
            ok, reason = self.quota.can_write(expected_bytes=aux.size, is_video=False)
            if not ok:
                raise QuotaExceededStop(reason)
            self._ensure_local_disk_safe(needed_bytes=aux.size)
            local_temp = self.config.cache_dir / safe_filename(f"aux_{drama_title}_{aux.name}")
            try:
                downloaded = self.openlist.download_file(
                    f"{legacy_side.folder_path}/{aux.name}", local_temp, expected_size=aux.size or None
                )
                if existing_entry is not None:
                    try:
                        self.openlist.remove(target_folder, [aux.name])
                    except OpenListError:
                        pass
                self._upload_and_verify(local_temp, remote_target_path, expected_size=downloaded)
                self.openlist.remove(legacy_side.folder_path, [aux.name])
            finally:
                if local_temp.exists():
                    local_temp.unlink(missing_ok=True)

            self._remove_from_legacy_snapshot(snapshot, drama_title, None, aux.name, aux.size, is_aux=True)

            self.quota.record_write(
                tier=tier,
                drama_title=drama_title,
                file_bytes=downloaded,
                ep_num=None,
                is_video=False,
                extra_name=aux.name,
                is_colocated=is_colocated,
                persist=True,
            )
            result.run_written_bytes += downloaded
            result.run_aux_files += 1
            self.quota.sleep_after_upload()

    def _try_remove_empty_legacy_folder(self, legacy_side: DiskDramaSide) -> None:
        try:
            remaining = self.openlist.list_dir(legacy_side.folder_path, refresh=True)
            if not remaining:
                self.openlist.remove(self.config.openlist_legacy_dir, [legacy_side.folder_name])
                self.logger.info("已清理空的 OneDrive 存量目录: %s", legacy_side.folder_path)
        except OpenListError as exc:
            self.logger.warning("检查/清理 OneDrive 目录 %s 时忽略非致命异常: %s", legacy_side.folder_path, exc)

    def _download_and_upload_source_episode(
        self,
        drama: SourceDrama,
        ep: SourceEpisode,
        target_folder: str,
        tier: str,
        result: RunExecutionResult,
        snapshot: Optional[InventorySnapshot] = None,
        before_upload: Optional[Callable[[], None]] = None,
    ) -> bool:
        assert self.source_api is not None
        ok, reason = self.quota.can_write(expected_bytes=ep.size_bytes, is_video=True)
        if not ok:
            raise QuotaExceededStop(reason)

        play_url = self.source_api.resolve_episode_url(drama, ep)
        if not play_url:
            warn = f"{drama.canonical_title} 第{ep.episode_num}集 未获取到有效播放地址，已跳过"
            result.warnings.append(warn)
            self.logger.warning(warn)
            return False

        expected_size = ep.size_bytes or self.source_api.head_content_length(play_url, extra_headers=ep.cdn_headers)
        if expected_size > 0:
            ok, reason = self.quota.can_write(expected_bytes=expected_size, is_video=True)
            if not ok:
                raise QuotaExceededStop(reason)

        self._ensure_local_disk_safe(needed_bytes=expected_size)
        ep_filename = format_episode_filename(ep.episode_num, ext=".mp4", total_hint=drama.total_episodes)
        local_temp = self.config.cache_dir / safe_filename(f"src_{drama.canonical_title}_{ep_filename}")
        remote_target_path = f"{target_folder.rstrip('/')}/{ep_filename}"

        try:
            self.logger.info("[下载] %s %s", drama.canonical_title, ep_filename)
            downloaded = self.source_api.download_episode_to_file(
                ep,
                play_url,
                local_temp,
                max_allowed_bytes=self.quota.remaining_bytes,
            )
            self.source_api.sleep_after_download()

            ok, reason = self.quota.can_write(expected_bytes=downloaded, is_video=True)
            if not ok:
                raise QuotaExceededStop(reason)

            if before_upload is not None:
                before_upload()

            self._upload_and_verify(local_temp, remote_target_path, expected_size=downloaded)
        except QuotaPrecheckExceededError as exc:
            raise QuotaExceededStop(str(exc)) from exc
        finally:
            if local_temp.exists():
                local_temp.unlink(missing_ok=True)

        tel_side = self._ensure_snapshot_teldrive(snapshot, drama.canonical_title, target_folder, drama.is_ended)
        if tel_side is not None:
            tel_side.episodes[ep.episode_num] = EpisodeFile(
                name=ep_filename,
                remote_path=remote_target_path,
                size=downloaded,
                ep_num=ep.episode_num,
            )
            tel_side.total_bytes += downloaded

        self.quota.record_write(
            tier=tier,
            drama_title=drama.canonical_title,
            file_bytes=downloaded,
            ep_num=ep.episode_num,
            is_video=True,
            is_colocated=False,
            persist=True,
        )
        result.run_written_bytes += downloaded
        result.run_written_files += 1
        self._record_result_item(
            result=result,
            tier=tier,
            drama_title=drama.canonical_title,
            file_bytes=downloaded,
            ep_num=ep.episode_num,
            is_colocated=False,
        )
        self.logger.info(
            "[入库成功] %s -> %s (%s)｜今日累计: %.2f/%.2f GB (%d/%d 集)",
            drama.canonical_title,
            remote_target_path,
            format_bytes(downloaded),
            self.quota.written_gb,
            self.config.daily_max_gb,
            self.quota.written_files,
            self.config.daily_max_files,
        )
        self.quota.sleep_after_upload()
        return True

    def _put_overwrite_text_file(self, local_file: Path, remote_path: str, folder_path: str, file_name: str, exists: bool) -> None:
        size = local_file.stat().st_size
        if exists:
            try:
                self.openlist.remove(folder_path, [file_name])
            except OpenListError:
                pass
            self._upload_and_verify(local_file, remote_path, size)
            return

        try:
            self._upload_and_verify(local_file, remote_path, size, ignore_exist_failure=True)
        except OpenListError as exc:
            if "exist" in str(exc).lower() or "已存在" in str(exc):
                try:
                    self.openlist.remove(folder_path, [file_name])
                except OpenListError:
                    pass
                self._upload_and_verify(local_file, remote_path, size)
            else:
                raise

    def _sync_drama_metadata(
        self,
        title: str,
        src_drama: Optional[SourceDrama],
        target_folder: str,
        total_episodes: int,
        is_ended: Optional[bool],
        tier: str,
        result: RunExecutionResult,
        refresh_readme: bool = True,
        default_ended: bool = False,
    ) -> None:
        """补齐 poster.jpg（已存在不重复下载）并生成/更新卡片式 README.md。"""
        try:
            existing = {entry.name for entry in self.openlist.list_dir(target_folder, refresh=False)}
        except OpenListError:
            existing = set()

        # 1. poster.jpg（若已存在则不重复下载）
        if self.source_api and src_drama and src_drama.cover_url and "poster.jpg" not in existing:
            ok, _ = self.quota.can_write(expected_bytes=0, is_video=False)
            if ok:
                poster_tmp = self.config.cache_dir / safe_filename(f"poster_{title}.jpg")
                try:
                    written = self.source_api.download_cover_to_file(
                        src_drama, poster_tmp, max_allowed_bytes=self.quota.remaining_bytes
                    )
                    self._upload_and_verify(poster_tmp, f"{target_folder.rstrip('/')}/poster.jpg", written)
                    self.quota.record_write(
                        tier=tier,
                        drama_title=title,
                        file_bytes=written,
                        is_video=False,
                        extra_name="poster.jpg",
                        persist=True,
                    )
                    result.run_written_bytes += written
                    result.run_aux_files += 1
                    self.quota.sleep_after_upload()
                except (RateLimitCircuitBreakerError, SourceRateLimitError):
                    raise
                except Exception as exc:
                    self.logger.warning("上传 %s 海报失败（不影响正片）: %s", title, exc)
                finally:
                    poster_tmp.unlink(missing_ok=True)

        # 2. 卡片式 README.md（新建或追更时刷新）
        if refresh_readme or "README.md" not in existing:
            ok, _ = self.quota.can_write(expected_bytes=4096, is_video=False)
            if ok:
                readme_tmp = self.config.cache_dir / safe_filename(f"readme_{title}.md")
                content = render_drama_readme(
                    title=title,
                    is_ended=is_ended,
                    total_episodes=total_episodes,
                    rating=src_drama.rating if src_drama else "",
                    tags=src_drama.tags if src_drama else None,
                    updated_at=(src_drama.updated_at if src_drama else "") or format_dt(now_cst(self.config.tz_name)),
                    description=src_drama.description if src_drama else "",
                    default_ended=default_ended,
                    tz_name=self.config.tz_name,
                )
                try:
                    readme_tmp.write_text(content, encoding="utf-8")
                    size = readme_tmp.stat().st_size
                    remote_readme = f"{target_folder.rstrip('/')}/README.md"
                    self._put_overwrite_text_file(
                        readme_tmp, remote_readme, target_folder, "README.md", exists=("README.md" in existing)
                    )
                    self.quota.record_write(
                        tier=tier,
                        drama_title=title,
                        file_bytes=size,
                        is_video=False,
                        extra_name="README.md",
                        persist=True,
                    )
                    result.run_written_bytes += size
                    result.run_aux_files += 1
                    self.quota.sleep_after_upload()
                except (RateLimitCircuitBreakerError, SourceRateLimitError):
                    raise
                except Exception as exc:
                    self.logger.warning("更新 %s README 失败（不影响正片）: %s", title, exc)
                finally:
                    readme_tmp.unlink(missing_ok=True)

    @staticmethod
    def _record_result_item(
        result: RunExecutionResult,
        tier: str,
        drama_title: str,
        file_bytes: int,
        ep_num: Optional[int] = None,
        extra_name: Optional[str] = None,
        is_colocated: bool = False,
    ) -> None:
        if tier == "new":
            bucket = result.new_dramas.setdefault(drama_title, {"episodes": [], "extra_files": [], "bytes": 0})
            bucket["bytes"] += file_bytes
            if ep_num is not None and ep_num not in bucket["episodes"]:
                bucket["episodes"].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)
        elif tier == "update":
            bucket = result.updated_dramas.setdefault(
                drama_title, {"new_episodes": [], "migrated_episodes": [], "extra_files": [], "bytes": 0}
            )
            bucket["bytes"] += file_bytes
            key = "migrated_episodes" if is_colocated else "new_episodes"
            if ep_num is not None and ep_num not in bucket[key]:
                bucket[key].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)
        elif tier == "legacy":
            bucket = result.legacy_migrated.setdefault(drama_title, {"episodes": [], "extra_files": [], "bytes": 0})
            bucket["bytes"] += file_bytes
            if ep_num is not None and ep_num not in bucket["episodes"]:
                bucket["episodes"].append(ep_num)
            elif extra_name and extra_name not in bucket["extra_files"]:
                bucket["extra_files"].append(extra_name)

    def _load_sync_state(self) -> Dict[str, Any]:
        path = self.config.sync_state_path
        default_state: Dict[str, Any] = {"pending_dramas": {}, "tier3_cursor_page": 1}
        if not path.is_file():
            return default_state
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                pending = loaded.get("pending_dramas")
                cursor = loaded.get("tier3_cursor_page")
                return {
                    "pending_dramas": dict(pending) if isinstance(pending, dict) else {},
                    "tier3_cursor_page": max(1, int(cursor)) if isinstance(cursor, int) and cursor >= 1 else 1,
                }
        except Exception:
            pass
        return default_state

    def _save_sync_state(self, state: Dict[str, Any]) -> None:
        path = self.config.sync_state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(path)

    def _mark_pending_drama(
        self,
        sync_state: Dict[str, Any],
        drama: SourceDrama,
    ) -> None:
        mkey = drama.match_key or drama_match_key(drama.canonical_title)
        if not mkey:
            return
        pending = sync_state.setdefault("pending_dramas", {})
        total_eps = max(int(drama.total_episodes or 0), len(drama.episodes))
        pending[mkey] = {
            "title": drama.canonical_title,
            "drama_id": str(drama.drama_id or ""),
            "total_episodes": total_eps,
            "miss_count": 0,
            "updated_at": format_dt(now_cst(self.config.tz_name)),
        }

    @staticmethod
    def _clear_pending_drama(sync_state: Dict[str, Any], mkey: str) -> None:
        pending = sync_state.get("pending_dramas")
        if isinstance(pending, dict):
            pending.pop(mkey, None)

    def _lookup_missing_tier1_source(
        self,
        local_drama: ManifestDrama,
        pending_info: Optional[Dict[str, Any]],
    ) -> Optional[SourceDrama]:
        """对未出现在目录前 N 页中的目标盘连载剧或待续传剧进行精确反查。"""
        assert self.source_api is not None
        if pending_info and pending_info.get("drama_id"):
            stub = SourceDrama(
                drama_id=str(pending_info["drama_id"]),
                raw_title=local_drama.canonical_title,
                canonical_title=local_drama.canonical_title,
                match_key=local_drama.match_key,
                total_episodes=int(pending_info.get("total_episodes") or 0),
            )
            try:
                detailed = self.source_api.fetch_drama_detail(stub)
                if detailed.episodes:
                    return detailed
            except SourceRateLimitError:
                raise
            except SourceApiError as exc:
                self.logger.warning(
                    "按 ID 反查待续传剧《%s》详情失败，回退关键词搜索: %s",
                    local_drama.canonical_title,
                    exc,
                )

        try:
            return self.source_api.search_drama(local_drama.canonical_title)
        except SourceRateLimitError:
            raise
        except SourceApiError as exc:
            self.logger.warning("反查长尾剧《%s》失败（本次跳过）: %s", local_drama.canonical_title, exc)
            return None

    def _find_tier1_candidates(
        self,
        snapshot: InventorySnapshot,
        source_catalog: List[SourceDrama],
        pending_dramas: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Tuple[ManifestDrama, SourceDrama, List[SourceEpisode]]]:
        """识别本地已有但源站更新了新集数（或由连载中变为已完结）的短剧。"""
        catalog_by_key = {d.match_key: d for d in source_catalog}
        pending_map = pending_dramas if pending_dramas is not None else {}
        candidates: List[Tuple[ManifestDrama, SourceDrama, List[SourceEpisode]]] = []
        assert self.source_api is not None

        for mkey, local_drama in snapshot.dramas.items():
            src = catalog_by_key.get(mkey)
            pending_info = pending_map.get(mkey)
            is_teldrive_ongoing = local_drama.teldrive is not None and local_drama.teldrive.is_ended is False

            if src is not None:
                tel_ended_ok = local_drama.teldrive is None or local_drama.teldrive.folder_name.endswith("[已完结]")
                local_eps_precheck = local_drama.all_episode_nums
                has_all_episodes = (
                    src.total_episodes > 0
                    and len(local_eps_precheck) >= src.total_episodes
                    and set(range(1, src.total_episodes + 1)).issubset(local_eps_precheck)
                )
                if local_drama.is_ended is True and tel_ended_ok and has_all_episodes:
                    pending_map.pop(mkey, None)
                    continue
                detailed = self.source_api.fetch_drama_detail(src)
            elif pending_info is not None or is_teldrive_ongoing:
                detailed_opt = self._lookup_missing_tier1_source(local_drama, pending_info)
                if detailed_opt is None:
                    if pending_info is not None:
                        misses = int(pending_info.get("miss_count") or 0) + 1
                        pending_info["miss_count"] = misses
                        if misses >= 7:
                            pending_map.pop(mkey, None)
                    continue
                detailed = detailed_opt
            else:
                continue

            if pending_info is not None:
                pending_info["miss_count"] = 0

            local_eps = local_drama.all_episode_nums
            missing_eps = [ep for ep in detailed.episodes if ep.episode_num not in local_eps]
            missing_eps.sort(key=lambda e: e.episode_num)
            status_turned_ended = (
                detailed.is_ended is True
                and local_drama.teldrive is not None
                and not local_drama.teldrive.folder_name.endswith("[已完结]")
            )
            if missing_eps or status_turned_ended:
                candidates.append((local_drama, detailed, missing_eps))
            elif mkey in pending_map:
                pending_map.pop(mkey, None)

        return candidates

    def _collect_tier3_candidates(
        self,
        snapshot: InventorySnapshot,
        source_catalog: List[SourceDrama],
        catalog_reached_end: bool,
        catalog_last_page: int,
        sync_state: Dict[str, Any],
        dry_run: bool = False,
    ) -> Tuple[List[Tuple[SourceDrama, int]], int]:
        """筛选第三优先级未收录新剧候选；若前 N 页不足，按游标按需向后翻页消化大库。"""
        limit = self.config.daily_new_dramas_max
        seen_keys: Set[str] = set()
        candidates: List[Tuple[SourceDrama, int]] = []

        for d in source_catalog:
            k = d.match_key or drama_match_key(d.canonical_title)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            if not snapshot.has_drama(k):
                candidates.append((d, 0))
                if len(candidates) >= limit:
                    return candidates, int(sync_state.get("tier3_cursor_page") or 1)

        if catalog_reached_end or not self.source_api:
            return candidates, int(sync_state.get("tier3_cursor_page") or 1)

        min_deep_page = max(1, catalog_last_page + 1)
        next_cursor = max(min_deep_page, int(sync_state.get("tier3_cursor_page") or min_deep_page))
        max_extra_pages = max(20, self.config.source_catalog_max_pages)
        wrapped_once = False
        pages_scanned = 0

        while len(candidates) < limit and pages_scanned < max_extra_pages:
            page = next_cursor
            pages_scanned += 1
            try:
                page_dramas, page_end, _ = self.source_api.fetch_catalog_window(start_page=page, max_pages=1)
            except SourceRateLimitError:
                raise
            except SourceApiError as exc:
                self.logger.warning("第三优先级向后翻页 (page=%d) 异常，本次停止深翻: %s", page, exc)
                break

            page_unowned: List[SourceDrama] = []
            for d in page_dramas:
                k = d.match_key or drama_match_key(d.canonical_title)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                if not snapshot.has_drama(k):
                    page_unowned.append(d)

            take_count = min(len(page_unowned), limit - len(candidates))
            for d in page_unowned[:take_count]:
                candidates.append((d, page))

            if page_end:
                if not wrapped_once and page > min_deep_page:
                    wrapped_once = True
                    next_cursor = min_deep_page
                    continue
                next_cursor = 1
                break

            if take_count < len(page_unowned) or len(candidates) >= limit:
                # 当前页仍有剩余未入选候选，或刚好凑满且可能中断，保留在当前页游标以便下次续扫
                next_cursor = page if take_count < len(page_unowned) else (page + 1)
                break
            next_cursor = page + 1

        if not dry_run:
            sync_state["tier3_cursor_page"] = next_cursor
        return candidates, next_cursor

    def execute(self, dry_run: bool = False) -> RunExecutionResult:
        """执行完整同步或演习计划。"""
        start_ts = time.monotonic()
        started_dt = now_cst(self.config.tz_name)
        started_at = format_dt(started_dt)
        date_str = self.quota.date_key

        result = RunExecutionResult(
            date_str=date_str,
            started_at=started_at,
            ended_at=started_at,
            duration_sec=0.0,
            dry_run=dry_run,
            status="dry_run" if dry_run else "running",
            stop_reason="",
            daily_max_bytes=self.config.daily_max_bytes,
            daily_max_files=self.config.daily_max_files,
        )

        if not dry_run:
            self.quota.mark_run_started(started_at, persist=True)
            self._cleanup_stale_cache()
            write_run_status(
                self.config.status_file_path,
                {"state": "running", "started_at": started_at, "phase": "盘点双盘目录"},
            )

        created_folders: Dict[str, str] = {}
        snapshot: Optional[InventorySnapshot] = None
        sync_state: Dict[str, Any] = self._load_sync_state()

        try:
            # 0. 双盘联合盘点
            snapshot = build_dual_inventory(
                self.openlist,
                self.config,
                self.logger,
                save_manifest=(not dry_run),
            )
            result.teldrive_dramas_before = snapshot.teldrive_drama_count
            result.teldrive_videos_before = snapshot.teldrive_episode_count
            result.legacy_dramas_before = snapshot.legacy_drama_count
            result.legacy_videos_before = snapshot.legacy_episode_count
            result.legacy_bytes_before = snapshot.legacy_total_bytes

            # 1. 探测与获取源站目录
            source_catalog: List[SourceDrama] = []
            catalog_reached_end = True
            catalog_last_page = 0
            if self.source_api:
                try:
                    if self.source_api.has_cached_routes():
                        probe = self.source_api.cached_route_summary()
                        result.api_probe_report = probe
                        self.logger.info(
                            "源站接口复用已缓存路由: 目录接口=%s, 详情接口=%s",
                            probe.get("catalog_path") or "未命中",
                            probe.get("detail_path") or "未命中",
                        )
                    else:
                        probe = self.source_api.probe_endpoints()
                        result.api_probe_report = probe
                        self.logger.info(
                            "源站接口探测结果: 目录接口=%s, 详情接口=%s",
                            probe.get("catalog_path") or "未命中",
                            probe.get("detail_path") or "未命中",
                        )
                    source_catalog, catalog_reached_end, catalog_last_page = self.source_api.fetch_catalog_window(
                        start_page=1
                    )
                    self.logger.info(
                        "源站目录拉取完成（第 1~%d 页），共获取 %d 部短剧候选。",
                        max(1, catalog_last_page),
                        len(source_catalog),
                    )
                except SourceRateLimitError:
                    raise
                except SourceApiError as exc:
                    warn = f"源站接口暂不可用（将跳过追更与新剧，仅执行存量搬运）: {exc}"
                    result.warnings.append(warn)
                    self.logger.warning(warn)

            if dry_run:
                dry_state = {
                    "pending_dramas": {k: dict(v) for k, v in sync_state["pending_dramas"].items()},
                    "tier3_cursor_page": sync_state["tier3_cursor_page"],
                }
                self._build_dry_run_plan(
                    snapshot,
                    source_catalog,
                    result,
                    catalog_reached_end=catalog_reached_end,
                    catalog_last_page=catalog_last_page,
                    sync_state=dry_state,
                )
                result.teldrive_dramas_after = snapshot.teldrive_drama_count
                result.teldrive_videos_after = snapshot.teldrive_episode_count
                result.legacy_dramas_after = snapshot.legacy_drama_count
                result.legacy_videos_after = snapshot.legacy_episode_count
                result.legacy_bytes_after = snapshot.legacy_total_bytes
                result.status = "dry_run"
                result.stop_reason = "演习模式（--dry-run）完成，仅扫描对比并输出计划，未执行任何下载/写入/删除"
                result.day_written_bytes = self.quota.written_bytes
                result.day_written_files = self.quota.written_files
                return result

            # 检查今日起始是否已无配额
            ok, reason = self.quota.can_write(expected_bytes=0, is_video=True)
            if not ok:
                raise QuotaExceededStop(reason)

            catalog_by_key = {d.match_key: d for d in source_catalog}

            # ======================== 第一优先级：连载剧追更与顺带合拢 ========================
            write_run_status(
                self.config.status_file_path,
                {"state": "running", "started_at": started_at, "phase": "第一优先级：连载追更与合拢"},
            )
            tier1_list = (
                self._find_tier1_candidates(
                    snapshot,
                    source_catalog,
                    pending_dramas=sync_state["pending_dramas"],
                )
                if self.source_api
                else []
            )
            self.logger.info("第一优先级识别到 %d 部需追更或同步完结状态的连载剧。", len(tier1_list))

            for local_drama, src_drama, missing_eps in tier1_list:
                official_title = src_drama.canonical_title or local_drama.canonical_title
                is_ended = src_drama.is_ended if src_drama.is_ended is not None else local_drama.is_ended
                if missing_eps:
                    self._mark_pending_drama(sync_state, src_drama)
                target_folder = self._resolve_target_folder(
                    official_title,
                    local_drama.teldrive,
                    is_ended,
                    created_folders,
                    default_ended=False,
                )
                existing_teldrive_eps = dict(local_drama.teldrive.episodes) if local_drama.teldrive else {}
                existing_aux = {a.name: a for a in local_drama.teldrive.aux_files} if local_drama.teldrive else {}

                # 顺带合拢：若旧集数仍在 OneDrive，优先搬运旧集数到目标盘
                if local_drama.legacy is not None:
                    self.logger.info(
                        "[顺带合拢] %s 尚有 %d 集留在老存货盘，优先搬运至 %s",
                        official_title,
                        local_drama.legacy.video_count,
                        target_folder,
                    )
                    for ep_num in sorted(local_drama.legacy.episodes.keys()):
                        ep_file = local_drama.legacy.episodes[ep_num]
                        std_name = format_episode_filename(
                            ep_num, Path(ep_file.name).suffix or ".mp4", total_hint=src_drama.total_episodes
                        )
                        self._migrate_one_legacy_file(
                            ep_file=ep_file,
                            target_folder=target_folder,
                            target_filename=std_name,
                            drama_title=official_title,
                            legacy_folder_path=local_drama.legacy.folder_path,
                            tier="update",
                            is_colocated=True,
                            existing_teldrive_eps=existing_teldrive_eps,
                            result=result,
                            snapshot=snapshot,
                        )
                    for extra_vid in local_drama.legacy.extra_videos:
                        self._migrate_one_legacy_file(
                            ep_file=extra_vid,
                            target_folder=target_folder,
                            target_filename=extra_vid.name,
                            drama_title=official_title,
                            legacy_folder_path=local_drama.legacy.folder_path,
                            tier="update",
                            is_colocated=True,
                            existing_teldrive_eps=existing_teldrive_eps,
                            result=result,
                            snapshot=snapshot,
                        )
                    self._migrate_aux_files(
                        local_drama.legacy,
                        target_folder,
                        official_title,
                        "update",
                        True,
                        existing_aux,
                        result,
                        snapshot=snapshot,
                    )
                    self._try_remove_empty_legacy_folder(local_drama.legacy)
                    if local_drama.legacy.video_count == 0 and not local_drama.legacy.aux_files:
                        local_drama.legacy = None

                # 下载并上传缺失的新集数
                for ep in missing_eps:
                    self._download_and_upload_source_episode(
                        drama=src_drama,
                        ep=ep,
                        target_folder=target_folder,
                        tier="update",
                        result=result,
                        snapshot=snapshot,
                    )

                self._clear_pending_drama(sync_state, local_drama.match_key or drama_match_key(official_title))
                if src_drama.match_key:
                    self._clear_pending_drama(sync_state, src_drama.match_key)

                # 追更或状态变完结后同步补齐 poster.jpg（如有缺失）并刷新卡片式 README.md
                total_eps_after = max(
                    src_drama.total_episodes,
                    len(local_drama.all_episode_nums | {e.episode_num for e in missing_eps}),
                    local_drama.max_episode,
                )
                self._sync_drama_metadata(
                    title=official_title,
                    src_drama=src_drama,
                    target_folder=target_folder,
                    total_episodes=total_eps_after,
                    is_ended=is_ended,
                    tier="update",
                    result=result,
                    refresh_readme=True,
                    default_ended=False,
                )

            # ======================== 第二优先级：消化 OneDrive 老存货 ========================
            write_run_status(
                self.config.status_file_path,
                {"state": "running", "started_at": started_at, "phase": "第二优先级：搬运 OneDrive 老存货"},
            )
            legacy_dramas = [
                d for d in snapshot.dramas.values() if d.legacy is not None and (d.legacy.video_count > 0 or d.legacy.aux_files)
            ]
            # 优先搬运已经有一半在目标盘的剧集，减少跨盘分裂，其余按剧名排序
            legacy_dramas.sort(key=lambda d: (0 if d.teldrive is not None else 1, d.canonical_title))
            self.logger.info("第二优先级待搬运老存货共 %d 部剧。", len(legacy_dramas))

            for local_drama in legacy_dramas:
                legacy_side = local_drama.legacy
                if legacy_side is None:
                    continue

                # 反查源站接口补全正式剧名、完结状态、封面与简介；下架查不到则默认 [已完结] 正常搬运
                matched_src: Optional[SourceDrama] = None
                if self.source_api:
                    try:
                        matched_src = self.source_api.lookup_drama(local_drama.canonical_title, catalog_by_key)
                    except SourceRateLimitError:
                        raise
                    except SourceApiError as exc:
                        self.logger.warning("反查老存货《%s》源站信息失败，将沿用原剧名继续搬运: %s", local_drama.canonical_title, exc)

                official_title = (matched_src.canonical_title if matched_src else "") or local_drama.canonical_title
                resolved_ended = (
                    matched_src.is_ended
                    if (matched_src and matched_src.is_ended is not None)
                    else (local_drama.is_ended if local_drama.is_ended is not None else True)
                )

                target_folder = self._resolve_target_folder(
                    official_title,
                    local_drama.teldrive,
                    resolved_ended,
                    created_folders,
                    default_ended=True,
                )
                existing_teldrive_eps = dict(local_drama.teldrive.episodes) if local_drama.teldrive else {}
                existing_aux = {a.name: a for a in local_drama.teldrive.aux_files} if local_drama.teldrive else {}

                for ep_num in sorted(legacy_side.episodes.keys()):
                    ep_file = legacy_side.episodes[ep_num]
                    std_name = format_episode_filename(ep_num, Path(ep_file.name).suffix or ".mp4")
                    self._migrate_one_legacy_file(
                        ep_file=ep_file,
                        target_folder=target_folder,
                        target_filename=std_name,
                        drama_title=official_title,
                        legacy_folder_path=legacy_side.folder_path,
                        tier="legacy",
                        is_colocated=False,
                        existing_teldrive_eps=existing_teldrive_eps,
                        result=result,
                        snapshot=snapshot,
                    )

                for extra_vid in legacy_side.extra_videos:
                    self._migrate_one_legacy_file(
                        ep_file=extra_vid,
                        target_folder=target_folder,
                        target_filename=extra_vid.name,
                        drama_title=official_title,
                        legacy_folder_path=legacy_side.folder_path,
                        tier="legacy",
                        is_colocated=False,
                        existing_teldrive_eps=existing_teldrive_eps,
                        result=result,
                        snapshot=snapshot,
                    )

                self._migrate_aux_files(
                    legacy_side,
                    target_folder,
                    official_title,
                    "legacy",
                    False,
                    existing_aux,
                    result,
                    snapshot=snapshot,
                )
                self._try_remove_empty_legacy_folder(legacy_side)
                if legacy_side.video_count == 0 and not legacy_side.aux_files:
                    local_drama.legacy = None

                total_eps_legacy = max(
                    matched_src.total_episodes if matched_src else 0,
                    len(local_drama.all_episode_nums),
                    local_drama.max_episode,
                )
                self._sync_drama_metadata(
                    title=official_title,
                    src_drama=matched_src,
                    target_folder=target_folder,
                    total_episodes=total_eps_legacy,
                    is_ended=resolved_ended,
                    tier="legacy",
                    result=result,
                    refresh_readme=(matched_src is not None),
                    default_ended=True,
                )

            # ======================== 第三优先级：按今日剩余额度下载新剧 ========================
            write_run_status(
                self.config.status_file_path,
                {"state": "running", "started_at": started_at, "phase": "第三优先级：按余量补齐新剧"},
            )
            ok, reason = self.quota.can_write(expected_bytes=0, is_video=True)
            if not ok:
                raise QuotaExceededStop(reason)

            if self.source_api and (source_catalog or not catalog_reached_end):
                new_candidates_with_pages, next_cursor = self._collect_tier3_candidates(
                    snapshot=snapshot,
                    source_catalog=source_catalog,
                    catalog_reached_end=catalog_reached_end,
                    catalog_last_page=catalog_last_page,
                    sync_state=sync_state,
                    dry_run=False,
                )
                self.logger.info(
                    "一、二优先级已全部完成，今日尚余 %.2f GB / %d 集额度；筛选出 %d 部未收录新剧候选（上限 %d 部，下次深翻游标第 %d 页）。",
                    bytes_to_gb(self.quota.remaining_bytes),
                    self.quota.remaining_files,
                    len(new_candidates_with_pages),
                    self.config.daily_new_dramas_max,
                    next_cursor,
                )

                for cand_idx, (src_drama, cand_page) in enumerate(new_candidates_with_pages):
                    try:
                        detailed = self.source_api.fetch_drama_detail(src_drama)
                        if not detailed.episodes:
                            continue
                        target_folder = self._resolve_target_folder(
                            detailed.canonical_title,
                            None,
                            detailed.is_ended,
                            created_folders,
                            default_ended=False,
                            create_remote=False,
                        )
                        folder_created = False
                        metadata_synced = False
                        pending_marked = False

                        def _ensure_new_drama_folder(
                            _folder: str = target_folder,
                            _mkey: str = drama_match_key(detailed.canonical_title),
                        ) -> None:
                            nonlocal folder_created
                            if not folder_created:
                                self.openlist.mkdir(_folder)
                                created_folders[_mkey] = _folder
                                folder_created = True

                        for ep in sorted(detailed.episodes, key=lambda e: e.episode_num):
                            uploaded = self._download_and_upload_source_episode(
                                drama=detailed,
                                ep=ep,
                                target_folder=target_folder,
                                tier="new",
                                result=result,
                                snapshot=snapshot,
                                before_upload=_ensure_new_drama_folder,
                            )
                            if uploaded and not pending_marked:
                                self._mark_pending_drama(sync_state, detailed)
                                pending_marked = True
                            if uploaded and not metadata_synced:
                                self._sync_drama_metadata(
                                    title=detailed.canonical_title,
                                    src_drama=detailed,
                                    target_folder=target_folder,
                                    total_episodes=detailed.total_episodes or len(detailed.episodes),
                                    is_ended=detailed.is_ended,
                                    tier="new",
                                    result=result,
                                    refresh_readme=True,
                                    default_ended=False,
                                )
                                metadata_synced = True

                        if pending_marked:
                            self._clear_pending_drama(
                                sync_state,
                                detailed.match_key or drama_match_key(detailed.canonical_title),
                            )
                    except QuotaExceededStop:
                        remaining_deep = [p for _, p in new_candidates_with_pages[cand_idx:] if p > 0]
                        if remaining_deep:
                            resume_page = min(remaining_deep)
                            cur = int(sync_state.get("tier3_cursor_page") or resume_page)
                            sync_state["tier3_cursor_page"] = resume_page if cur == 1 else min(cur, resume_page)
                        raise
            else:
                self.logger.info("无可用源站新剧目录，跳过第三优先级。")

            result.status = "completed"
            result.stop_reason = "今日可执行任务（追更 / 存量搬运 / 新剧补齐）已全部正常完成"

        except QuotaExceededStop as exc:
            result.status = "quota_reached"
            result.stop_reason = str(exc)
            self.logger.info("达到每日配额红线，安全收工: %s", exc)
        except (RateLimitCircuitBreakerError, SourceRateLimitError) as exc:
            result.status = "circuit_broken"
            result.stop_reason = f"触发防封号熔断机制，立即停止今日所有操作: {exc}"
            self.logger.error(result.stop_reason)
        except DiskProtectionError as exc:
            result.status = "error"
            result.stop_reason = str(exc)
            self.logger.error(result.stop_reason)
        except Exception as exc:
            result.status = "error"
            result.stop_reason = f"任务执行发生未预期异常: {exc}"
            self.logger.exception("任务执行异常: %s", exc)
        finally:
            self._cleanup_stale_cache()
            ended_dt = now_cst(self.config.tz_name)
            result.ended_at = format_dt(ended_dt)
            result.duration_sec = time.monotonic() - start_ts

            if not dry_run:
                self._save_sync_state(sync_state)
                write_run_status(
                    self.config.status_file_path,
                    {"state": "running", "started_at": started_at, "phase": "更新库存总账与准备发送战报"},
                )
                if snapshot is not None:
                    snapshot.scanned_at = result.ended_at
                    save_manifest_file(self.config.manifest_path, snapshot)
                    result.teldrive_dramas_after = snapshot.teldrive_drama_count
                    result.teldrive_videos_after = snapshot.teldrive_episode_count
                    result.legacy_dramas_after = snapshot.legacy_drama_count
                    result.legacy_videos_after = snapshot.legacy_episode_count
                    result.legacy_bytes_after = snapshot.legacy_total_bytes
                    self.logger.info(
                        "收工库存快照（增量更新）: 目标盘 %d 部 (%d 集)｜待迁移盘 %d 部 (%d 集, %s)",
                        result.teldrive_dramas_after,
                        result.teldrive_videos_after,
                        result.legacy_dramas_after,
                        result.legacy_videos_after,
                        format_bytes(result.legacy_bytes_after),
                    )
                else:
                    result.teldrive_dramas_after = result.teldrive_dramas_before
                    result.teldrive_videos_after = result.teldrive_videos_before
                    result.legacy_dramas_after = result.legacy_dramas_before
                    result.legacy_videos_after = result.legacy_videos_before
                    result.legacy_bytes_after = result.legacy_bytes_before

                result.day_written_bytes = self.quota.written_bytes
                result.day_written_files = self.quota.written_files
                self.quota.mark_run_finished(
                    status=result.status,
                    stop_reason=result.stop_reason,
                    started_at=result.started_at,
                    ended_at=result.ended_at,
                    duration_sec=result.duration_sec,
                    persist=True,
                )
                write_run_status(
                    self.config.status_file_path,
                    {
                        "state": result.status,
                        "started_at": result.started_at,
                        "ended_at": result.ended_at,
                        "stop_reason": result.stop_reason,
                        "day_written_bytes": result.day_written_bytes,
                        "day_written_files": result.day_written_files,
                    },
                )

        return result

    def _build_dry_run_plan(
        self,
        snapshot: InventorySnapshot,
        source_catalog: List[SourceDrama],
        result: RunExecutionResult,
        catalog_reached_end: bool = True,
        catalog_last_page: int = 0,
        sync_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        """在 --dry-run 模式下推演三级任务计划与预计配额消耗。"""
        rem_bytes = self.quota.remaining_bytes
        rem_files = self.quota.remaining_files
        lines: List[str] = []
        state_copy = sync_state or {"pending_dramas": {}, "tier3_cursor_page": 1}

        lines.append(
            f"今日剩余配额基线: {bytes_to_gb(rem_bytes):.2f} / {self.config.daily_max_gb:.2f} GB, "
            f"{rem_files} / {self.config.daily_max_files} 个视频文件"
        )

        # Tier 1 计划
        tier1_list = (
            self._find_tier1_candidates(
                snapshot,
                source_catalog,
                pending_dramas=state_copy.get("pending_dramas"),
            )
            if self.source_api
            else []
        )
        lines.append(f"【第一优先级：连载追更与顺带合拢】共命中 {len(tier1_list)} 部剧")
        for local_drama, src_drama, missing_eps in tier1_list:
            colocated_eps = sorted(local_drama.legacy.episodes.keys()) if local_drama.legacy else []
            colocated_bytes = local_drama.legacy.total_bytes if local_drama.legacy else 0
            ep_nums = [e.episode_num for e in missing_eps]
            est_new_bytes = sum(e.size_bytes for e in missing_eps)
            status_note = ""
            if (
                src_drama.is_ended is True
                and local_drama.teldrive is not None
                and not local_drama.teldrive.folder_name.endswith("[已完结]")
            ):
                status_note = "；源站已完结，将同步重命名目录为 [已完结]"
            lines.append(
                f"  - 《{src_drama.canonical_title or local_drama.canonical_title}》: 缺失新集 {format_episode_ranges(ep_nums)} ({len(ep_nums)} 集)"
                + (
                    f"；需先顺带合拢 OneDrive 旧集 {format_episode_ranges(colocated_eps)} ({format_bytes(colocated_bytes)})"
                    if colocated_eps
                    else ""
                )
                + status_note
            )
            result.updated_dramas[local_drama.canonical_title] = {
                "new_episodes": ep_nums,
                "migrated_episodes": colocated_eps,
                "bytes": colocated_bytes + est_new_bytes,
            }
            for _ in colocated_eps:
                if rem_files > 0:
                    rem_files -= 1
            rem_bytes = max(0, rem_bytes - colocated_bytes)
            for ep in missing_eps:
                if rem_files > 0:
                    rem_files -= 1
                rem_bytes = max(0, rem_bytes - ep.size_bytes)

        # Tier 2 计划
        tier1_keys = {d.match_key for d, _, _ in tier1_list}
        legacy_dramas = [
            d
            for d in snapshot.dramas.values()
            if d.legacy is not None and d.legacy.video_count > 0 and d.match_key not in tier1_keys
        ]
        legacy_dramas.sort(key=lambda d: (0 if d.teldrive is not None else 1, d.canonical_title))
        lines.append(
            f"【第二优先级：OneDrive 老存货搬运】共 {len(legacy_dramas)} 部剧待搬运"
            f"（合计 {snapshot.legacy_episode_count} 集, {format_bytes(snapshot.legacy_total_bytes)}）"
        )
        planned_legacy_count = 0
        for local_drama in legacy_dramas:
            if rem_files <= 0 or rem_bytes <= 0:
                break
            legacy_side = local_drama.legacy
            assert legacy_side is not None
            tel_eps = local_drama.teldrive.episodes if local_drama.teldrive else {}
            planned_eps: List[int] = []
            planned_bytes = 0
            for ep_num in sorted(legacy_side.episodes.keys()):
                ep_file = legacy_side.episodes[ep_num]
                if ep_num in tel_eps and tel_eps[ep_num].size > 0 and (ep_file.size <= 0 or tel_eps[ep_num].size == ep_file.size):
                    result.dedup_cleaned.append(f"{local_drama.canonical_title} 第{ep_num}集（目标盘已有，可免配额直接清理）")
                    continue
                if rem_files <= 0 or (ep_file.size > 0 and rem_bytes < ep_file.size):
                    break
                rem_files -= 1
                rem_bytes = max(0, rem_bytes - ep_file.size)
                planned_eps.append(ep_num)
                planned_bytes += ep_file.size
            if planned_eps:
                planned_legacy_count += 1
                result.legacy_migrated[local_drama.canonical_title] = {
                    "episodes": planned_eps,
                    "bytes": planned_bytes,
                }
                lines.append(
                    f"  - 《{local_drama.canonical_title}》: 预计本次搬运 {format_episode_ranges(planned_eps)} "
                    f"({len(planned_eps)} 集, {format_bytes(planned_bytes)})"
                )
        if len(legacy_dramas) > planned_legacy_count:
            lines.append(
                f"  - （其余 {len(legacy_dramas) - planned_legacy_count} 部剧预计受今日配额限制顺延至后续几天继续搬运）"
            )

        # Tier 3 计划
        all_legacy_cleared = (rem_files > 0 and rem_bytes > 0 and planned_legacy_count == len(legacy_dramas))
        if not all_legacy_cleared:
            lines.append("【第三优先级：每日新剧补齐】预计今日配额将由前两级任务消耗完毕（老存货尚未搬空），暂不触发新剧下载。")
        else:
            new_candidates_with_pages, _ = self._collect_tier3_candidates(
                snapshot=snapshot,
                source_catalog=source_catalog,
                catalog_reached_end=catalog_reached_end,
                catalog_last_page=catalog_last_page,
                sync_state=state_copy,
                dry_run=True,
            )
            new_candidates = [d for d, _ in new_candidates_with_pages]
            lines.append(
                f"【第三优先级：每日新剧补齐】一二优先级后预计余量 {bytes_to_gb(rem_bytes):.2f} GB / {rem_files} 集，"
                f"候选未收录新剧 {len(new_candidates)} 部（均已避开双盘已有剧目）："
            )
            for src_drama in new_candidates:
                if rem_files <= 0 or rem_bytes <= 0:
                    break
                detailed = self.source_api.fetch_drama_detail(src_drama) if self.source_api else src_drama
                ep_nums: List[int] = []
                est_bytes = 0
                for ep in sorted(detailed.episodes, key=lambda e: e.episode_num):
                    if rem_files <= 0:
                        break
                    if ep.size_bytes > 0 and rem_bytes < ep.size_bytes:
                        break
                    rem_files -= 1
                    rem_bytes = max(0, rem_bytes - ep.size_bytes)
                    ep_nums.append(ep.episode_num)
                    est_bytes += ep.size_bytes
                if ep_nums:
                    result.new_dramas[detailed.canonical_title] = {
                        "episodes": ep_nums,
                        "bytes": est_bytes,
                    }
                    lines.append(
                        f"  - 《{detailed.canonical_title}》: 预计下载 {format_episode_ranges(ep_nums)} ({len(ep_nums)} 集)"
                    )

        result.dry_run_plan_lines = lines
        est_bytes = 0
        est_files = 0
        for bucket in result.updated_dramas.values():
            est_bytes += int(bucket.get("bytes") or 0)
            est_files += len(bucket.get("new_episodes") or []) + len(bucket.get("migrated_episodes") or [])
        for bucket in result.legacy_migrated.values():
            est_bytes += int(bucket.get("bytes") or 0)
            est_files += len(bucket.get("episodes") or [])
        for bucket in result.new_dramas.values():
            est_bytes += int(bucket.get("bytes") or 0)
            est_files += len(bucket.get("episodes") or [])
        result.run_written_bytes = est_bytes
        result.run_written_files = est_files
