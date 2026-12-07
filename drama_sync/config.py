"""配置加载与校验模块：严格从环境变量与 .env 读取所有配置。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


def load_dotenv_file(env_path: Path) -> None:
    """解析 .env 文件并注入到当前进程环境变量（不覆盖已存在的环境变量）。"""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            try:
                parsed = json.loads(value)
                value = parsed if isinstance(parsed, str) else value[1:-1]
            except ValueError:
                value = value[1:-1]
        elif len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    try:
        return int(val.strip())
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须为整数，当前值无效。") from exc


def _env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    try:
        return float(val.strip())
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须为数字，当前值无效。") from exc


def _env_csv(name: str) -> List[str]:
    val = _env_str(name, "")
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


def _normalize_remote_dir(path: str) -> str:
    if not path:
        return ""
    cleaned = "/" + path.strip().strip("/")
    return cleaned if cleaned != "/" else "/"


@dataclass
class AppConfig:
    """全局运行配置（所有敏感参数与路径均来自环境变量）。"""

    project_root: Path

    # OpenList
    openlist_base_url: str
    openlist_token: str
    openlist_username: str
    openlist_password: str
    openlist_target_dir: str
    openlist_legacy_dir: str
    openlist_list_refresh: bool
    openlist_request_timeout: int
    openlist_upload_timeout: int

    # Source API
    source_api_base: str
    source_app_secret: str
    source_api_timeout: int
    source_download_timeout: int
    source_catalog_paths: List[str] = field(default_factory=list)
    source_detail_paths: List[str] = field(default_factory=list)
    source_play_paths: List[str] = field(default_factory=list)
    source_search_paths: List[str] = field(default_factory=list)
    source_use_proxy_m3u8: bool = False
    source_stream_quality: str = "main"
    source_catalog_max_pages: int = 20

    # Quotas & Rate Limits
    daily_max_gb: float = 15.0
    daily_max_files: int = 80
    daily_new_dramas_max: int = 10
    upload_workers: int = 1
    upload_delay_min: float = 2.0
    upload_delay_max: float = 4.0
    download_delay_min: float = 2.0
    download_delay_max: float = 5.0
    local_cache_max_gb: float = 30.0
    circuit_breaker_max_failures: int = 3
    migrate_aux_files: bool = True

    # Mail
    mail_enabled: bool = True
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_use_ssl: bool = True
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""
    smtp_to: List[str] = field(default_factory=list)

    # Directories & Git
    state_dir: Path = field(default_factory=lambda: Path("state"))
    cache_dir: Path = field(default_factory=lambda: Path("tmp_downloads"))
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    run_dir: Path = field(default_factory=lambda: Path("run"))
    history_dir: Path = field(default_factory=lambda: Path("history"))
    git_auto_push: bool = True
    git_remote: str = "origin"
    git_branch: str = "main"
    git_push_token: str = ""
    tz_name: str = "Asia/Shanghai"

    @property
    def daily_max_bytes(self) -> int:
        return int(self.daily_max_gb * (1024 ** 3))

    @property
    def local_cache_max_bytes(self) -> int:
        return int(self.local_cache_max_gb * (1024 ** 3))

    @property
    def manifest_path(self) -> Path:
        return self.state_dir / "manifest.json"

    @property
    def quota_ledger_path(self) -> Path:
        return self.state_dir / "daily_quota.json"

    @property
    def api_profile_path(self) -> Path:
        return self.state_dir / "api_profile.json"

    @property
    def sync_state_path(self) -> Path:
        return self.state_dir / "sync_state.json"

    @property
    def lock_file_path(self) -> Path:
        return self.run_dir / "sync.lock"

    @property
    def status_file_path(self) -> Path:
        return self.run_dir / "status.json"

    def secret_values(self) -> List[str]:
        """返回需在日志与外发文本中自动脱敏的敏感字符串。"""
        candidates = [
            self.source_app_secret,
            self.openlist_token,
            self.openlist_password,
            self.smtp_pass,
            self.git_push_token,
        ]
        return [item for item in candidates if item and len(item) >= 4]

    def validate(self, require_source: bool = True, require_mail: bool = False) -> List[str]:
        """校验必需环境变量是否完备，返回缺失或非法项列表。"""
        errors: List[str] = []
        if not self.openlist_base_url:
            errors.append("缺少 OPENLIST_BASE_URL（OpenList 服务地址）")
        if not self.openlist_token and (not self.openlist_username or not self.openlist_password):
            errors.append("缺少 OpenList 鉴权配置：请提供 OPENLIST_TOKEN，或同时提供 OPENLIST_USERNAME 与 OPENLIST_PASSWORD")
        if not self.openlist_target_dir:
            errors.append("缺少 OPENLIST_TARGET_DIR（目标归档目录）")
        if not self.openlist_legacy_dir:
            errors.append("缺少 OPENLIST_LEGACY_DIR（存量待迁移目录）")
        if require_source:
            if not self.source_api_base:
                errors.append("缺少 SOURCE_API_BASE（短剧视频源接口地址）")
            if not self.source_app_secret or self.source_app_secret.startswith("replace_with_"):
                errors.append("缺少 SOURCE_APP_SECRET（源站 User-Agent 暗号）")
        if require_mail and self.mail_enabled:
            if not self.smtp_host:
                errors.append("缺少 SMTP_HOST")
            if not self.smtp_user or not self.smtp_pass or self.smtp_pass.startswith("your_"):
                errors.append("缺少 SMTP_USER 或 SMTP_PASS（邮箱授权码）")
            if not self.smtp_to:
                errors.append("缺少 SMTP_TO（收件人邮箱）")
        if self.upload_workers < 1 or self.upload_workers > 2:
            errors.append("UPLOAD_WORKERS 必须控制在 1~2 之间以遵守 TG 防封号红线")
        if self.daily_max_gb <= 0 or self.daily_max_files <= 0:
            errors.append("DAILY_MAX_GB 与 DAILY_MAX_FILES 必须大于 0")
        return errors

    def ensure_local_dirs(self) -> None:
        for directory in (self.state_dir, self.cache_dir, self.log_dir, self.run_dir, self.history_dir):
            directory.mkdir(parents=True, exist_ok=True)


def _resolve_dir(project_root: Path, env_name: str, default_rel: str) -> Path:
    raw = _env_str(env_name, default_rel)
    path = Path(raw)
    return path if path.is_absolute() else (project_root / path).resolve()


def load_config(project_root: Optional[Path] = None, env_file: Optional[Path] = None) -> AppConfig:
    """加载 .env 与环境变量并构建 AppConfig。"""
    root = (project_root or Path.cwd()).resolve()
    target_env = env_file or (root / ".env")
    load_dotenv_file(target_env)

    workers = max(1, min(2, _env_int("UPLOAD_WORKERS", 1)))
    upload_delay_min = max(0.0, _env_float("UPLOAD_DELAY_MIN", 2.0))
    upload_delay_max = max(upload_delay_min, _env_float("UPLOAD_DELAY_MAX", 4.0))
    download_delay_min = max(0.0, _env_float("DOWNLOAD_DELAY_MIN", 2.0))
    download_delay_max = max(download_delay_min, _env_float("DOWNLOAD_DELAY_MAX", 5.0))

    smtp_user = _env_str("SMTP_USER", "")
    smtp_from = _env_str("SMTP_FROM", "") or smtp_user

    return AppConfig(
        project_root=root,
        openlist_base_url=_env_str("OPENLIST_BASE_URL", "").rstrip("/"),
        openlist_token=_env_str("OPENLIST_TOKEN", ""),
        openlist_username=_env_str("OPENLIST_USERNAME", ""),
        openlist_password=_env_str("OPENLIST_PASSWORD", ""),
        openlist_target_dir=_normalize_remote_dir(_env_str("OPENLIST_TARGET_DIR", "")),
        openlist_legacy_dir=_normalize_remote_dir(_env_str("OPENLIST_LEGACY_DIR", "")),
        openlist_list_refresh=_env_bool("OPENLIST_LIST_REFRESH", True),
        openlist_request_timeout=_env_int("OPENLIST_REQUEST_TIMEOUT", 60),
        openlist_upload_timeout=_env_int("OPENLIST_UPLOAD_TIMEOUT", 600),
        source_api_base=_env_str("SOURCE_API_BASE", "").rstrip("/"),
        source_app_secret=_env_str("SOURCE_APP_SECRET", ""),
        source_api_timeout=_env_int("SOURCE_API_TIMEOUT", 25),
        source_download_timeout=_env_int("SOURCE_DOWNLOAD_TIMEOUT", 300),
        source_catalog_paths=_env_csv("SOURCE_API_CATALOG_PATHS"),
        source_detail_paths=_env_csv("SOURCE_API_DETAIL_PATHS"),
        source_play_paths=_env_csv("SOURCE_API_PLAY_PATHS"),
        source_search_paths=_env_csv("SOURCE_API_SEARCH_PATHS"),
        source_use_proxy_m3u8=_env_bool("SOURCE_USE_PROXY_M3U8", False),
        source_stream_quality=_env_str("SOURCE_STREAM_QUALITY", "main") or "main",
        source_catalog_max_pages=max(1, _env_int("SOURCE_CATALOG_MAX_PAGES", 20)),
        daily_max_gb=_env_float("DAILY_MAX_GB", 15.0),
        daily_max_files=_env_int("DAILY_MAX_FILES", 80),
        daily_new_dramas_max=_env_int("DAILY_NEW_DRAMAS_MAX", 10),
        upload_workers=workers,
        upload_delay_min=upload_delay_min,
        upload_delay_max=upload_delay_max,
        download_delay_min=download_delay_min,
        download_delay_max=download_delay_max,
        local_cache_max_gb=_env_float("LOCAL_CACHE_MAX_GB", 30.0),
        circuit_breaker_max_failures=max(1, _env_int("CIRCUIT_BREAKER_MAX_FAILURES", 3)),
        migrate_aux_files=_env_bool("MIGRATE_AUX_FILES", True),
        mail_enabled=_env_bool("MAIL_ENABLED", True),
        smtp_host=_env_str("SMTP_HOST", ""),
        smtp_port=_env_int("SMTP_PORT", 465),
        smtp_use_ssl=_env_bool("SMTP_USE_SSL", True),
        smtp_user=smtp_user,
        smtp_pass=_env_str("SMTP_PASS", ""),
        smtp_from=smtp_from,
        smtp_to=_env_csv("SMTP_TO"),
        state_dir=_resolve_dir(root, "STATE_DIR", "state"),
        cache_dir=_resolve_dir(root, "CACHE_DIR", "tmp_downloads"),
        log_dir=_resolve_dir(root, "LOG_DIR", "logs"),
        run_dir=_resolve_dir(root, "RUN_DIR", "run"),
        history_dir=_resolve_dir(root, "HISTORY_DIR", "history"),
        git_auto_push=_env_bool("GIT_AUTO_PUSH", True),
        git_remote=_env_str("GIT_REMOTE", "origin"),
        git_branch=_env_str("GIT_BRANCH", "main"),
        git_push_token=_env_str("GIT_PUSH_TOKEN", "") or _env_str("GH_PUSH_TOKEN", ""),
        tz_name=_env_str("TZ_NAME", "Asia/Shanghai"),
    )
