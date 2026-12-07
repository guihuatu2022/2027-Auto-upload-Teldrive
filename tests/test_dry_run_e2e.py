"""端到端与核心规则测试（使用本地模拟 OpenList 与源站 HTTP 服务，不改动真实网盘）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

import main as cli_main
from drama_sync.config import load_config
from drama_sync.history_logger import render_daily_history_markdown, write_and_push_history
from drama_sync.lock import AlreadyRunningError, acquire_run_lock
from drama_sync.logger import setup_logger
from drama_sync.mailer import build_mail_subject, render_html_report
from drama_sync.openlist_client import OpenListClient, OpenListEntry, RateLimitCircuitBreakerError
from drama_sync.quota import QuotaLedger
from drama_sync.source_api import SourceApiClient
from drama_sync.sync_engine import RunExecutionResult, SyncEngine
from drama_sync.utils import (
    drama_match_key,
    format_episode_filename,
    format_target_folder_name,
    normalize_drama_title,
    now_cst,
    parse_episode_number,
    today_str,
)


class MockBackendState:
    """模拟 OpenList 虚拟文件系统与短剧源站数据。"""

    def __init__(self, expected_secret: str) -> None:
        self.expected_secret = expected_secret
        self.files: Dict[str, Dict[str, bytes]] = {
            "/Teldrive[短剧]/霸总归来 [连载中]": {
                "第001集.mp4": b"A" * 1024,
                "第002集.mp4": b"B" * 1024,
                "poster.jpg": b"EXISTJPG",
            },
            "/Teldrive[短剧]/重生之（都市）神医 [已完结]": {
                "第001集.mp4": b"R" * 1024,
            },
            "/Person/duanju/霸总归来": {
                "第003集.mp4": b"C" * 1024,
            },
            "/Person/duanju/老剧存货A": {
                "第001集.mp4": b"D" * 2048,
                "第002集.mp4": b"E" * 2048,
                "poster.jpg": b"JPGDATA",
            },
            "/Person/duanju/仅老家有的剧": {
                "第001集.mp4": b"F" * 1024,
                # 含 420/429 数字大小，回归测试不得误触发 HTTP 200 限流熔断
                "第002集.mp4": b"G" * 420,
            },
        }
        self.put_calls: List[str] = []
        self.remove_calls: List[str] = []
        self.rename_calls: List[str] = []
        self.cover_downloads: List[str] = []
        self.d1_ended: bool = False
        self.trigger_flood_on_put: bool = False
        self.reject_put_if_exists: bool = False
        self.observed_user_agents: List[str] = []


def start_mock_server(state: MockBackendState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code_http: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code_http)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_HEAD(self) -> None:
            ua = self.headers.get("User-Agent", "")
            state.observed_user_agents.append(ua)
            if ua != f"HGClient/{state.expected_secret}":
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "1024")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/") or parsed.path.startswith("/proxy/"):
                ua = self.headers.get("User-Agent", "")
                state.observed_user_agents.append(ua)
                if ua != f"HGClient/{state.expected_secret}":
                    self._send_json(403, {"code": 403, "message": "forbidden"})
                    return

            if parsed.path == "/api/health":
                self._send_json(200, {"code": 0, "ok": True})
                return

            if parsed.path == "/api/videos":
                qs = parse_qs(parsed.query)
                page = int((qs.get("page") or ["1"])[0])
                if page > 1:
                    self._send_json(
                        200,
                        {"code": 0, "data": {"items": [], "pagination": {"page": page, "pages": 1, "size": 20, "total": 3}}},
                    )
                    return
                dramas = [
                    {
                        "id": 101,
                        "title": "霸总归来 [已完结]" if state.d1_ended else "霸总归来 [连载中]",
                        "is_finished": state.d1_ended,
                        "total_episodes": 4,
                        "cover": "https://cdn.example.invalid/cover/101.enc",
                        "score": "9.1",
                        "tags": ["都市", "逆袭"],
                        "last_ep_at": "2026-12-05 22:00:00",
                        "description": "霸总回归都市逆袭。",
                    },
                    {
                        "id": 105,
                        "title": "重生之(都市)神医",
                        "is_finished": True,
                        "total_episodes": 1,
                    },
                    {
                        "id": 104,
                        "title": "全新短剧B",
                        "is_finished": False,
                        "total_episodes": 2,
                        "cover": "https://cdn.example.invalid/cover/104.enc",
                        "score": "8.6",
                        "tags": "甜宠,都市",
                        "last_ep_at": "2026-12-05 21:00:00",
                        "description": "全新短剧简介",
                    },
                ]
                self._send_json(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": dramas,
                            "pagination": {"page": 1, "pages": 1, "size": 20, "total": len(dramas)},
                        },
                    },
                )
                return

            if parsed.path == "/api/search":
                qs = parse_qs(parsed.query)
                kw = (qs.get("q") or [""])[0]
                if "老剧存货A" in kw:
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "items": [
                                    {
                                        "id": 102,
                                        "title": "老剧存货A",
                                        "is_finished": True,
                                        "total_episodes": 2,
                                        "cover": "https://cdn.example.invalid/cover/102.enc",
                                        "score": "8.8",
                                        "tags": ["古装", "悬疑"],
                                        "last_ep_at": "2026-11-01 10:00:00",
                                        "description": "通过反查接口补全的老剧简介。",
                                    }
                                ],
                                "pagination": {"page": 1, "pages": 1, "size": 20, "total": 1},
                            },
                        },
                    )
                    return
                self._send_json(200, {"code": 0, "data": {"items": [], "pagination": {"page": 1, "pages": 1, "size": 20, "total": 0}}})
                return

            if parsed.path.startswith("/api/videos/"):
                did = parsed.path.rsplit("/", 1)[-1]
                if did == "101":
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "id": 101,
                                "title": "霸总归来 [已完结]" if state.d1_ended else "霸总归来 [连载中]",
                                "is_finished": state.d1_ended,
                                "cover": "https://cdn.example.invalid/cover/101.enc",
                                "score": "9.1",
                                "tags": ["都市", "逆袭"],
                                "last_ep_at": "2026-12-05 22:00:00",
                                "description": "霸总回归都市逆袭。",
                                "episodes": [
                                    {"ep_num": 1, "title": "第1集", "status": 1, "duration": 60},
                                    {"ep_num": 2, "title": "第2集", "status": 1, "duration": 60},
                                    {"ep_num": 3, "title": "第3集", "status": 1, "duration": 60},
                                    {"ep_num": 4, "title": "第4集", "status": 1, "duration": 60},
                                ],
                            },
                        },
                    )
                    return
                if did == "102":
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "id": 102,
                                "title": "老剧存货A",
                                "is_finished": True,
                                "total_episodes": 2,
                                "cover": "https://cdn.example.invalid/cover/102.enc",
                                "score": "8.8",
                                "tags": ["古装", "悬疑"],
                                "last_ep_at": "2026-11-01 10:00:00",
                                "description": "通过反查接口补全的老剧简介。",
                                "episodes": [
                                    {"ep_num": 1, "title": "第1集", "status": 1, "duration": 60},
                                    {"ep_num": 2, "title": "第2集", "status": 1, "duration": 60},
                                ],
                            },
                        },
                    )
                    return
                if did == "104":
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "id": 104,
                                "title": "全新短剧B",
                                "is_finished": False,
                                "cover": "https://cdn.example.invalid/cover/104.enc",
                                "score": "8.6",
                                "tags": "甜宠,都市",
                                "last_ep_at": "2026-12-05 21:00:00",
                                "description": "全新短剧简介",
                                "episodes": [
                                    {"ep_num": 1, "title": "第1集", "status": 1, "duration": 60},
                                    {"ep_num": 2, "title": "第2集", "status": 1, "duration": 60},
                                ],
                            },
                        },
                    )
                    return
                self._send_json(200, {"code": 0, "data": {"id": did, "episodes": []}})
                return

            if parsed.path.startswith("/proxy/video/"):
                payload = b"MP4VIDEO" * 128
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if parsed.path == "/proxy/img":
                qs = parse_qs(parsed.query)
                target_cov = (qs.get("url") or [""])[0]
                state.cover_downloads.append(target_cov)
                payload = b"\xff\xd8\xff\xe0FAKEJPEG"
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if parsed.path.startswith("/d/"):
                remote_path = unquote(parsed.path[2:])
                parent = str(Path(remote_path).parent)
                name = Path(remote_path).name
                blob = state.files.get(parent, {}).get(name)
                if blob is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return

            self._send_json(404, {"code": 404, "message": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(body.decode("utf-8"))

            if self.path == "/api/play":
                ua = self.headers.get("User-Agent", "")
                state.observed_user_agents.append(ua)
                if ua != f"HGClient/{state.expected_secret}":
                    self._send_json(403, {"code": 403, "message": "forbidden"})
                    return
                vid = req.get("id")
                ep = req.get("ep", 1)
                self._send_json(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "streams": {
                                "main": f"/proxy/video/{vid}/{ep}.mp4",
                                "hevc": f"/proxy/video/{vid}/{ep}_hevc.mp4",
                            },
                            "cdn": {"authKey": "X-Auth", "authValue": "ok"},
                        },
                    },
                )
                return

            if self.path == "/api/auth/login":
                self._send_json(200, {"code": 200, "message": "success", "data": {"token": "mock_jwt_token"}})
                return

            if self.headers.get("Authorization") != "mock_jwt_token":
                self._send_json(401, {"code": 401, "message": "unauthorized"})
                return

            if self.path == "/api/fs/list":
                target = req.get("path", "").rstrip("/") or "/"
                if target in ("/Teldrive[短剧]", "/Person/duanju"):
                    prefix = target + "/"
                    children: List[Dict[str, Any]] = []
                    seen = set()
                    for folder_path in state.files:
                        if folder_path.startswith(prefix):
                            sub = folder_path[len(prefix):].split("/", 1)[0]
                            if sub and sub not in seen:
                                seen.add(sub)
                                children.append({"name": sub, "is_dir": True, "size": 0})
                    self._send_json(200, {"code": 200, "message": "success", "data": {"content": children, "total": len(children)}})
                    return

                folder_files = state.files.get(target)
                if folder_files is None:
                    self._send_json(200, {"code": 200, "message": "success", "data": {"content": [], "total": 0}})
                    return
                items = [{"name": n, "is_dir": False, "size": len(b)} for n, b in folder_files.items()]
                self._send_json(200, {"code": 200, "message": "success", "data": {"content": items, "total": len(items)}})
                return

            if self.path == "/api/fs/get":
                p = req.get("path", "")
                if p in state.files:
                    self._send_json(200, {"code": 200, "message": "success", "data": {"name": Path(p).name, "is_dir": True, "size": 0}})
                    return
                parent = str(Path(p).parent)
                name = Path(p).name
                blob = state.files.get(parent, {}).get(name)
                if blob is None:
                    self._send_json(200, {"code": 404, "message": "object not found"})
                    return
                self._send_json(
                    200,
                    {
                        "code": 200,
                        "message": "success",
                        "data": {"name": name, "is_dir": False, "size": len(blob), "raw_url": f"/d{p}"},
                    },
                )
                return

            if self.path == "/api/fs/mkdir":
                p = req.get("path", "").rstrip("/")
                state.files.setdefault(p, {})
                self._send_json(200, {"code": 200, "message": "success"})
                return

            if self.path == "/api/fs/rename":
                old_p = req.get("path", "").rstrip("/")
                new_name = req.get("name", "")
                parent = str(Path(old_p).parent)
                new_p = f"{parent.rstrip('/')}/{new_name}"
                state.rename_calls.append(f"{old_p} -> {new_p}")
                if old_p in state.files:
                    state.files[new_p] = state.files.pop(old_p)
                self._send_json(200, {"code": 200, "message": "success"})
                return

            if self.path == "/api/fs/remove":
                parent = req.get("dir", "").rstrip("/")
                names = req.get("names") or []
                for name in names:
                    state.remove_calls.append(f"{parent}/{name}")
                    if parent in state.files and name in state.files[parent]:
                        state.files[parent].pop(name, None)
                    else:
                        full = f"{parent}/{name}"
                        if full in state.files and not state.files[full]:
                            state.files.pop(full, None)
                self._send_json(200, {"code": 200, "message": "success"})
                return

            self._send_json(404, {"code": 404, "message": "unknown endpoint"})

        def do_PUT(self) -> None:
            if self.path != "/api/fs/put":
                self._send_json(404, {"code": 404, "message": "unknown"})
                return
            if state.trigger_flood_on_put:
                self._send_json(429, {"code": 429, "message": "FLOOD_WAIT_300"})
                return
            file_path = unquote(self.headers.get("File-Path") or "")
            length = int(self.headers.get("Content-Length") or 0)
            payload = self.rfile.read(length)
            parent = str(Path(file_path).parent)
            name = Path(file_path).name
            if state.reject_put_if_exists and name in state.files.get(parent, {}):
                self._send_json(500, {"code": 500, "message": "file already exists"})
                return
            state.files.setdefault(parent, {})[name] = payload
            state.put_calls.append(file_path)
            self._send_json(200, {"code": 200, "message": "success"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class DramaSyncE2ETests(unittest.TestCase):
    def test_title_and_episode_normalization(self) -> None:
        self.assertEqual(normalize_drama_title("霸总归来 [连载中]"), ("霸总归来", False))
        self.assertEqual(normalize_drama_title("老剧存货A 【已完结】 "), ("老剧存货A", True))
        self.assertEqual(
            drama_match_key("重生之（都市）神医 [已完结]"),
            drama_match_key("重生之(都市)神医"),
        )
        self.assertEqual(format_target_folder_name("测试剧", False), "测试剧 [连载中]")
        self.assertEqual(format_target_folder_name("测试剧", True), "测试剧 [已完结]")
        self.assertEqual(format_target_folder_name("测试剧", None, default_ended=True), "测试剧 [已完结]")
        self.assertEqual(format_episode_filename(1), "第001集.mp4")
        self.assertEqual(format_episode_filename(99), "第099集.mp4")
        self.assertEqual(format_episode_filename(100), "第100集.mp4")
        self.assertEqual(parse_episode_number("第003集.mp4"), 3)
        self.assertEqual(parse_episode_number("EP12.mp4"), 12)
        self.assertIsNone(parse_episode_number("花絮_2025.mp4"))
        self.assertIsNone(parse_episode_number("clip_720.mp4"))
        self.assertIsNone(parse_episode_number("video_1080.mp4"))
        self.assertEqual(parse_episode_number("第2025集.mp4"), 2025)
        self.assertEqual(parse_episode_number("003.mp4"), 3)

    def test_json_quoted_dotenv_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env_file = root / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        'OPENLIST_BASE_URL="http://127.0.0.1:5244"',
                        'OPENLIST_TOKEN="tok_#123"',
                        'OPENLIST_TARGET_DIR="/Teldrive[短剧]"',
                        'OPENLIST_LEGACY_DIR="/Person/duanju"',
                        'SOURCE_API_BASE="https://example.invalid"',
                        'SOURCE_APP_SECRET="sec\\"ret #1"',
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(project_root=root, env_file=env_file)
                self.assertEqual(cfg.openlist_target_dir, "/Teldrive[短剧]")
                self.assertEqual(cfg.openlist_token, "tok_#123")
                self.assertEqual(cfg.source_app_secret, 'sec"ret #1')

    def test_hls_proxy_wrapping_and_ffmpeg_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env_file = root / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "OPENLIST_BASE_URL=http://127.0.0.1:5244",
                        "OPENLIST_TOKEN=tok",
                        "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                        "OPENLIST_LEGACY_DIR=/Person/duanju",
                        "SOURCE_API_BASE=https://source.invalid",
                        "SOURCE_APP_SECRET=hls_secret",
                        f"STATE_DIR={root / 'state'}",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(project_root=root, env_file=env_file)
            logger = setup_logger(root / "logs", "2026-12-05")
            client = SourceApiClient(cfg, logger)

            # 验证外部 HLS 地址被包装为 /proxy/m3u8?url=...
            wrapped = client.wrap_proxy_m3u8("https://cdn.example.invalid/v/1.m3u8?token=abc")
            self.assertEqual(
                wrapped,
                "https://source.invalid/proxy/m3u8?url=https%3A%2F%2Fcdn.example.invalid%2Fv%2F1.m3u8%3Ftoken%3Dabc",
            )
            # 验证外部封面被包装为 /proxy/img?url=...
            self.assertEqual(
                client.resolve_cover_url("https://img.example.invalid/a.enc"),
                "https://source.invalid/proxy/img?url=https%3A%2F%2Fimg.example.invalid%2Fa.enc",
            )

            # 验证 HLS 下载触发 ffmpeg 并携带 HGClient User-Agent
            dest = root / "ep1.mp4"
            with mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"):
                fake_proc = mock.MagicMock()
                fake_proc.poll.return_value = 0
                fake_proc.returncode = 0
                fake_proc.communicate.return_value = ("", "")

                def fake_popen(cmd: List[str], **kwargs: Any) -> Any:
                    # 模拟 ffmpeg 写出输出文件
                    out_path = Path(cmd[-1])
                    out_path.write_bytes(b"MUXED_MP4_DATA" * 16)
                    self.assertIn("-user_agent", cmd)
                    ua_idx = cmd.index("-user_agent")
                    self.assertEqual(cmd[ua_idx + 1], "HGClient/hls_secret")
                    return fake_proc

                with mock.patch("subprocess.Popen", side_effect=fake_popen):
                    written = client.download_to_file(wrapped, dest, max_allowed_bytes=1024 * 1024, expect_video=True)
            self.assertGreater(written, 0)
            self.assertTrue(dest.is_file())

    def test_aes_cover_decryption(self) -> None:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from drama_sync.source_api import _IMG_AES_IV, _IMG_AES_KEY, SourceDrama, _decrypt_aes128_cbc_cover

        plain_jpg = b"\xff\xd8\xff\xe0" + (b"\x11" * 28)
        encryptor = Cipher(algorithms.AES(_IMG_AES_KEY), modes.CBC(_IMG_AES_IV)).encryptor()
        cipher_jpg = encryptor.update(plain_jpg) + encryptor.finalize()
        self.assertNotEqual(cipher_jpg[:4], b"\xff\xd8\xff\xe0")
        decrypted = _decrypt_aes128_cbc_cover(cipher_jpg)
        self.assertEqual(decrypted, plain_jpg)

        # 验证端到端 download_cover_to_file 对加密封面自动解密
        secret = "cover_test_secret"
        state = MockBackendState(secret)
        server = start_mock_server(state)
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                env_file = root / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"OPENLIST_BASE_URL={base_url}",
                            "OPENLIST_TOKEN=tok",
                            "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                            "OPENLIST_LEGACY_DIR=/Person/duanju",
                            f"SOURCE_API_BASE={base_url}",
                            f"SOURCE_APP_SECRET={secret}",
                            f"STATE_DIR={root / 'state'}",
                        ]
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {}, clear=True):
                    cfg = load_config(project_root=root, env_file=env_file)
                logger = setup_logger(root / "logs", "2026-12-05")
                client = SourceApiClient(cfg, logger)

                # 通过 monkeypatch requests.Session.get 模拟直连返回加密流、代理返回 403
                drama = SourceDrama(
                    drama_id="999",
                    raw_title="加密封面测试",
                    canonical_title="加密封面测试",
                    cover_url=f"{base_url}/proxy/img?url=https%3A%2F%2Fpic.example.invalid%2F1.enc",
                    raw_cover_url="https://pic.example.invalid/1.enc",
                )
                fake_resp = mock.MagicMock()
                fake_resp.status_code = 200
                fake_resp.headers = {"Content-Type": "binary/octet-stream", "Content-Length": str(len(cipher_jpg))}
                fake_resp.iter_content.return_value = [cipher_jpg]
                fake_resp.__enter__.return_value = fake_resp
                fake_resp.__exit__.return_value = False

                with mock.patch.object(client.session, "get", return_value=fake_resp):
                    out_cover = root / "poster.jpg"
                    written = client.download_cover_to_file(drama, out_cover)
                self.assertEqual(written, len(plain_jpg))
                self.assertEqual(out_cover.read_bytes(), plain_jpg)
        finally:
            server.shutdown()
            server.server_close()

    def test_dry_run_and_real_sync_and_circuit_breaker(self) -> None:
        secret = "unit_test_secret_token_999"
        state = MockBackendState(secret)
        server = start_mock_server(state)
        base_url = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                env_file = root / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"OPENLIST_BASE_URL={base_url}",
                            "OPENLIST_USERNAME=tester",
                            "OPENLIST_PASSWORD=test_pass_hidden",
                            "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                            "OPENLIST_LEGACY_DIR=/Person/duanju",
                            f"SOURCE_API_BASE={base_url}",
                            f"SOURCE_APP_SECRET={secret}",
                            "DAILY_MAX_GB=15",
                            "DAILY_MAX_FILES=80",
                            "DAILY_NEW_DRAMAS_MAX=10",
                            "UPLOAD_DELAY_MIN=0",
                            "UPLOAD_DELAY_MAX=0",
                            "DOWNLOAD_DELAY_MIN=0",
                            "DOWNLOAD_DELAY_MAX=0",
                            "MAIL_ENABLED=false",
                            "GIT_AUTO_PUSH=false",
                            f"STATE_DIR={root / 'state'}",
                            f"CACHE_DIR={root / 'tmp_downloads'}",
                            f"LOG_DIR={root / 'logs'}",
                            f"RUN_DIR={root / 'run'}",
                            f"HISTORY_DIR={root / 'history'}",
                        ]
                    ),
                    encoding="utf-8",
                )

                # 1. 通过 CLI 执行 --dry-run，确认无写盘、无删除、无正式归档日志
                rc = cli_main.main(["--dry-run", "--test-mail", "--env-file", str(env_file)])
                self.assertEqual(rc, 0)
                self.assertEqual(state.put_calls, [])
                self.assertEqual(state.remove_calls, [])
                self.assertFalse(list((root / "history").glob("*.md")))
                self.assertTrue(list((root / "logs").glob("mail_preview_*.html")))

                # 验证源站请求全部携带 HGClient/<secret>
                self.assertTrue(len(state.observed_user_agents) > 0)
                self.assertTrue(all(ua == f"HGClient/{secret}" for ua in state.observed_user_agents))

                # 2. 执行完整三层真实同步（模拟本地）
                cfg = load_config(project_root=root, env_file=env_file)
                cfg.ensure_local_dirs()
                logger = setup_logger(cfg.log_dir, "2026-12-05", secrets=cfg.secret_values())
                openlist = OpenListClient(cfg, logger)
                source = SourceApiClient(cfg, logger)
                quota = QuotaLedger(cfg, date_key="2026-12-05")
                engine = SyncEngine(cfg, openlist, source, quota, logger)

                result = engine.execute(dry_run=False)
                self.assertEqual(result.status, "completed")
                # Tier 1: 霸总归来合拢第3集 + 追更第4集，且已存在 poster.jpg 不重复下载
                self.assertIn("霸总归来", result.updated_dramas)
                self.assertEqual(result.updated_dramas["霸总归来"]["migrated_episodes"], [3])
                self.assertEqual(result.updated_dramas["霸总归来"]["new_episodes"], [4])
                self.assertNotIn("https://cdn.example.invalid/cover/101.enc", state.cover_downloads)
                bzg_readme = state.files["/Teldrive[短剧]/霸总归来 [连载中]"]["README.md"].decode("utf-8")
                self.assertIn("![封面](./poster.jpg)", bzg_readme)
                self.assertIn("9.1", bzg_readme)
                self.assertIn("都市、逆袭", bzg_readme)
                self.assertIn("霸总回归都市逆袭。", bzg_readme)

                # Tier 2: 老剧存货A（反查补全）与 仅老家有的剧（下架默认 [已完结]）全部迁移
                self.assertIn("老剧存货A", result.legacy_migrated)
                self.assertIn("仅老家有的剧", result.legacy_migrated)
                self.assertIn("/Teldrive[短剧]/老剧存货A [已完结]", state.files)
                self.assertIn("/Teldrive[短剧]/仅老家有的剧 [已完结]", state.files)
                old_a_readme = state.files["/Teldrive[短剧]/老剧存货A [已完结]"]["README.md"].decode("utf-8")
                self.assertIn("通过反查接口补全的老剧简介。", old_a_readme)
                self.assertIn("8.8", old_a_readme)

                # Tier 3: 仅下载未收录的 全新短剧B（绝不重复下载全角/半角差异的 重生之(都市)神医 及已有剧）
                self.assertEqual(list(result.new_dramas.keys()), ["全新短剧B"])
                self.assertEqual(sorted(result.new_dramas["全新短剧B"]["episodes"]), [1, 2])
                self.assertIn("https://cdn.example.invalid/cover/104.enc", state.cover_downloads)
                new_b_files = state.files["/Teldrive[短剧]/全新短剧B [连载中]"]
                self.assertIn("poster.jpg", new_b_files)
                self.assertIn("README.md", new_b_files)
                self.assertIn("第001集.mp4", new_b_files)
                self.assertIn("第002集.mp4", new_b_files)

                # OneDrive 存量已清空，且增量收工统计与实际写入完全一致
                self.assertEqual(result.legacy_videos_after, 0)
                self.assertEqual(result.teldrive_dramas_after, 5)
                self.assertEqual(result.teldrive_videos_after, 11)
                # 本地临时目录不留残余文件
                self.assertEqual(list(cfg.cache_dir.iterdir()), [])

                # 2.5 验证源站由连载中变为已完结时，自动重命名文件夹为 [已完结] 并刷新 README.md
                state.d1_ended = True
                quota_rename = QuotaLedger(cfg, date_key="2026-12-08")
                res_rename = SyncEngine(cfg, openlist, source, quota_rename, logger).execute(dry_run=False)
                self.assertEqual(res_rename.status, "completed")
                self.assertIn(
                    "/Teldrive[短剧]/霸总归来 [连载中] -> /Teldrive[短剧]/霸总归来 [已完结]",
                    state.rename_calls,
                )
                self.assertIn("/Teldrive[短剧]/霸总归来 [已完结]", state.files)
                self.assertNotIn("/Teldrive[短剧]/霸总归来 [连载中]", state.files)
                bzg_ended_readme = state.files["/Teldrive[短剧]/霸总归来 [已完结]"]["README.md"].decode("utf-8")
                self.assertIn("已完结", bzg_ended_readme)

                # 3. 校验日志与 HTML 战报脱敏（绝无 secret / password）
                md = render_daily_history_markdown(cfg, quota, result)
                html_out = render_html_report(cfg, result)
                subj = build_mail_subject(result)
                self.assertTrue(subj.startswith("[短剧同步日报] 2026-12-05 完成｜写入"))
                for forbidden in (secret, "test_pass_hidden"):
                    self.assertNotIn(forbidden, md)
                    self.assertNotIn(forbidden, html_out)

                # 4. 校验文件锁防重入
                with acquire_run_lock(cfg.lock_file_path):
                    with self.assertRaises(AlreadyRunningError):
                        with acquire_run_lock(cfg.lock_file_path):
                            pass

                # 5. 校验 429 / FLOOD_WAIT 熔断机制
                state.trigger_flood_on_put = True
                state.files["/Person/duanju/熔断测试剧"] = {"第001集.mp4": b"Z" * 1024}
                quota2 = QuotaLedger(cfg, date_key="2026-12-06")
                engine2 = SyncEngine(cfg, OpenListClient(cfg, logger), source, quota2, logger)
                res_cb = engine2.execute(dry_run=False)
                self.assertEqual(res_cb.status, "circuit_broken")
                self.assertTrue(res_cb.is_alert)
                self.assertTrue(build_mail_subject(res_cb).startswith("[短剧同步告警] 2026-12-06 异常/熔断"))

                # 6. 校验达到每日文件数红线时安全收工，不触发第三优先级
                state.trigger_flood_on_put = False
                state.files["/Person/duanju/限额测试剧"] = {
                    "第001集.mp4": b"X" * 512,
                    "第002集.mp4": b"Y" * 512,
                }
                env_file_cap = root / ".env.cap"
                env_file_cap.write_text(
                    env_file.read_text(encoding="utf-8").replace("DAILY_MAX_FILES=80", "DAILY_MAX_FILES=2"),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"DAILY_MAX_FILES": "2"}):
                    cfg_cap = load_config(project_root=root, env_file=env_file_cap)
                    quota3 = QuotaLedger(cfg_cap, date_key="2026-12-07")
                    engine3 = SyncEngine(cfg_cap, OpenListClient(cfg_cap, logger), source, quota3, logger)
                    res_cap = engine3.execute(dry_run=False)
                self.assertEqual(res_cap.status, "quota_reached")
                self.assertEqual(res_cap.day_written_files, 2)
                self.assertEqual(res_cap.new_dramas, {})

                # 7. 校验第一优先级仅合拢搬运 OneDrive 旧集时，战报不误报“本次无存量搬运”且正确拆分来源
                coloc_result = RunExecutionResult(
                    date_str="2026-12-09",
                    started_at="2026-12-09 00:00:00",
                    ended_at="2026-12-09 00:10:00",
                    duration_sec=600.0,
                    dry_run=False,
                    status="quota_reached",
                    stop_reason="已达单日最大写入文件数红线 (80/80 集)",
                    daily_max_bytes=cfg.daily_max_bytes,
                    daily_max_files=80,
                    day_written_bytes=1024 * 1024 * 100,
                    day_written_files=80,
                    updated_dramas={
                        "合拢测试剧": {
                            "new_episodes": [],
                            "migrated_episodes": list(range(1, 81)),
                            "extra_files": [],
                            "bytes": 1024 * 1024 * 100,
                        }
                    },
                )
                coloc_html = render_html_report(cfg, coloc_result)
                self.assertIn("OneDrive 存货搬运 80 集", coloc_html)
                self.assertIn("源站新集下载 0 集", coloc_html)
                self.assertIn("暂未下载（合拢先达上限）", coloc_html)
                self.assertNotIn("本次无存量搬运", coloc_html)

                coloc_quota = QuotaLedger(cfg, date_key="2026-12-09")
                coloc_quota.today["written_bytes"] = 1024 * 1024 * 100
                coloc_quota.today["written_files"] = 80
                coloc_quota.today["updated_dramas"] = coloc_result.updated_dramas
                coloc_md = render_daily_history_markdown(cfg, coloc_quota, coloc_result)
                self.assertIn("OneDrive 存货搬运 **80** 集", coloc_md)
                self.assertIn("暂未下载（合拢先达上限）", coloc_md)
                self.assertNotIn("今日暂无老存货搬运", coloc_md)
        finally:
            server.shutdown()
            server.server_close()

    def test_readme_overwrite_and_aux_size_check_and_tier1_gap(self) -> None:
        secret = "overwrite_test_secret"
        state = MockBackendState(secret)
        state.reject_put_if_exists = True
        # 在目标盘制造残缺剧集（缺第2集，且目标盘 poster.jpg 损坏为 0 字节）
        state.files["/Teldrive[短剧]/老剧存货A [已完结]"] = {
            "第001集.mp4": b"D" * 2048,
            "poster.jpg": b"",
            "README.md": b"OLD",
        }
        state.files["/Person/duanju/老剧存货A"] = {
            "第001集.mp4": b"D" * 2048,
            "第002集.mp4": b"E" * 2048,
            "poster.jpg": b"VALID_POSTER",
        }
        # 重生之（都市）神医 已完结但总集数3、缺第2集，模拟仅靠 max_episode 会误跳过的场景
        state.files["/Teldrive[短剧]/重生之（都市）神医 [已完结]"] = {
            "第001集.mp4": b"R" * 1024,
            "第003集.mp4": b"R" * 1024,
            "README.md": b"OLD_README",
        }
        server = start_mock_server(state)
        base_url = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                env_file = root / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"OPENLIST_BASE_URL={base_url}",
                            "OPENLIST_TOKEN=mock_jwt_token",
                            "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                            "OPENLIST_LEGACY_DIR=/Person/duanju",
                            f"SOURCE_API_BASE={base_url}",
                            f"SOURCE_APP_SECRET={secret}",
                            "CIRCUIT_BREAKER_MAX_FAILURES=1",
                            "UPLOAD_DELAY_MIN=0",
                            "UPLOAD_DELAY_MAX=0",
                            "DOWNLOAD_DELAY_MIN=0",
                            "DOWNLOAD_DELAY_MAX=0",
                            "MAIL_ENABLED=false",
                            "GIT_AUTO_PUSH=false",
                            f"STATE_DIR={root / 'state'}",
                            f"CACHE_DIR={root / 'tmp_downloads'}",
                            f"LOG_DIR={root / 'logs'}",
                            f"RUN_DIR={root / 'run'}",
                            f"HISTORY_DIR={root / 'history'}",
                        ]
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {}, clear=True):
                    cfg = load_config(project_root=root, env_file=env_file)
                cfg.ensure_local_dirs()
                logger = setup_logger(cfg.log_dir, "2026-12-06", secrets=cfg.secret_values())
                openlist = OpenListClient(cfg, logger)
                source = SourceApiClient(cfg, logger)
                quota = QuotaLedger(cfg, date_key="2026-12-06")
                engine = SyncEngine(cfg, openlist, source, quota, logger)

                # 1. 验证多次覆盖已存在 README.md 即使 CIRCUIT_BREAKER_MAX_FAILURES=1 也不会误触发熔断
                readme_tmp = cfg.cache_dir / "test_readme.md"
                for idx in range(3):
                    readme_tmp.write_text(f"README v{idx}", encoding="utf-8")
                    engine._put_overwrite_text_file(
                        readme_tmp,
                        "/Teldrive[短剧]/重生之（都市）神医 [已完结]/README.md",
                        "/Teldrive[短剧]/重生之（都市）神医 [已完结]",
                        "README.md",
                        exists=True,
                    )
                    # 即使调用方误传 exists=False 也不应累计失败计数
                    engine._put_overwrite_text_file(
                        readme_tmp,
                        "/Teldrive[短剧]/重生之（都市）神医 [已完结]/README.md",
                        "/Teldrive[短剧]/重生之（都市）神医 [已完结]",
                        "README.md",
                        exists=False,
                    )
                self.assertEqual(int(quota.today.get("consecutive_failures") or 0), 0)

                # 2. 验证 aux_files 迁移发现目标端为 0 字节损坏文件时不误删老家文件，而是重新迁移覆盖
                engine.execute(dry_run=False)
                self.assertEqual(
                    state.files["/Teldrive[短剧]/老剧存货A [已完结]"]["poster.jpg"],
                    b"VALID_POSTER",
                )

                # 2.5 验证 Tier 1 缺集判定按实际集数/缺口比对：即使已完结且 max_episode=3，缺第 2 集仍会被识别追更
                from drama_sync.inventory import build_dual_inventory
                from drama_sync.source_api import SourceDrama, SourceEpisode

                snap = build_dual_inventory(openlist, cfg, logger, save_manifest=False)
                fake_src_gap = SourceDrama(
                    drama_id="105",
                    raw_title="重生之(都市)神医",
                    canonical_title="重生之(都市)神医",
                    match_key=drama_match_key("重生之(都市)神医"),
                    is_ended=True,
                    total_episodes=3,
                    episodes=[
                        SourceEpisode(episode_num=1),
                        SourceEpisode(episode_num=2),
                        SourceEpisode(episode_num=3),
                    ],
                )
                with mock.patch.object(source, "fetch_drama_detail", return_value=fake_src_gap):
                    gap_candidates = engine._find_tier1_candidates(snap, [fake_src_gap])
                self.assertEqual(len(gap_candidates), 1)
                self.assertEqual([ep.episode_num for ep in gap_candidates[0][2]], [2])

                # 3. 预缓存路由后再次运行，应跳过冗余 probe_endpoints() 探测
                res_cached = SyncEngine(cfg, openlist, SourceApiClient(cfg, logger), QuotaLedger(cfg, date_key="2026-12-07"), logger).execute(
                    dry_run=False
                )
                self.assertTrue(res_cached.api_probe_report.get("skipped_probe"))
        finally:
            server.shutdown()
            server.server_close()

    def test_tier3_quota_exceeded_creates_no_empty_folder(self) -> None:
        secret = "tier3_empty_guard_secret"
        state = MockBackendState(secret)
        # 清空老存货与连载更新需求，只保留第三优先级新剧 全新短剧B（每集 1024 字节）
        state.files = {
            "/Teldrive[短剧]/霸总归来 [已完结]": {
                "第001集.mp4": b"A" * 1024,
                "第002集.mp4": b"B" * 1024,
                "第003集.mp4": b"C" * 1024,
                "第004集.mp4": b"D" * 1024,
            },
            "/Teldrive[短剧]/重生之（都市）神医 [已完结]": {
                "第001集.mp4": b"R" * 1024,
            },
        }
        state.d1_ended = True
        server = start_mock_server(state)
        base_url = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                env_file = root / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"OPENLIST_BASE_URL={base_url}",
                            "OPENLIST_TOKEN=mock_jwt_token",
                            "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                            "OPENLIST_LEGACY_DIR=/Person/duanju",
                            f"SOURCE_API_BASE={base_url}",
                            f"SOURCE_APP_SECRET={secret}",
                            "DAILY_MAX_GB=1",
                            "DAILY_MAX_FILES=80",
                            "UPLOAD_DELAY_MIN=0",
                            "UPLOAD_DELAY_MAX=0",
                            "DOWNLOAD_DELAY_MIN=0",
                            "DOWNLOAD_DELAY_MAX=0",
                            "MAIL_ENABLED=false",
                            "GIT_AUTO_PUSH=false",
                            f"STATE_DIR={root / 'state'}",
                            f"CACHE_DIR={root / 'tmp_downloads'}",
                            f"LOG_DIR={root / 'logs'}",
                            f"RUN_DIR={root / 'run'}",
                            f"HISTORY_DIR={root / 'history'}",
                        ]
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {}, clear=True):
                    cfg = load_config(project_root=root, env_file=env_file)
                cfg.ensure_local_dirs()
                logger = setup_logger(cfg.log_dir, "2026-12-06", secrets=cfg.secret_values())
                quota = QuotaLedger(cfg, date_key="2026-12-06")
                # 仅留 500 字节余量，不足以容纳第 1 集（1024 字节）
                quota.today["written_bytes"] = cfg.daily_max_bytes - 500

                res = SyncEngine(cfg, OpenListClient(cfg, logger), SourceApiClient(cfg, logger), quota, logger).execute(
                    dry_run=False
                )
                self.assertEqual(res.status, "quota_reached")
                self.assertNotIn("/Teldrive[短剧]/全新短剧B [连载中]", state.files)
                self.assertEqual(state.cover_downloads, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_public_history_sanitization_and_git_rebase_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bare_repo = tmp / "remote.git"
            seed_repo = tmp / "seed"
            work_repo = tmp / "work"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_repo)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare_repo), str(seed_repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "tester"], cwd=seed_repo, check=True)
            subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=seed_repo, check=True)
            (seed_repo / "history").mkdir(exist_ok=True)
            (seed_repo / "history" / "2026-12-06.md").write_text("# remote init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed_repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=seed_repo, check=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=seed_repo, check=True, capture_output=True)

            # 克隆工作副本，然后在远端制造同文件冲突提交
            subprocess.run(["git", "clone", str(bare_repo), str(work_repo)], check=True, capture_output=True)
            (seed_repo / "history" / "2026-12-06.md").write_text("# remote conflicting line\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed_repo, check=True)
            subprocess.run(["git", "commit", "-m", "remote edit"], cwd=seed_repo, check=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=seed_repo, check=True, capture_output=True)

            env_file = work_repo / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "OPENLIST_BASE_URL=http://10.20.30.40:5244",
                        "OPENLIST_TOKEN=openlist_tok_secret",
                        "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                        "OPENLIST_LEGACY_DIR=/Person/duanju",
                        "SOURCE_API_BASE=https://secret-source.example.org",
                        "SOURCE_APP_SECRET=app_secret_xyz",
                        "SMTP_HOST=smtp.private.org",
                        "SMTP_USER=bot_sender@private.org",
                        "SMTP_PASS=smtp_pass_xyz",
                        "SMTP_TO=owner_recv@private.org",
                        "GIT_AUTO_PUSH=true",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(project_root=work_repo, env_file=env_file)
            cfg.ensure_local_dirs()
            logger = setup_logger(cfg.log_dir, "2026-12-06", secrets=cfg.secret_values())
            quota = QuotaLedger(cfg, date_key="2026-12-06")
            res = RunExecutionResult(
                date_str="2026-12-06",
                started_at="2026-12-06 03:00:00",
                ended_at="2026-12-06 03:05:00",
                duration_sec=300.0,
                dry_run=False,
                status="error",
                stop_reason="连接 https://secret-source.example.org/api/videos 失败 (SMTP bot_sender@private.org)",
                warnings=[
                    "HTTPSConnectionPool(host='secret-source.example.org', port=443): OpenList http://10.20.30.40:5244/api 通知 owner_recv@private.org"
                ],
            )

            hist_path = write_and_push_history(cfg, quota, res, logger)
            md_content = hist_path.read_text(encoding="utf-8")
            for sensitive in (
                "secret-source.example.org",
                "10.20.30.40",
                "smtp.private.org",
                "bot_sender@private.org",
                "owner_recv@private.org",
                "app_secret_xyz",
            ):
                self.assertNotIn(sensitive, md_content)
            # 验证 pull --rebase 冲突时已自动 rebase --abort，未留下 rebase-merge/rebase-apply
            self.assertFalse((work_repo / ".git" / "rebase-merge").exists())
            self.assertFalse((work_repo / ".git" / "rebase-apply").exists())

    def test_run_detached_midnight_status(self) -> None:
        script_src = Path(__file__).resolve().parent.parent / "scripts" / "run_detached.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "scripts").mkdir()
            target_script = root / "scripts" / "run_detached.sh"
            shutil.copy2(script_src, target_script)
            target_script.chmod(0o755)
            (root / "state").mkdir()
            (root / "run").mkdir()
            (root / "logs").mkdir()

            today_cst = today_str("Asia/Shanghai")
            # 模拟昨日启动、跨午夜后今日结束：今日配额账本尚未建档，但 run/status.json 已写入今日结束终态
            (root / "state" / "daily_quota.json").write_text(json.dumps({"days": {}}), encoding="utf-8")
            (root / "run" / "status.json").write_text(
                json.dumps(
                    {
                        "state": "completed",
                        "started_at": "2026-01-01 23:55:00",
                        "ended_at": f"{today_cst} 00:05:00",
                        "stop_reason": "跨午夜完成",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (root / "logs" / "sync_yesterday.log").write_text("midnight log line\n", encoding="utf-8")

            proc = subprocess.run(
                ["bash", str(target_script), "status"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("STATE=completed", proc.stdout)
            self.assertIn("midnight log line", proc.stdout)

    def test_long_tail_pending_resume_and_tier3_deep_pagination(self) -> None:
        secret = "long_tail_test_secret"
        state = MockBackendState(secret)
        # 仅保留目标盘已有的 1 部第 1 页老连载剧（模拟跌出第 1 页），验证 search 兜底 + 断点续传 + 深翻页
        state.files = {
            "/Teldrive[短剧]/老连载掉出首页 [连载中]": {
                "第001集.mp4": b"A" * 512,
            },
            "/Teldrive[短剧]/已收录第1页剧 [已完结]": {
                "第001集.mp4": b"B" * 512,
            },
        }
        server = start_mock_server(state)
        base_url = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                env_file = root / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"OPENLIST_BASE_URL={base_url}",
                            "OPENLIST_TOKEN=mock_jwt_token",
                            "OPENLIST_TARGET_DIR=/Teldrive[短剧]",
                            "OPENLIST_LEGACY_DIR=/Person/duanju",
                            f"SOURCE_API_BASE={base_url}",
                            f"SOURCE_APP_SECRET={secret}",
                            "SOURCE_CATALOG_MAX_PAGES=1",
                            "DAILY_MAX_GB=1",
                            "DAILY_MAX_FILES=3",
                            "DAILY_NEW_DRAMAS_MAX=10",
                            "UPLOAD_DELAY_MIN=0",
                            "UPLOAD_DELAY_MAX=0",
                            "DOWNLOAD_DELAY_MIN=0",
                            "DOWNLOAD_DELAY_MAX=0",
                            "MAIL_ENABLED=false",
                            "GIT_AUTO_PUSH=false",
                            f"STATE_DIR={root / 'state'}",
                            f"CACHE_DIR={root / 'tmp_downloads'}",
                            f"LOG_DIR={root / 'logs'}",
                            f"RUN_DIR={root / 'run'}",
                            f"HISTORY_DIR={root / 'history'}",
                        ]
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {}, clear=True):
                    cfg = load_config(project_root=root, env_file=env_file)
                cfg.ensure_local_dirs()
                logger = setup_logger(cfg.log_dir, "2026-12-07", secrets=cfg.secret_values())
                openlist = OpenListClient(cfg, logger)
                source = SourceApiClient(cfg, logger)

                from drama_sync.source_api import SourceDrama, SourceEpisode

                # 构造：第1页只有已收录剧；第2页有一部3集已完结新剧（半部受限额打断）
                p1 = [
                    SourceDrama(
                        drama_id="201",
                        raw_title="已收录第1页剧",
                        canonical_title="已收录第1页剧",
                        match_key=drama_match_key("已收录第1页剧"),
                        is_ended=True,
                        total_episodes=1,
                    )
                ]
                p2 = [
                    SourceDrama(
                        drama_id="202",
                        raw_title="深翻页新剧C",
                        canonical_title="深翻页新剧C",
                        match_key=drama_match_key("深翻页新剧C"),
                        is_ended=True,
                        total_episodes=3,
                    )
                ]
                ongoing_tail = SourceDrama(
                    drama_id="203",
                    raw_title="老连载掉出首页",
                    canonical_title="老连载掉出首页",
                    match_key=drama_match_key("老连载掉出首页"),
                    is_ended=False,
                    total_episodes=2,
                    episodes=[
                        SourceEpisode(episode_num=1, video_url=f"{base_url}/proxy/video/203/1.mp4"),
                        SourceEpisode(episode_num=2, video_url=f"{base_url}/proxy/video/203/2.mp4"),
                    ],
                )
                deep_new_c = SourceDrama(
                    drama_id="202",
                    raw_title="深翻页新剧C",
                    canonical_title="深翻页新剧C",
                    match_key=drama_match_key("深翻页新剧C"),
                    is_ended=True,
                    total_episodes=3,
                    episodes=[
                        SourceEpisode(episode_num=1, video_url=f"{base_url}/proxy/video/202/1.mp4"),
                        SourceEpisode(episode_num=2, video_url=f"{base_url}/proxy/video/202/2.mp4"),
                        SourceEpisode(episode_num=3, video_url=f"{base_url}/proxy/video/202/3.mp4"),
                    ],
                )

                def fake_window(start_page: int = 1, max_pages: Optional[int] = None):
                    if start_page == 1:
                        return p1, False, 1
                    if start_page == 2:
                        return p2, True, 2
                    return [], True, start_page

                def fake_detail(drama: SourceDrama) -> SourceDrama:
                    if drama.drama_id == "202":
                        return deep_new_c
                    if drama.drama_id == "203":
                        return ongoing_tail
                    return drama

                source.profile["catalog_path"] = "/api/videos"
                source.profile["detail_path"] = "/api/videos/{id}"

                with (
                    mock.patch.object(source, "fetch_catalog_window", side_effect=fake_window),
                    mock.patch.object(source, "search_drama", return_value=ongoing_tail),
                    mock.patch.object(source, "fetch_drama_detail", side_effect=fake_detail),
                ):
                    # 第1天配额3集：Tier1 追更老连载第2集(1集) + Tier3 深翻第2页下载深翻页新剧C第1~2集(2集) 后触顶
                    quota_day1 = QuotaLedger(cfg, date_key="2026-12-07")
                    res1 = SyncEngine(cfg, openlist, source, quota_day1, logger).execute(dry_run=False)
                    self.assertEqual(res1.status, "quota_reached")
                    self.assertEqual(res1.updated_dramas["老连载掉出首页"]["new_episodes"], [2])
                    self.assertEqual(res1.new_dramas["深翻页新剧C"]["episodes"], [1, 2])

                    # 验证深翻页新剧C已记入 pending_dramas
                    sync_state = json.loads(cfg.sync_state_path.read_text(encoding="utf-8"))
                    self.assertIn(drama_match_key("深翻页新剧C"), sync_state["pending_dramas"])

                    # 第2天：即使 深翻页新剧C 不在第1页目录中，Tier1 也应通过 pending_dramas 自动续传第3集并清理记录
                    def fake_search(title: str) -> Optional[SourceDrama]:
                        if "深翻页新剧C" in title:
                            return deep_new_c
                        if "老连载掉出首页" in title:
                            return ongoing_tail
                        return None

                    with mock.patch.object(source, "search_drama", side_effect=fake_search):
                        quota_day2 = QuotaLedger(cfg, date_key="2026-12-08")
                        res2 = SyncEngine(cfg, openlist, source, quota_day2, logger).execute(dry_run=False)
                    self.assertEqual(res2.status, "completed")
                    self.assertEqual(res2.updated_dramas["深翻页新剧C"]["new_episodes"], [3])
                    sync_state_after = json.loads(cfg.sync_state_path.read_text(encoding="utf-8"))
                    self.assertNotIn(drama_match_key("深翻页新剧C"), sync_state_after["pending_dramas"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
