"""短剧视频源接口客户端：严格注入 HGClient/${SOURCE_APP_SECRET}，支持 POST /api/play、HLS 转封装 MP4 与 /proxy/img 封面解密。"""

from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

import requests

from .config import AppConfig
from .utils import drama_match_key, normalize_drama_title, parse_episode_number

DEFAULT_PROBE_PATHS = [
    "/api/health",
    "/api/site/categories/video",
]

DEFAULT_CATALOG_PATHS = [
    "/api/videos",
    "/api/dramas",
    "/api/drama/list",
    "/api/video/list",
    "/api/list",
]

DEFAULT_DETAIL_PATHS = [
    "/api/videos/{id}",
    "/api/videos/{id}/episodes",
    "/api/drama/detail",
    "/api/detail",
]

DEFAULT_PLAY_PATHS = [
    "/api/play",
    "/api/videos/{id}/episodes/{ep}/playback",
    "/api/videos/{id}/play",
]

DEFAULT_SEARCH_PATHS = [
    "/api/search",
]

_ENDED_VALUES = {"1", "true", "ended", "finished", "completed", "complete", "已完结", "完结", "全集"}
_ONGOING_VALUES = {"0", "false", "ongoing", "serial", "updating", "连载中", "更新中", "连载"}

_IMG_AES_KEY = b"f5d965df75336270"
_IMG_AES_IV = b"97b60394abc2fbe1"


def _is_valid_image_bytes(data: bytes) -> bool:
    head = data[:4]
    return head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG") or head.startswith(b"RIFF")


def _decrypt_aes128_cbc_cover(cipher_bytes: bytes) -> bytes:
    """使用与源站图床一致的 AES-128-CBC 无填充解密封面字节流。"""
    if not cipher_bytes or len(cipher_bytes) % 16 != 0:
        return cipher_bytes
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(_IMG_AES_KEY), modes.CBC(_IMG_AES_IV))
        decryptor = cipher.decryptor()
        return decryptor.update(cipher_bytes) + decryptor.finalize()
    except Exception:
        pass

    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        return cipher_bytes
    proc = subprocess.run(
        [
            openssl_bin,
            "enc",
            "-d",
            "-aes-128-cbc",
            "-nopad",
            "-K",
            _IMG_AES_KEY.hex(),
            "-iv",
            _IMG_AES_IV.hex(),
        ],
        input=cipher_bytes,
        capture_output=True,
        timeout=15,
    )
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout
    return cipher_bytes


class SourceApiError(RuntimeError):
    """短剧源站接口异常。"""


class SourceRateLimitError(SourceApiError):
    """源站触发限流（420 / 429）。"""


class QuotaPrecheckExceededError(SourceApiError):
    """预判文件体积超出今日剩余配额。"""


@dataclass
class SourceEpisode:
    """源站单集数据模型。"""

    episode_num: int
    episode_id: str = ""
    title: str = ""
    video_url: str = ""
    direct_url: str = ""
    cdn_headers: Dict[str, str] = field(default_factory=dict)
    size_bytes: int = 0
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SourceDrama:
    """源站短剧数据模型。"""

    drama_id: str
    raw_title: str
    canonical_title: str
    match_key: str = ""
    is_ended: Optional[bool] = None
    total_episodes: int = 0
    cover_url: str = ""
    raw_cover_url: str = ""
    description: str = ""
    rating: str = ""
    tags: List[str] = field(default_factory=list)
    updated_at: str = ""
    episodes: List[SourceEpisode] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


def _extract_list_and_total(payload: Any) -> Tuple[List[Dict[str, Any]], int, bool]:
    """从多样化的 JSON 返回包中提取列表数据、总数与是否还有下一页。"""
    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
        return items, len(items), False

    if not isinstance(payload, dict):
        return [], 0, False

    container: Any = payload.get("data") if "data" in payload else payload
    if isinstance(container, list):
        items = [x for x in container if isinstance(x, dict)]
        total = int(payload.get("total") or len(items))
        return items, total, bool(payload.get("has_more", False))

    if isinstance(container, dict):
        pagination = container.get("pagination") if isinstance(container.get("pagination"), dict) else payload.get("pagination")
        for key in ("items", "list", "dramas", "rows", "records", "results", "videos", "series", "books", "episodes", "chapters"):
            val = container.get(key)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                if isinstance(pagination, dict):
                    total = int(pagination.get("total") or len(items))
                    cur_page = int(pagination.get("page") or 1)
                    total_pages = int(pagination.get("pages") or 0)
                    has_more = (total_pages > 0 and cur_page < total_pages) or bool(container.get("has_more", False))
                else:
                    total = int(container.get("total") or container.get("count") or payload.get("total") or len(items))
                    has_more = bool(container.get("has_more", False))
                return items, total, has_more
    return [], 0, False


def _first_str(data: Dict[str, Any], keys: Tuple[str, ...]) -> str:
    for k in keys:
        val = data.get(k)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _first_int(data: Dict[str, Any], keys: Tuple[str, ...], default: int = 0) -> int:
    for k in keys:
        val = data.get(k)
        if val is not None and str(val).strip() != "":
            try:
                return int(float(str(val).strip()))
            except ValueError:
                continue
    return default


def _parse_ended_flag(data: Dict[str, Any]) -> Optional[bool]:
    for key in ("is_ended", "ended", "is_finished", "finished", "completed", "is_complete"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, bool):
                return val
            s = str(val).strip().lower()
            if s in _ENDED_VALUES:
                return True
            if s in _ONGOING_VALUES:
                return False

    for key in ("status_text", "serial_status", "status", "tag", "state"):
        val = data.get(key)
        if val is not None:
            s = str(val).strip().lower()
            if s in _ENDED_VALUES or "完结" in s or "全集" in s:
                return True
            if s in _ONGOING_VALUES or "连载" in s or "更新" in s:
                return False
    return None


def _is_hls_url(url: str) -> bool:
    low = (url or "").lower()
    return ".m3u8" in low or "/proxy/m3u8" in low


def _extract_cdn_headers(inner: Dict[str, Any]) -> Dict[str, str]:
    cdn = inner.get("cdn")
    if not isinstance(cdn, dict):
        return {}
    headers: Dict[str, str] = {}
    auth_key = str(cdn.get("authKey") or cdn.get("auth_key") or "").strip()
    auth_val = str(cdn.get("authValue") or cdn.get("auth_value") or "").strip()
    if auth_key and auth_val:
        headers[auth_key] = auth_val
    extra = cdn.get("headers")
    if isinstance(extra, dict):
        for k, v in extra.items():
            if k and v is not None:
                headers[str(k)] = str(v)
    return headers


class SourceApiClient:
    """短剧视频源 API 客户端。"""

    def __init__(self, config: AppConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger
        self.base_url = config.source_api_base.rstrip("/")
        self.user_agent = f"HGClient/{config.source_app_secret}"
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json, */*",
            }
        )
        self.profile: Dict[str, Any] = self._load_profile()

    def _load_profile(self) -> Dict[str, Any]:
        if self.config.api_profile_path.is_file():
            try:
                return json.loads(self.config.api_profile_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_profile(self) -> None:
        try:
            self.config.api_profile_path.parent.mkdir(parents=True, exist_ok=True)
            self.config.api_profile_path.write_text(
                json.dumps(self.profile, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def resolve_url(self, raw_url: str) -> str:
        """将相对路径（如 /proxy/... 或 /api/...）解析为完整 URL。"""
        url = (raw_url or "").strip()
        if not url:
            return ""
        if url.startswith("http://") or url.startswith("https://"):
            return url
        return urljoin(f"{self.base_url}/", url.lstrip("/"))

    def resolve_cover_url(self, raw_cover: str) -> str:
        """封面图优先通过服务端 /proxy/img?url=... 获取解密后的标准图片流。"""
        url = (raw_cover or "").strip()
        if not url:
            return ""
        if url.startswith("/proxy/") or url.startswith(f"{self.base_url}/proxy/"):
            return self.resolve_url(url)
        if url.startswith("http://") or url.startswith("https://"):
            return f"{self.base_url}/proxy/img?url={quote(url, safe='')}"
        return self.resolve_url(url)

    def wrap_proxy_m3u8(self, raw_stream_url: str) -> str:
        """将外部 .m3u8 流封装为走源站 /proxy/m3u8?url=... 代理地址。"""
        url = (raw_stream_url or "").strip()
        if not url:
            return ""
        if url.startswith("/proxy/") or url.startswith(f"{self.base_url}/proxy/"):
            return self.resolve_url(url)
        if url.startswith("http://") or url.startswith("https://"):
            return f"{self.base_url}/proxy/m3u8?url={quote(url, safe='')}"
        return self.resolve_url(url)

    def _request_json(
        self,
        method: str,
        path_or_url: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any, Dict[str, str]]:
        url = self.resolve_url(path_or_url)
        try:
            resp = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                headers={"User-Agent": self.user_agent},
                timeout=self.config.source_api_timeout,
            )
        except requests.RequestException as exc:
            raise SourceApiError(f"请求源站接口 {path_or_url} 失败: {exc}") from exc

        if resp.status_code in (420, 429):
            raise SourceRateLimitError(f"源站接口 {path_or_url} 触发限流 HTTP {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            data = None
        return resp.status_code, data, dict(resp.headers)

    def _get_json(self, path_or_url: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any, Dict[str, str]]:
        return self._request_json("GET", path_or_url, params=params)

    def _post_json(self, path_or_url: str, json_body: Dict[str, Any]) -> Tuple[int, Any, Dict[str, str]]:
        return self._request_json("POST", path_or_url, json_body=json_body)

    def probe_endpoints(self, check_cover: bool = False) -> Dict[str, Any]:
        """探测 /api/* 路由、POST /api/play 与 ffmpeg 可用性。"""
        catalog_candidates = (
            self.config.source_catalog_paths
            or ([self.profile["catalog_path"]] if self.profile.get("catalog_path") else [])
            + [p for p in DEFAULT_CATALOG_PATHS if p != self.profile.get("catalog_path")]
        )
        detail_candidates = (
            self.config.source_detail_paths
            or ([self.profile["detail_path"]] if self.profile.get("detail_path") else [])
            + [p for p in DEFAULT_DETAIL_PATHS if p != self.profile.get("detail_path")]
        )

        report: Dict[str, Any] = {
            "base_url": self.base_url,
            "user_agent_header": "HGClient/***",
            "ffmpeg_installed": bool(shutil.which("ffmpeg")),
            "catalog_path": None,
            "catalog_sample_keys": [],
            "detail_path": None,
            "detail_sample_keys": [],
            "episode_sample_keys": [],
            "play_path": None,
            "play_stream_keys": [],
            "play_is_hls": None,
            "cover_proxy_status": None,
        }

        sample_drama_id = ""
        sample_cover = ""
        for path in catalog_candidates:
            for params in ({"page": 1}, {"page": 1, "limit": 20}, None):
                try:
                    status, data, _ = self._get_json(path, params=params)
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status != 200 or data is None:
                    continue
                items, _, _ = _extract_list_and_total(data)
                if items:
                    report["catalog_path"] = path
                    report["catalog_sample_keys"] = sorted(items[0].keys())
                    self.profile["catalog_path"] = path
                    sample_drama_id = _first_str(
                        items[0], ("id", "drama_id", "book_id", "series_id", "vid", "shortplay_id", "code")
                    )
                    sample_cover = _first_str(items[0], ("cover", "poster", "cover_url"))
                    break
            if report["catalog_path"]:
                break

        if sample_drama_id:
            for path in detail_candidates:
                attempts: List[Tuple[str, Optional[Dict[str, Any]]]] = []
                if "{id}" in path:
                    attempts.append((path.replace("{id}", sample_drama_id), None))
                else:
                    for param_key in ("id", "video_id", "drama_id"):
                        attempts.append((path, {param_key: sample_drama_id}))

                for req_path, params in attempts:
                    try:
                        status, data, _ = self._get_json(req_path, params=params)
                    except SourceRateLimitError:
                        raise
                    except SourceApiError:
                        continue
                    if status != 200 or data is None:
                        continue
                    eps, _, _ = _extract_list_and_total(data)
                    inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
                    if eps or (
                        isinstance(inner, dict)
                        and any(k in inner for k in ("episodes", "chapters", "play_list", "videos"))
                    ):
                        report["detail_path"] = path
                        if params:
                            report["detail_param_key"] = next(iter(params.keys()))
                        if isinstance(inner, dict):
                            report["detail_sample_keys"] = sorted(inner.keys())
                        if eps:
                            report["episode_sample_keys"] = sorted(eps[0].keys())
                        self.profile["detail_path"] = path
                        if params:
                            self.profile["detail_param_key"] = next(iter(params.keys()))
                        else:
                            self.profile.pop("detail_param_key", None)

                        dummy_drama = SourceDrama(
                            drama_id=sample_drama_id,
                            raw_title="sample",
                            canonical_title="sample",
                        )
                        ep_obj = self._normalize_episode(eps[0], 1) if eps else SourceEpisode(episode_num=1)
                        if ep_obj and not ep_obj.video_url:
                            resolved_play = self.resolve_episode_url(dummy_drama, ep_obj)
                            if resolved_play:
                                report["play_path"] = self.profile.get("play_path") or "/api/play"
                                report["play_stream_keys"] = list(ep_obj.raw.get("_stream_keys") or [])
                                report["play_is_hls"] = _is_hls_url(resolved_play)
                                try:
                                    d_headers = dict(ep_obj.cdn_headers)
                                    if resolved_play.startswith(self.base_url):
                                        d_headers["User-Agent"] = self.user_agent
                                    m3u8_resp = self.session.get(
                                        resolved_play,
                                        headers=d_headers,
                                        timeout=self.config.source_api_timeout,
                                    )
                                    report["play_direct_status"] = m3u8_resp.status_code
                                    report["play_direct_is_m3u8"] = "#EXTM3U" in (m3u8_resp.text[:200] or "")
                                except Exception as exc:
                                    report["play_direct_error"] = str(exc)[:120]
                        break
                if report["detail_path"]:
                    break

        if check_cover and sample_cover:
            report["cover_is_relative"] = not sample_cover.startswith("http")
            try:
                cov_url = self.resolve_cover_url(sample_cover)
                cov_resp = self.session.get(
                    cov_url,
                    headers={"User-Agent": self.user_agent},
                    timeout=self.config.source_api_timeout,
                )
                report["cover_proxy_status"] = cov_resp.status_code
                report["cover_proxy_content_type"] = cov_resp.headers.get("Content-Type", "")
                if cov_resp.status_code != 200:
                    report["cover_proxy_msg"] = cov_resp.text[:160]
            except Exception as exc:
                report["cover_proxy_error"] = str(exc)[:120]

            if sample_cover.startswith("http"):
                try:
                    dc_resp = self.session.get(
                        sample_cover,
                        headers={"User-Agent": self.user_agent},
                        timeout=self.config.source_api_timeout,
                    )
                    report["cover_direct_status"] = dc_resp.status_code
                    report["cover_direct_content_type"] = dc_resp.headers.get("Content-Type", "")
                    report["cover_direct_is_valid_image"] = _is_valid_image_bytes(dc_resp.content)
                    if not report["cover_direct_is_valid_image"] and dc_resp.status_code == 200:
                        decrypted = _decrypt_aes128_cbc_cover(dc_resp.content)
                        report["cover_decrypted_valid_image"] = _is_valid_image_bytes(decrypted)
                except Exception as exc:
                    report["cover_direct_error"] = str(exc)[:120]

        if report["catalog_path"] or report["detail_path"]:
            self._save_profile()
        return report

    def _normalize_episode(self, item: Dict[str, Any], fallback_index: int) -> Optional[SourceEpisode]:
        ep_num = _first_int(item, ("ep_num", "episode", "ep", "episode_num", "index", "sort", "num", "chapter_num", "seq"), 0)
        ep_title = _first_str(item, ("title", "name", "episode_title", "chapter_name"))
        if ep_num <= 0 and ep_title:
            parsed = parse_episode_number(ep_title)
            if parsed:
                ep_num = parsed
        if ep_num <= 0:
            ep_num = fallback_index

        raw_url = _first_str(
            item,
            ("video_url", "play_url", "proxy_url", "url", "mp4_url", "download_url", "src", "stream_url"),
        )
        resolved = self.resolve_url(raw_url) if raw_url else ""
        ep_id = _first_str(item, ("id", "episode_id", "video_id", "chapter_id", "vid"))
        size_bytes = _first_int(item, ("size", "size_bytes", "file_size"), 0)
        return SourceEpisode(
            episode_num=ep_num,
            episode_id=ep_id,
            title=ep_title,
            video_url=resolved,
            direct_url=resolved,
            size_bytes=size_bytes,
            raw=item,
        )

    def _normalize_drama(self, item: Dict[str, Any]) -> Optional[SourceDrama]:
        raw_title = _first_str(item, ("title", "name", "drama_name", "book_name", "series_name"))
        if not raw_title:
            return None
        canonical_title, title_ended = normalize_drama_title(raw_title)
        match_key = drama_match_key(raw_title)
        api_ended = _parse_ended_flag(item)
        is_ended = api_ended if api_ended is not None else title_ended

        drama_id = _first_str(item, ("id", "drama_id", "book_id", "series_id", "vid", "shortplay_id", "code"))
        cover = _first_str(item, ("cover", "poster", "cover_url", "poster_url", "thumb", "img", "image"))
        cover_url = self.resolve_cover_url(cover) if cover else ""
        desc = _first_str(item, ("description", "intro", "summary", "desc", "synopsis", "plot"))
        rating = _first_str(item, ("score", "rating", "rate", "douban_score", "star", "grade"))
        updated_at = _first_str(item, ("updated_at", "update_time", "last_ep_at", "new_at", "last_update", "mtime", "modified"))

        tags: List[str] = []
        for tag_key in ("tags", "tag_list", "categories", "category", "genre", "type_name", "label"):
            val = item.get(tag_key)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, dict):
                        name = _first_str(entry, ("name", "title", "label"))
                        if name and name not in tags:
                            tags.append(name)
                    elif str(entry).strip():
                        s = str(entry).strip()
                        if s not in tags:
                            tags.append(s)
            elif isinstance(val, str) and val.strip():
                for part in re.split(r"[,，/|、\s]+", val.strip()):
                    if part and part not in tags:
                        tags.append(part)

        total_eps = _first_int(
            item,
            ("total_episodes", "episode_count", "episodes_count", "chapters_count", "last_episode", "total"),
            0,
        )

        episodes: List[SourceEpisode] = []
        raw_eps = None
        for key in ("episodes", "chapters", "play_list", "videos", "items", "list"):
            if isinstance(item.get(key), list):
                raw_eps = item[key]
                break
        if raw_eps:
            for idx, ep_item in enumerate(raw_eps, start=1):
                if isinstance(ep_item, dict):
                    ep = self._normalize_episode(ep_item, idx)
                    if ep:
                        episodes.append(ep)
            episodes.sort(key=lambda e: e.episode_num)
            if total_eps <= 0 and episodes:
                total_eps = max(e.episode_num for e in episodes)

        return SourceDrama(
            drama_id=drama_id,
            raw_title=raw_title,
            canonical_title=canonical_title,
            match_key=match_key,
            is_ended=is_ended,
            total_episodes=total_eps,
            cover_url=cover_url,
            raw_cover_url=cover,
            description=desc,
            rating=rating,
            tags=tags,
            updated_at=updated_at,
            episodes=episodes,
            raw=item,
        )

    def has_cached_routes(self) -> bool:
        """判断是否已有配置或缓存的目录/详情接口路由。"""
        has_catalog = bool(self.config.source_catalog_paths or self.profile.get("catalog_path"))
        has_detail = bool(self.config.source_detail_paths or self.profile.get("detail_path"))
        return has_catalog and has_detail

    def cached_route_summary(self) -> Dict[str, Any]:
        """返回当前已生效或缓存的接口路由摘要。"""
        catalog_path = (
            self.config.source_catalog_paths[0]
            if self.config.source_catalog_paths
            else self.profile.get("catalog_path")
        )
        detail_path = (
            self.config.source_detail_paths[0]
            if self.config.source_detail_paths
            else self.profile.get("detail_path")
        )
        play_path = (
            self.config.source_play_paths[0]
            if self.config.source_play_paths
            else self.profile.get("play_path")
        )
        return {
            "catalog_path": catalog_path,
            "detail_path": detail_path,
            "play_path": play_path,
            "skipped_probe": True,
        }

    def fetch_catalog_window(
        self,
        start_page: int = 1,
        max_pages: Optional[int] = None,
    ) -> Tuple[List[SourceDrama], bool, int]:
        """按页码窗口获取源站短剧目录，返回 (剧目列表, 是否已翻到末尾, 实际拉取的最后页码)。"""
        from_config = bool(self.config.source_catalog_paths)
        catalog_path = (
            self.config.source_catalog_paths[0]
            if from_config
            else self.profile.get("catalog_path")
        )
        if not catalog_path:
            probe = self.probe_endpoints()
            catalog_path = probe.get("catalog_path")
        if not catalog_path:
            raise SourceApiError(
                "未能在 SOURCE_API_BASE 探测到可用的目录接口 (/api/*)，请在 .env 中配置 SOURCE_API_CATALOG_PATHS。"
            )

        begin_page = max(1, int(start_page))
        page_limit = max(1, int(max_pages if max_pages is not None else self.config.source_catalog_max_pages))
        end_page = begin_page + page_limit - 1

        dramas_by_key: Dict[str, SourceDrama] = {}
        reached_end = False
        last_page = begin_page - 1

        for page in range(begin_page, end_page + 1):
            try:
                status, data, _ = self._get_json(catalog_path, params={"page": page})
            except SourceRateLimitError:
                raise
            except SourceApiError:
                if page == begin_page and begin_page == 1 and not from_config and self.profile.get("catalog_path"):
                    # 缓存的目录路由失效时自愈重探一次
                    self.profile.pop("catalog_path", None)
                    probe = self.probe_endpoints()
                    new_path = probe.get("catalog_path")
                    if new_path and new_path != catalog_path:
                        catalog_path = new_path
                        status, data, _ = self._get_json(catalog_path, params={"page": page})
                    else:
                        raise
                else:
                    raise
            if status != 200 or data is None:
                if page == begin_page and begin_page == 1 and not from_config and self.profile.get("catalog_path"):
                    self.profile.pop("catalog_path", None)
                    probe = self.probe_endpoints()
                    new_path = probe.get("catalog_path")
                    if new_path and new_path != catalog_path:
                        catalog_path = new_path
                        status, data, _ = self._get_json(catalog_path, params={"page": page})
                        if status != 200 or data is None:
                            reached_end = True
                            break
                    else:
                        reached_end = True
                        break
                else:
                    reached_end = True
                    break
            last_page = page
            items, _, has_more = _extract_list_and_total(data)
            if not items:
                reached_end = True
                break
            for item in items:
                drama = self._normalize_drama(item)
                if drama and drama.match_key not in dramas_by_key:
                    dramas_by_key[drama.match_key] = drama
            if not has_more:
                reached_end = True
                break
        return list(dramas_by_key.values()), reached_end, last_page

    def fetch_catalog(self, max_pages: Optional[int] = None) -> List[SourceDrama]:
        """获取源站短剧目录（默认最多拉取配置页数，支持分页与 data.pagination 自动判断下一页）。"""
        dramas, _, _ = self.fetch_catalog_window(start_page=1, max_pages=max_pages)
        return dramas

    def search_drama(self, title: str, max_pages: int = 2) -> Optional[SourceDrama]:
        """按标准剧名调用 GET /api/search?q=<关键词>&page=<页码> 反查源站。"""
        cleaned_title, _ = normalize_drama_title(title)
        target_key = drama_match_key(cleaned_title)
        if not cleaned_title:
            return None

        search_candidates = (
            self.config.source_search_paths
            or ([self.profile["search_path"]] if self.profile.get("search_path") else [])
            + [p for p in DEFAULT_SEARCH_PATHS if p != self.profile.get("search_path")]
        )
        for path in search_candidates:
            for page in range(1, max_pages + 1):
                try:
                    status, data, _ = self._get_json(path, params={"q": cleaned_title, "page": page})
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    break
                if status != 200 or data is None:
                    break
                items, _, has_more = _extract_list_and_total(data)
                if not items:
                    break
                for item in items:
                    parsed = self._normalize_drama(item)
                    if parsed and parsed.match_key == target_key:
                        self.profile["search_path"] = path
                        self._save_profile()
                        return self.fetch_drama_detail(parsed)
                if not has_more:
                    break
        return None

    def lookup_drama(
        self,
        title: str,
        catalog_by_key: Optional[Dict[str, SourceDrama]] = None,
    ) -> Optional[SourceDrama]:
        """优先从已拉取目录匹配，未命中则调用 /api/search?q=... 反查源站。"""
        target_key = drama_match_key(title)
        if catalog_by_key and target_key in catalog_by_key:
            return self.fetch_drama_detail(catalog_by_key[target_key])
        return self.search_drama(title)

    def fetch_drama_detail(self, drama: SourceDrama) -> SourceDrama:
        """获取短剧详情与完整分集列表。"""
        if drama.episodes and all(ep.video_url for ep in drama.episodes):
            return drama

        detail_candidates = (
            self.config.source_detail_paths
            or ([self.profile["detail_path"]] if self.profile.get("detail_path") else [])
            + [p for p in DEFAULT_DETAIL_PATHS if p != self.profile.get("detail_path")]
        )
        param_keys = (
            [self.profile["detail_param_key"]]
            if self.profile.get("detail_param_key")
            else ["id", "video_id", "drama_id"]
        )

        for path in detail_candidates:
            attempts: List[Tuple[str, Optional[Dict[str, Any]]]] = []
            if drama.drama_id:
                if "{id}" in path:
                    attempts.append((path.replace("{id}", drama.drama_id), None))
                else:
                    for pkey in param_keys:
                        attempts.append((path, {pkey: drama.drama_id}))
                    attempts.append((f"{path.rstrip('/')}/{drama.drama_id}", None))
            elif "{id}" not in path:
                attempts.append((path, {"q": drama.canonical_title}))

            for req_path, params in attempts:
                try:
                    status, data, _ = self._get_json(req_path, params=params)
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status != 200 or data is None:
                    continue

                inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
                if isinstance(inner, dict):
                    parsed = self._normalize_drama({**drama.raw, **inner})
                    if parsed and parsed.episodes:
                        self.profile["detail_path"] = path
                        if params:
                            self.profile["detail_param_key"] = next(iter(params.keys()))
                        self._save_profile()
                        return parsed

                eps, _, _ = _extract_list_and_total(data)
                if eps:
                    normalized_eps = []
                    for idx, ep_item in enumerate(eps, start=1):
                        ep = self._normalize_episode(ep_item, idx)
                        if ep:
                            normalized_eps.append(ep)
                    normalized_eps.sort(key=lambda e: e.episode_num)
                    drama.episodes = normalized_eps
                    if normalized_eps and drama.total_episodes <= 0:
                        drama.total_episodes = max(e.episode_num for e in normalized_eps)
                    self.profile["detail_path"] = path
                    self._save_profile()
                    return drama

        return drama

    def resolve_episode_url(self, drama: SourceDrama, ep: SourceEpisode) -> str:
        """调用 POST /api/play 获取单集 streams（优先 main/hevc），并返回最适配的播放流地址。"""
        if ep.video_url:
            return ep.video_url

        play_candidates = (
            self.config.source_play_paths
            or ([self.profile["play_path"]] if self.profile.get("play_path") else [])
            + [p for p in DEFAULT_PLAY_PATHS if p != self.profile.get("play_path")]
        )
        vid_val: Any = int(drama.drama_id) if drama.drama_id.isdigit() else drama.drama_id

        for path in play_candidates:
            try:
                if "{id}" in path and "{ep}" in path:
                    if not drama.drama_id:
                        continue
                    req_path = path.replace("{id}", drama.drama_id).replace("{ep}", str(ep.episode_num))
                    status, data, _ = self._post_json(req_path, json_body={})
                elif "{id}" in path:
                    if not drama.drama_id:
                        continue
                    req_path = path.replace("{id}", drama.drama_id)
                    status, data, _ = self._post_json(req_path, json_body={"ep": ep.episode_num})
                else:
                    status, data, _ = self._post_json(path, json_body={"id": vid_val, "ep": ep.episode_num})
            except SourceRateLimitError:
                raise
            except SourceApiError:
                continue

            if status != 200 or not isinstance(data, dict):
                continue

            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            if not isinstance(inner, dict):
                continue

            ep.cdn_headers = _extract_cdn_headers(inner)
            streams = inner.get("streams")
            raw_url = ""
            if isinstance(streams, dict) and streams:
                ep.raw["_stream_keys"] = sorted(streams.keys())
                pref = self.config.source_stream_quality
                for key in (pref, "main", "hevc", "preview"):
                    val = streams.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_url = val.strip()
                        break
            if not raw_url:
                raw_url = _first_str(inner, ("video_url", "play_url", "proxy_url", "url", "mp4_url", "src"))

            if raw_url:
                self.profile["play_path"] = path
                self._save_profile()
                direct_resolved = self.resolve_url(raw_url)
                ep.direct_url = direct_resolved
                if _is_hls_url(direct_resolved) and self.config.source_use_proxy_m3u8:
                    ep.video_url = self.wrap_proxy_m3u8(direct_resolved)
                else:
                    ep.video_url = direct_resolved
                return ep.video_url

        return ""

    def head_content_length(self, url: str, extra_headers: Optional[Dict[str, str]] = None) -> int:
        """尝试通过 HEAD 获取非 HLS 文件大小；HLS 清单跳过并返回 0。"""
        resolved = self.resolve_url(url)
        if not resolved or _is_hls_url(resolved):
            return 0
        try:
            headers = dict(extra_headers or {})
            headers["User-Agent"] = self.user_agent
            resp = self.session.head(
                resolved,
                headers=headers,
                allow_redirects=True,
                timeout=self.config.source_api_timeout,
            )
            if resp.status_code in (420, 429):
                raise SourceRateLimitError(f"HEAD 探测触发限流: HTTP {resp.status_code}")
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl and cl.isdigit() else 0
        except SourceRateLimitError:
            raise
        except Exception:
            return 0

    def _run_ffmpeg_hls(
        self,
        hls_url: str,
        part_path: Path,
        max_allowed_bytes: Optional[int],
        extra_headers: Optional[Dict[str, str]] = None,
        use_aac_bsf: bool = True,
    ) -> int:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise SourceApiError("系统未安装 ffmpeg，无法将 HLS (.m3u8) 视频流封装为 .mp4。")

        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-user_agent",
            self.user_agent,
        ]
        if extra_headers:
            header_blob = "".join(f"{k}: {v}\r\n" for k, v in extra_headers.items())
            cmd.extend(["-headers", header_blob])
        cmd.extend(["-i", hls_url, "-c", "copy"])
        if use_aac_bsf:
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
        cmd.extend(["-movflags", "+faststart", str(part_path)])

        deadline = time.monotonic() + self.config.source_download_timeout

        with tempfile.TemporaryFile(mode="w+b") as stderr_fp:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=stderr_fp,
            )
            try:
                while proc.poll() is None:
                    if time.monotonic() > deadline:
                        proc.kill()
                        proc.wait(timeout=5)
                        raise SourceApiError(f"ffmpeg 下载 HLS 超时（超过 {self.config.source_download_timeout} 秒）")
                    if max_allowed_bytes is not None and part_path.exists():
                        cur_size = part_path.stat().st_size
                        if cur_size > max_allowed_bytes:
                            proc.kill()
                            proc.wait(timeout=5)
                            raise QuotaPrecheckExceededError(
                                f"视频封装已达 {cur_size} 字节，超出今日剩余可用配额 ({max_allowed_bytes} 字节)，已中止下载。"
                            )
                    time.sleep(0.5)

                proc.wait(timeout=5)
                stderr_fp.seek(0)
                stderr_text = stderr_fp.read().decode("utf-8", errors="replace")
                if proc.returncode != 0:
                    if use_aac_bsf and "aac_adtstoasc" in stderr_text:
                        if part_path.exists():
                            part_path.unlink(missing_ok=True)
                        return self._run_ffmpeg_hls(
                            hls_url, part_path, max_allowed_bytes, extra_headers=extra_headers, use_aac_bsf=False
                        )
                    raise SourceApiError(f"ffmpeg 合并 HLS 失败 (rc={proc.returncode}): {stderr_text.strip()[-300:]}")
            except Exception:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                raise

        if not part_path.is_file() or part_path.stat().st_size <= 0:
            raise SourceApiError("ffmpeg 输出 MP4 文件为空。")

        final_size = part_path.stat().st_size
        if max_allowed_bytes is not None and final_size > max_allowed_bytes:
            raise QuotaPrecheckExceededError(
                f"视频大小 ({final_size} 字节) 超出今日剩余可用配额 ({max_allowed_bytes} 字节)。"
            )
        return final_size

    def download_cover_to_file(
        self,
        drama: SourceDrama,
        dest_path: Path,
        max_allowed_bytes: Optional[int] = None,
    ) -> int:
        """下载封面图并自动完成 AES-128-CBC 本地解密（若直连失败再回退 /proxy/img）。"""
        candidates: List[str] = []
        if drama.raw_cover_url:
            direct = self.resolve_url(drama.raw_cover_url)
            if direct:
                candidates.append(direct)
        if drama.cover_url and drama.cover_url not in candidates:
            candidates.append(drama.cover_url)

        last_exc: Optional[Exception] = None
        for idx, cand in enumerate(candidates):
            try:
                self.download_to_file(
                    cand,
                    dest_path,
                    max_allowed_bytes=max_allowed_bytes,
                    expect_video=False,
                )
                raw_bytes = dest_path.read_bytes()
                if _is_valid_image_bytes(raw_bytes):
                    return len(raw_bytes)
                decrypted = _decrypt_aes128_cbc_cover(raw_bytes)
                if _is_valid_image_bytes(decrypted):
                    dest_path.write_bytes(decrypted)
                    return len(decrypted)
                dest_path.unlink(missing_ok=True)
                raise SourceApiError("下载到的封面既非明文图片也无法用 AES-128-CBC 解密还原")
            except SourceRateLimitError:
                raise
            except Exception as exc:
                dest_path.unlink(missing_ok=True)
                last_exc = exc
                if idx + 1 < len(candidates):
                    continue
        if last_exc:
            raise last_exc
        raise SourceApiError("封面地址为空。")

    def download_episode_to_file(
        self,
        ep: SourceEpisode,
        play_url: str,
        dest_path: Path,
        max_allowed_bytes: Optional[int] = None,
    ) -> int:
        """下载单集视频（优先直连 HLS/MP4，失败时自动尝试代理流回退）。"""
        resolved = self.resolve_url(play_url)
        if not resolved:
            raise SourceApiError("下载地址为空。")

        if _is_hls_url(resolved):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            part_path = dest_path.with_name(dest_path.stem + ".part.mp4")
            if part_path.exists():
                part_path.unlink()
            is_proxy = resolved.startswith(f"{self.base_url}/proxy/")
            try:
                written = self._run_ffmpeg_hls(
                    resolved,
                    part_path,
                    max_allowed_bytes=max_allowed_bytes,
                    extra_headers=(None if is_proxy else (ep.cdn_headers or None)),
                )
                part_path.replace(dest_path)
                return written
            except QuotaPrecheckExceededError:
                part_path.unlink(missing_ok=True)
                raise
            except SourceApiError as exc:
                part_path.unlink(missing_ok=True)
                fallback_url = (
                    ep.direct_url
                    if (is_proxy and ep.direct_url and ep.direct_url != resolved)
                    else (self.wrap_proxy_m3u8(resolved) if not is_proxy else "")
                )
                if fallback_url and fallback_url != resolved:
                    self.logger.warning("主线路下载失败，尝试回退备用线路: %s", exc)
                    fb_is_proxy = fallback_url.startswith(f"{self.base_url}/proxy/")
                    written = self._run_ffmpeg_hls(
                        fallback_url,
                        part_path,
                        max_allowed_bytes=max_allowed_bytes,
                        extra_headers=(None if fb_is_proxy else (ep.cdn_headers or None)),
                    )
                    part_path.replace(dest_path)
                    return written
                raise

        return self.download_to_file(resolved, dest_path, max_allowed_bytes=max_allowed_bytes, expect_video=True)

    def download_to_file(
        self,
        url: str,
        dest_path: Path,
        max_allowed_bytes: Optional[int] = None,
        expect_video: bool = True,
    ) -> int:
        """流式下载图片或直链 MP4 文件到本地（若识别为 .m3u8 清单则自动转交 ffmpeg 封装）。"""
        resolved = self.resolve_url(url)
        if not resolved:
            raise SourceApiError("下载地址为空。")

        if expect_video and _is_hls_url(resolved):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            part_path = dest_path.with_name(dest_path.stem + ".part.mp4")
            if part_path.exists():
                part_path.unlink()
            try:
                written = self._run_ffmpeg_hls(resolved, part_path, max_allowed_bytes=max_allowed_bytes)
                part_path.replace(dest_path)
                return written
            except Exception:
                part_path.unlink(missing_ok=True)
                raise

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_name(dest_path.name + ".part")
        if part_path.exists():
            part_path.unlink()

        written = 0
        try:
            with self.session.get(
                resolved,
                headers={"User-Agent": self.user_agent},
                stream=True,
                allow_redirects=True,
                timeout=self.config.source_download_timeout,
            ) as resp:
                if resp.status_code in (420, 429):
                    raise SourceRateLimitError(f"源站下载触发限流: HTTP {resp.status_code}")
                resp.raise_for_status()

                content_type = (resp.headers.get("Content-Type") or "").lower()
                if expect_video and "mpegurl" in content_type:
                    # 响应体实际为 m3u8 清单时自动切换 ffmpeg
                    resp.close()
                    mp4_part = dest_path.with_name(dest_path.stem + ".part.mp4")
                    try:
                        written = self._run_ffmpeg_hls(resolved, mp4_part, max_allowed_bytes=max_allowed_bytes)
                        mp4_part.replace(dest_path)
                        return written
                    except Exception:
                        mp4_part.unlink(missing_ok=True)
                        raise

                if "text/html" in content_type or "application/json" in content_type:
                    snippet = resp.text[:200] if hasattr(resp, "text") else ""
                    raise SourceApiError(f"下载地址返回非媒体内容 ({content_type}): {snippet}")

                cl_header = resp.headers.get("Content-Length")
                if max_allowed_bytes is not None and cl_header and cl_header.isdigit():
                    declared = int(cl_header)
                    if declared > max_allowed_bytes:
                        raise QuotaPrecheckExceededError(
                            f"待下载文件大小 ({declared} 字节) 超出今日剩余可用配额 ({max_allowed_bytes} 字节)。"
                        )

                with open(part_path, "wb") as fp:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if max_allowed_bytes is not None and written > max_allowed_bytes:
                            raise QuotaPrecheckExceededError(
                                f"下载流已达 {written} 字节，超出今日剩余可用配额 ({max_allowed_bytes} 字节)，已中止下载。"
                            )
                        fp.write(chunk)
        except Exception:
            if part_path.exists():
                part_path.unlink()
            raise

        if written <= 0:
            if part_path.exists():
                part_path.unlink()
            raise SourceApiError(f"从源站下载得到空文件: {resolved}")

        part_path.replace(dest_path)
        return written

    def sleep_after_download(self) -> None:
        """遵守源站接口保护：单集下载后随机停顿 2~5 秒。"""
        delay = random.uniform(self.config.download_delay_min, self.config.download_delay_max)
        if delay > 0:
            time.sleep(delay)
