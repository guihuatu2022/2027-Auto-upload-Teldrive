"""OpenList HTTP API 客户端（支持鉴权、分页列举、上传、下载、校验与熔断检测）。"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urljoin

import requests

from .config import AppConfig

_RATE_LIMIT_RE = re.compile(r"(\b420\b|\b429\b|FLOOD_WAIT|TOO MANY REQUESTS)", re.IGNORECASE)


class OpenListError(RuntimeError):
    """OpenList 接口调用异常。"""


class RateLimitCircuitBreakerError(OpenListError):
    """触发限流红线（420 / 429 / FLOOD_WAIT）需立即熔断。"""


@dataclass
class OpenListEntry:
    """OpenList 目录或文件条目。"""

    name: str
    is_dir: bool
    size: int = 0
    modified: str = ""
    raw_url: str = ""
    sign: str = ""

    @classmethod
    def from_api(cls, item: Dict[str, Any]) -> "OpenListEntry":
        return cls(
            name=str(item.get("name", "")),
            is_dir=bool(item.get("is_dir", False)),
            size=int(item.get("size") or 0),
            modified=str(item.get("modified") or ""),
            raw_url=str(item.get("raw_url") or ""),
            sign=str(item.get("sign") or ""),
        )


def _contains_rate_limit_signal(status_code: int, code: Optional[int], message: str, body: str = "") -> bool:
    if status_code in (420, 429):
        return True
    if code in (420, 429):
        return True
    if status_code < 400 and code == 200:
        return False
    combined = f"{message} {body}"
    return bool(_RATE_LIMIT_RE.search(combined))


class OpenListClient:
    """直接操作 OpenList HTTP API 的客户端。"""

    def __init__(self, config: AppConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger
        self.base_url = config.openlist_base_url.rstrip("/")
        self.token = config.openlist_token
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _auth_headers(self) -> Dict[str, str]:
        if not self.token:
            self.login()
        return {"Authorization": self.token}

    def login(self) -> str:
        """使用用户名密码登录 OpenList 获取 Token。"""
        if self.config.openlist_token and not (self.config.openlist_username and self.config.openlist_password):
            self.token = self.config.openlist_token
            return self.token

        if not self.config.openlist_username or not self.config.openlist_password:
            if self.token:
                return self.token
            raise OpenListError("无法登录 OpenList：未配置 OPENLIST_TOKEN，也未提供用户名密码。")

        url = f"{self.base_url}/api/auth/login"
        try:
            resp = self.session.post(
                url,
                json={
                    "username": self.config.openlist_username,
                    "password": self.config.openlist_password,
                },
                timeout=self.config.openlist_request_timeout,
            )
        except requests.RequestException as exc:
            raise OpenListError(f"连接 OpenList 登录接口失败: {exc}") from exc

        if resp.status_code in (420, 429):
            raise RateLimitCircuitBreakerError(f"OpenList 登录触发限流信号: HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            if _contains_rate_limit_signal(resp.status_code, None, "", resp.text[:300]):
                raise RateLimitCircuitBreakerError(f"OpenList 登录触发限流信号: HTTP {resp.status_code}") from exc
            raise OpenListError(f"OpenList 登录返回非 JSON 响应 (HTTP {resp.status_code})") from exc

        code = payload.get("code")
        msg = str(payload.get("message") or "")
        if _contains_rate_limit_signal(resp.status_code, code if isinstance(code, int) else None, msg):
            raise RateLimitCircuitBreakerError(f"OpenList 登录返回限流状态: code={code}, message={msg}")
        if resp.status_code != 200 or code != 200:
            raise OpenListError(f"OpenList 登录失败: code={code}, message={msg}")

        token = str((payload.get("data") or {}).get("token") or "")
        if not token:
            raise OpenListError("OpenList 登录成功但响应中未返回 token。")
        self.token = token
        return token

    def _request_json(
        self,
        method: str,
        endpoint: str,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
        retry_auth: bool = True,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        headers = self._auth_headers()
        req_timeout = timeout or self.config.openlist_request_timeout
        try:
            resp = self.session.request(
                method=method,
                url=url,
                headers=headers,
                json=json_body,
                timeout=req_timeout,
            )
        except requests.RequestException as exc:
            raise OpenListError(f"请求 OpenList {endpoint} 网络异常: {exc}") from exc

        if resp.status_code in (420, 429):
            raise RateLimitCircuitBreakerError(f"OpenList {endpoint} 触发限流/风控: HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            if _contains_rate_limit_signal(resp.status_code, None, "", resp.text[:400]):
                raise RateLimitCircuitBreakerError(f"OpenList {endpoint} 触发限流/风控: HTTP {resp.status_code}") from exc
            raise OpenListError(f"OpenList {endpoint} 返回非 JSON (HTTP {resp.status_code}): {resp.text[:200]}") from exc

        code = payload.get("code")
        msg = str(payload.get("message") or "")
        if _contains_rate_limit_signal(resp.status_code, code if isinstance(code, int) else None, msg):
            raise RateLimitCircuitBreakerError(f"OpenList {endpoint} 返回限流状态: code={code}, message={msg}")

        if (resp.status_code == 401 or code == 401) and retry_auth and self.config.openlist_username:
            self.logger.info("OpenList Token 已失效，正在自动重新登录...")
            self.token = ""
            self.login()
            return self._request_json(method, endpoint, json_body=json_body, timeout=timeout, retry_auth=False)

        if resp.status_code >= 400 or (isinstance(code, int) and code != 200):
            raise OpenListError(f"OpenList {endpoint} 调用失败: HTTP={resp.status_code}, code={code}, message={msg}")

        return payload

    def list_dir(self, remote_path: str, refresh: Optional[bool] = None) -> List[OpenListEntry]:
        """分页列出指定目录下的全部条目。"""
        entries: List[OpenListEntry] = []
        page = 1
        per_page = 200
        do_refresh = self.config.openlist_list_refresh if refresh is None else refresh

        while True:
            payload = self._request_json(
                "POST",
                "/api/fs/list",
                json_body={
                    "path": remote_path,
                    "password": "",
                    "page": page,
                    "per_page": per_page,
                    "refresh": do_refresh if page == 1 else False,
                },
            )
            data = payload.get("data") or {}
            content = data.get("content") or []
            for item in content:
                entries.append(OpenListEntry.from_api(item))

            total = int(data.get("total") or len(entries))
            if not content or len(entries) >= total or len(content) < per_page:
                break
            page += 1
        return entries

    def get_info(self, remote_path: str) -> Optional[OpenListEntry]:
        """获取单个文件或目录详情，不存在时返回 None。"""
        try:
            payload = self._request_json(
                "POST",
                "/api/fs/get",
                json_body={"path": remote_path, "password": ""},
            )
        except OpenListError as exc:
            msg = str(exc).lower()
            if "not found" in msg or "object not found" in msg or "404" in msg or "不存在" in msg:
                return None
            raise
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        return OpenListEntry.from_api(data)

    def mkdir(self, remote_path: str) -> None:
        """创建远程目录（已存在时忽略）。"""
        try:
            self._request_json("POST", "/api/fs/mkdir", json_body={"path": remote_path})
        except OpenListError as exc:
            msg = str(exc).lower()
            if "exist" in msg or "已存在" in msg:
                return
            raise

    def rename(self, remote_path: str, new_name: str) -> None:
        """重命名远程文件或目录。"""
        self._request_json(
            "POST",
            "/api/fs/rename",
            json_body={"path": remote_path, "name": new_name},
        )

    def remove(self, parent_dir: str, names: List[str]) -> None:
        """删除指定目录下的文件或空子目录。"""
        if not names:
            return
        self._request_json(
            "POST",
            "/api/fs/remove",
            json_body={"dir": parent_dir, "names": names},
        )

    def put_file(self, remote_path: str, local_path: Path) -> None:
        """通过 PUT /api/fs/put 流式上传本地文件到 OpenList。"""
        if not local_path.is_file():
            raise OpenListError(f"待上传的本地文件不存在: {local_path}")

        file_size = local_path.stat().st_size
        encoded_path = quote(remote_path, safe="/")
        url = f"{self.base_url}/api/fs/put"

        def _do_put(retry_auth: bool = True) -> None:
            headers = {
                **self._auth_headers(),
                "File-Path": encoded_path,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(file_size),
                "As-Task": "false",
            }
            try:
                with open(local_path, "rb") as stream:
                    resp = self.session.put(
                        url,
                        headers=headers,
                        data=stream,
                        timeout=self.config.openlist_upload_timeout,
                    )
            except requests.RequestException as exc:
                raise OpenListError(f"上传至 OpenList 失败 ({remote_path}): {exc}") from exc

            if resp.status_code in (420, 429):
                raise RateLimitCircuitBreakerError(
                    f"上传 {remote_path} 触发限流红线: HTTP {resp.status_code} {resp.text[:200]}"
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                if _contains_rate_limit_signal(resp.status_code, None, "", resp.text[:400]):
                    raise RateLimitCircuitBreakerError(
                        f"上传 {remote_path} 触发限流红线: HTTP {resp.status_code} {resp.text[:200]}"
                    ) from exc
                raise OpenListError(
                    f"上传 {remote_path} 返回非 JSON (HTTP {resp.status_code}): {resp.text[:200]}"
                ) from exc

            code = payload.get("code")
            msg = str(payload.get("message") or "")
            if _contains_rate_limit_signal(resp.status_code, code if isinstance(code, int) else None, msg):
                raise RateLimitCircuitBreakerError(
                    f"上传 {remote_path} 触发 TG/OpenList 限流熔断: code={code}, message={msg}"
                )

            if (resp.status_code == 401 or code == 401) and retry_auth and self.config.openlist_username:
                self.logger.info("上传时 OpenList Token 失效，自动重新登录并重试当前文件...")
                self.token = ""
                self.login()
                _do_put(retry_auth=False)
                return

            if resp.status_code >= 400 or (isinstance(code, int) and code != 200):
                raise OpenListError(
                    f"上传 {remote_path} 失败: HTTP={resp.status_code}, code={code}, message={msg}"
                )

        _do_put()

    def download_file(self, remote_path: str, local_dest: Path, expected_size: Optional[int] = None) -> int:
        """从 OpenList 下载文件到本地缓存路径，返回写入字节数。"""
        info = self.get_info(remote_path)
        download_url = ""
        headers: Dict[str, str] = {}
        if info and info.raw_url:
            download_url = info.raw_url
            if download_url.startswith("/"):
                download_url = urljoin(f"{self.base_url}/", download_url.lstrip("/"))
                headers = self._auth_headers()
        else:
            sign_q = f"?sign={quote(info.sign)}" if (info and info.sign) else ""
            download_url = f"{self.base_url}/d{quote(remote_path, safe='/')}{sign_q}"
            headers = self._auth_headers()

        local_dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = local_dest.with_name(local_dest.name + ".part")
        if part_path.exists():
            part_path.unlink()

        written = 0
        try:
            with self.session.get(
                download_url,
                headers=headers,
                stream=True,
                timeout=self.config.openlist_upload_timeout,
            ) as resp:
                if _contains_rate_limit_signal(resp.status_code, None, ""):
                    raise RateLimitCircuitBreakerError(f"下载 OpenList 文件触发限流: HTTP {resp.status_code}")
                resp.raise_for_status()
                with open(part_path, "wb") as fp:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            fp.write(chunk)
                            written += len(chunk)
        except Exception as exc:
            if part_path.exists():
                part_path.unlink()
            if isinstance(exc, RateLimitCircuitBreakerError):
                raise
            raise OpenListError(f"从 OpenList 下载 {remote_path} 失败: {exc}") from exc

        if written <= 0:
            if part_path.exists():
                part_path.unlink()
            raise OpenListError(f"从 OpenList 下载 {remote_path} 得到空文件。")

        if expected_size and expected_size > 0 and written != expected_size:
            if part_path.exists():
                part_path.unlink()
            raise OpenListError(
                f"从 OpenList 下载 {remote_path} 大小不匹配: 期望 {expected_size} 字节，实际 {written} 字节。"
            )

        part_path.replace(local_dest)
        return written

    def verify_remote_file(self, remote_path: str, expected_size: Optional[int] = None) -> bool:
        """校验目标网盘文件已存在且字节大小符合预期。"""
        info = self.get_info(remote_path)
        if not info or info.is_dir:
            return False
        if info.size <= 0:
            return False
        if expected_size and expected_size > 0 and info.size != expected_size:
            return False
        return True
