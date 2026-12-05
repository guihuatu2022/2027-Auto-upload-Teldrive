"""短剧视频源接口客户端：严格注入 HGClient/${SOURCE_APP_SECRET}，支持 /api/* 自动探测与多字段兼容。"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

from .config import AppConfig
from .utils import drama_match_key, normalize_drama_title, parse_episode_number

DEFAULT_PROBE_PATHS = [
    "/api/health",
    "/api/status",
    "/api/info",
    "/api/config",
    "/api/categories",
    "/api/openapi.json",
]

DEFAULT_CATALOG_PATHS = [
    "/api/videos",
    "/api/dramas",
    "/api/drama/list",
    "/api/video/list",
    "/api/list",
    "/api/shortplay/list",
    "/api/series/list",
    "/api/updates",
    "/api/latest",
    "/api/hot",
    "/api/recommend",
    "/api/search",
]

DEFAULT_DETAIL_PATHS = [
    "/api/videos/{id}/episodes",
    "/api/videos/{id}",
    "/api/videos/{id}/detail",
    "/api/videos/{id}/chapters",
    "/api/video/{id}/episodes",
    "/api/video/{id}",
    "/api/videos/detail",
    "/api/video/detail",
    "/api/video/episodes",
    "/api/video/info",
    "/api/episodes",
    "/api/chapters",
    "/api/drama/detail",
    "/api/drama/info",
    "/api/drama/episodes",
    "/api/dramas/{id}",
    "/api/dramas/{id}/episodes",
    "/api/detail",
    "/api/info",
    "/api/series/detail",
]

DEFAULT_PLAY_PATHS = [
    "/api/videos/{id}/play",
    "/api/videos/{id}/episodes/{ep}",
    "/api/videos/{id}/episodes/{ep}/play",
    "/api/episodes/{ep_id}/play",
    "/api/episodes/{ep_id}",
    "/api/videos/play",
    "/api/video/play",
    "/api/play",
    "/api/video/url",
    "/api/episode/url",
    "/api/drama/play",
    "/api/parse",
]

DEFAULT_SEARCH_PATHS = [
    "/api/videos",
    "/api/search",
    "/api/videos/search",
    "/api/drama/search",
    "/api/dramas/search",
    "/api/dramas",
    "/api/drama/list",
    "/api/list",
]

_ENDED_VALUES = {"1", "true", "ended", "finished", "completed", "complete", "已完结", "完结", "全集"}
_ONGOING_VALUES = {"0", "false", "ongoing", "serial", "updating", "连载中", "更新中", "连载"}


class SourceApiError(RuntimeError):
    """短剧源站接口异常。"""


class SourceRateLimitError(SourceApiError):
    """源站触发限流（420 / 429）。"""


@dataclass
class SourceEpisode:
    """源站单集数据模型。"""

    episode_num: int
    episode_id: str = ""
    title: str = ""
    video_url: str = ""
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
        for key in ("list", "items", "dramas", "rows", "records", "results", "videos", "series", "books", "episodes", "chapters"):
            val = container.get(key)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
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

    def _get_json(self, path_or_url: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any, Dict[str, str]]:
        url = self.resolve_url(path_or_url)
        try:
            resp = self.session.get(
                url,
                params=params,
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

    def probe_endpoints(self) -> Dict[str, Any]:
        """探测 /api/* 路径及响应字段结构（自动兼容不同后端路由）。"""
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
            "probe_hits": [],
            "catalog_path": None,
            "catalog_sample_keys": [],
            "detail_path": None,
            "detail_sample_keys": [],
        }

        for path in DEFAULT_PROBE_PATHS:
            try:
                status, data, _ = self._get_json(path)
                if status == 200 and data is not None:
                    keys = list(data.keys()) if isinstance(data, dict) else ["<list>"]
                    report["probe_hits"].append({"path": path, "status": status, "keys": keys[:10]})
            except SourceApiError:
                continue

        sample_drama_id = ""
        for path in catalog_candidates:
            for params in ({"page": 1, "limit": 20}, {"page": 1, "page_size": 20}, None):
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
                    self.profile["catalog_params_style"] = list(params.keys()) if params else []
                    sample_drama_id = _first_str(
                        items[0], ("id", "drama_id", "book_id", "series_id", "vid", "shortplay_id", "code")
                    )
                    break
            if report["catalog_path"]:
                break

        if sample_drama_id:
            for path in detail_candidates:
                attempts: List[Tuple[str, Optional[Dict[str, Any]]]] = []
                if "{id}" in path:
                    attempts.append((path.replace("{id}", sample_drama_id), None))
                else:
                    for param_key in ("id", "video_id", "drama_id", "book_id", "series_id", "vid"):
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
                    if isinstance(inner, dict):
                        report["probe_hits"].append(
                            {"path": req_path, "status": status, "keys": sorted(inner.keys())[:15]}
                        )
                    elif isinstance(data, list) and data:
                        report["probe_hits"].append({"path": req_path, "status": status, "keys": ["<list>"]})
                    if eps or (
                        isinstance(inner, dict)
                        and any(k in inner for k in ("episodes", "chapters", "play_list", "videos", "url", "video_url"))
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

                        # 检查剧集详情内的 video_api / video_url / video_type 及分集切集方式
                        if isinstance(inner, dict):
                            v_api = str(inner.get("video_api") or "")
                            v_url = str(inner.get("video_url") or "")
                            v_type = str(inner.get("video_type") or "")
                            report["video_meta_probe"] = {
                                "video_type": v_type,
                                "has_video_key": bool(inner.get("video_key")),
                                "has_video_iv": bool(inner.get("video_iv")),
                                "video_api_path": urlparse(v_api).path if v_api else "",
                                "video_url_path": urlparse(v_url).path if v_url else "",
                                "video_url_is_relative": bool(v_url and not v_url.startswith("http")),
                            }
                            if v_url:
                                try:
                                    head_resp = self.session.head(
                                        self.resolve_url(v_url),
                                        headers={"User-Agent": self.user_agent},
                                        allow_redirects=True,
                                        timeout=self.config.source_api_timeout,
                                    )
                                    report["video_meta_probe"]["video_url_head_status"] = head_resp.status_code
                                    report["video_meta_probe"]["video_url_content_type"] = head_resp.headers.get("Content-Type", "")
                                    report["video_meta_probe"]["video_url_content_length"] = head_resp.headers.get("Content-Length", "")
                                except Exception as exc:
                                    report["video_meta_probe"]["video_url_head_error"] = str(exc)[:120]

                            # 探测切集参数（例如 /api/videos/12?ep=2）或 video_api 是否返回单集播放地址
                            if "{id}" in path:
                                base_detail = path.replace("{id}", sample_drama_id)
                                for ep_param in ("ep", "ep_num", "episode"):
                                    try:
                                        st2, d2, _ = self._get_json(base_detail, params={ep_param: 2})
                                        if st2 == 200 and isinstance(d2, dict):
                                            in2 = d2.get("data") if isinstance(d2.get("data"), dict) else d2
                                            u2 = str(in2.get("video_url") or "") if isinstance(in2, dict) else ""
                                            if u2 and u2 != v_url:
                                                report["video_meta_probe"]["detail_ep_param"] = ep_param
                                                self.profile["detail_ep_param"] = ep_param
                                                break
                                    except SourceApiError:
                                        continue

                            if v_api:
                                for ep_param in ("ep", "ep_num", "episode"):
                                    try:
                                        st_api, d_api, _ = self._get_json(v_api, params={ep_param: 2})
                                        if st_api == 200 and isinstance(d_api, dict):
                                            in_api = d_api.get("data") if isinstance(d_api.get("data"), dict) else d_api
                                            if isinstance(in_api, dict):
                                                report["video_meta_probe"]["video_api_ep_param"] = ep_param
                                                report["video_meta_probe"]["video_api_response_keys"] = sorted(in_api.keys())
                                                break
                                    except SourceApiError:
                                        continue

                        # 若单集未直接返回视频地址，顺带探测播放解析接口
                        sample_ep_item = eps[0] if eps else (
                            (inner.get("episodes") or inner.get("chapters") or [None])[0]
                            if isinstance(inner, dict)
                            else None
                        )
                        if isinstance(sample_ep_item, dict):
                            ep_obj = self._normalize_episode(sample_ep_item, 1)
                            if ep_obj and not ep_obj.video_url:
                                dummy_drama = SourceDrama(
                                    drama_id=sample_drama_id,
                                    raw_title="sample",
                                    canonical_title="sample",
                                    raw=inner if isinstance(inner, dict) else {},
                                )
                                resolved_play = self.resolve_episode_url(dummy_drama, ep_obj)
                                if resolved_play:
                                    report["play_path"] = self.profile.get("play_path")
                        break
                if report["detail_path"]:
                    break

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
        cover_url = self.resolve_url(cover) if cover else ""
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
            description=desc,
            rating=rating,
            tags=tags,
            updated_at=updated_at,
            episodes=episodes,
            raw=item,
        )

    def fetch_catalog(self, max_pages: int = 20, page_size: int = 50) -> List[SourceDrama]:
        """获取源站短剧目录（带自动路由回退与按标准化比对键去重）。"""
        catalog_path = (
            self.config.source_catalog_paths[0]
            if self.config.source_catalog_paths
            else self.profile.get("catalog_path")
        )
        if not catalog_path:
            probe = self.probe_endpoints()
            catalog_path = probe.get("catalog_path")
        if not catalog_path:
            raise SourceApiError(
                "未能在 SOURCE_API_BASE 探测到可用的目录接口 (/api/*)，请在 .env 中配置 SOURCE_API_CATALOG_PATHS。"
            )

        dramas_by_key: Dict[str, SourceDrama] = {}
        for page in range(1, max_pages + 1):
            status, data, _ = self._get_json(catalog_path, params={"page": page, "limit": page_size, "page_size": page_size})
            if status != 200 or data is None:
                break
            items, total, has_more = _extract_list_and_total(data)
            if not items:
                break
            for item in items:
                drama = self._normalize_drama(item)
                if drama and drama.match_key not in dramas_by_key:
                    dramas_by_key[drama.match_key] = drama
            if not has_more and (len(items) < page_size or (total > 0 and page * page_size >= total)):
                break
        return list(dramas_by_key.values())

    def search_drama(self, title: str) -> Optional[SourceDrama]:
        """按标准剧名反查源站接口（用于补全老存货正式剧名、状态、封面与简介）。"""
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
            for param_key in ("keyword", "q", "search", "title", "name"):
                try:
                    status, data, _ = self._get_json(path, params={param_key: cleaned_title})
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status != 200 or data is None:
                    continue
                items, _, _ = _extract_list_and_total(data)
                if not items:
                    continue
                for item in items:
                    parsed = self._normalize_drama(item)
                    if parsed and parsed.match_key == target_key:
                        self.profile["search_path"] = path
                        self._save_profile()
                        return self.fetch_drama_detail(parsed)
        return None

    def lookup_drama(
        self,
        title: str,
        catalog_by_key: Optional[Dict[str, SourceDrama]] = None,
    ) -> Optional[SourceDrama]:
        """优先从已拉取目录匹配，未命中则主动反查源站搜索接口。"""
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
            else ["id", "video_id", "drama_id", "book_id", "series_id", "vid"]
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
                attempts.append((path, {"title": drama.canonical_title, "keyword": drama.canonical_title}))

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
        """若分集暂未直接包含视频地址，则尝试通过详情切集参数、video_api 或播放解析接口获取。"""
        if ep.video_url:
            return ep.video_url

        default_drama_url = self.resolve_url(_first_str(drama.raw, ("video_url",)))

        # 1. 若详情接口支持按 ?ep= / ?ep_num= / ?episode= 切集返回不同 video_url
        detail_path = self.profile.get("detail_path")
        if drama.drama_id and detail_path and "{id}" in str(detail_path):
            base_detail = str(detail_path).replace("{id}", drama.drama_id)
            ep_params = (
                [self.profile["detail_ep_param"]]
                if self.profile.get("detail_ep_param")
                else ["ep", "ep_num", "episode"]
            )
            for ep_param in ep_params:
                try:
                    status, data, _ = self._get_json(base_detail, params={ep_param: ep.episode_num})
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status == 200 and isinstance(data, dict):
                    inner = data.get("data") if isinstance(data.get("data"), dict) else data
                    if isinstance(inner, dict):
                        raw_url = _first_str(inner, ("video_url", "play_url", "proxy_url", "url", "mp4_url"))
                        if raw_url:
                            candidate = self.resolve_url(raw_url)
                            # 防止详情接口忽略 ?ep= 参数而对第 2+ 集重复返回第 1 集默认地址
                            if ep.episode_num == 1 or not default_drama_url or candidate != default_drama_url:
                                self.profile["detail_ep_param"] = ep_param
                                self._save_profile()
                                return candidate

        # 2. 若剧集元数据自带 video_api，尝试拼接集数调用
        v_api = _first_str(drama.raw, ("video_api",))
        if v_api:
            for params in (
                {"ep": ep.episode_num},
                {"ep_num": ep.episode_num},
                {"episode": ep.episode_num},
                {"id": drama.drama_id, "ep": ep.episode_num},
            ):
                try:
                    status, data, _ = self._get_json(v_api, params=params)
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status == 200 and isinstance(data, dict):
                    inner = data.get("data") if isinstance(data.get("data"), dict) else data
                    if isinstance(inner, dict):
                        raw_url = _first_str(inner, ("video_url", "play_url", "proxy_url", "url", "mp4_url"))
                        if raw_url:
                            return self.resolve_url(raw_url)

        play_candidates = (
            self.config.source_play_paths
            or ([self.profile["play_path"]] if self.profile.get("play_path") else [])
            + [p for p in DEFAULT_PLAY_PATHS if p != self.profile.get("play_path")]
        )
        for path in play_candidates:
            attempts: List[Tuple[str, Optional[Dict[str, Any]]]] = []
            if "{id}" in path or "{ep}" in path or "{ep_id}" in path:
                if "{id}" in path and not drama.drama_id:
                    continue
                if "{ep_id}" in path and not ep.episode_id:
                    continue
                filled = (
                    path.replace("{id}", drama.drama_id)
                    .replace("{ep}", str(ep.episode_num))
                    .replace("{ep_id}", ep.episode_id)
                )
                attempts.append((filled, None))
                if drama.drama_id:
                    attempts.append((filled, {"episode": ep.episode_num, "ep": ep.episode_num}))
            else:
                params: Dict[str, Any] = {"episode": ep.episode_num, "ep": ep.episode_num}
                if drama.drama_id:
                    params["video_id"] = drama.drama_id
                    params["drama_id"] = drama.drama_id
                    params["id"] = drama.drama_id
                if ep.episode_id:
                    params["episode_id"] = ep.episode_id
                    params["vid"] = ep.episode_id
                attempts.append((path, params))

            for req_path, params in attempts:
                try:
                    status, data, _ = self._get_json(req_path, params=params)
                except SourceRateLimitError:
                    raise
                except SourceApiError:
                    continue
                if status != 200 or not isinstance(data, dict):
                    continue
                inner = data.get("data") if isinstance(data.get("data"), dict) else data
                if isinstance(inner, dict):
                    raw_url = _first_str(inner, ("video_url", "play_url", "proxy_url", "url", "mp4_url", "src", "stream_url"))
                    if raw_url:
                        self.profile["play_path"] = path
                        self._save_profile()
                        return self.resolve_url(raw_url)
        return ""

    def head_content_length(self, url: str) -> int:
        """尝试通过 HEAD 获取待下载文件大小，未知时返回 0。"""
        resolved = self.resolve_url(url)
        if not resolved:
            return 0
        try:
            resp = self.session.head(
                resolved,
                headers={"User-Agent": self.user_agent},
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

    def download_to_file(
        self,
        url: str,
        dest_path: Path,
        max_allowed_bytes: Optional[int] = None,
        expect_video: bool = True,
    ) -> int:
        """流式下载视频或封面到本地，严格携带 HGClient User-Agent 并校验响应类型与大小限制。"""
        resolved = self.resolve_url(url)
        if not resolved:
            raise SourceApiError("下载地址为空。")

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
                if expect_video and ("text/html" in content_type or "application/json" in content_type):
                    snippet = resp.text[:200] if hasattr(resp, "text") else ""
                    raise SourceApiError(f"视频地址返回非视频内容 ({content_type}): {snippet}")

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


class QuotaPrecheckExceededError(SourceApiError):
    """预判文件体积超出今日剩余配额。"""
