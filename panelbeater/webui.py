# Copyright (C) 2026 Jenna Nelson
# SPDX-License-Identifier: GPL-2.0-or-later
"""稼働中の panelbeater daemon に管理用 Web UI を提供する。"""

from __future__ import annotations

import configparser
import json
import os
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

from .config import Config, config_paths

MAX_BODY = 16 * 1024
EDITABLE = {
    "transport",
    "scanner",
    "name",
    "resolution",
    "mode",
    "simplex",
    "pdf",
    "blank_removal",
    "blank_threshold",
    "max_sheets",
    "interval",
    "dim_after",
    "dim_timer",
}
RESTART_REQUIRED = {"transport", "scanner", "name", "interval", "dim_after", "dim_timer"}
BOOLEAN_KEYS = {"simplex", "pdf", "blank_removal"}


class ScanBusyError(RuntimeError):
    """スキャンの開始待ち、または実行中であることを示す。"""


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "yes", "true", "on"}:
            return True
        if lowered in {"0", "no", "false", "off"}:
            return False
    raise ValueError("真偽値を指定してください")


def _normalize_setting(key: str, value):
    if key in BOOLEAN_KEYS:
        return "yes" if _as_bool(value) else "no"
    if key == "transport":
        result = str(value).strip().lower()
        if result not in {"auto", "network", "usb"}:
            raise ValueError("transport は auto / network / usb のいずれかです")
        return result
    if key == "scanner":
        result = str(value).strip()
        if len(result) > 255 or any(c in result for c in "\r\n\x00"):
            raise ValueError("scanner の値が不正です")
        return result or "auto"
    if key == "name":
        result = str(value).strip()
        if len(result) > 80 or any(ord(c) < 32 for c in result):
            raise ValueError("name は80文字以内で指定してください")
        return result
    if key == "mode":
        result = str(value).strip().lower()
        if result not in {"color", "gray", "lineart"}:
            raise ValueError("mode は color / gray / lineart のいずれかです")
        return result
    if key == "resolution":
        result = int(value)
        if result not in {150, 200, 300, 600}:
            raise ValueError("resolution は 150 / 200 / 300 / 600 のいずれかです")
        return str(result)
    if key in {"max_sheets", "interval", "dim_after", "dim_timer"}:
        result = int(value)
        limits = {
            "max_sheets": (1, 100),
            "interval": (5, 60),
            "dim_after": (0, 480),
            "dim_timer": (0, 224),
        }
        low, high = limits[key]
        if not low <= result <= high:
            raise ValueError(f"{key} は {low} から {high} の範囲で指定してください")
        return str(result)
    if key == "blank_threshold":
        result = float(value)
        if not 0 <= result <= 1:
            raise ValueError("blank_threshold は 0 から 1 の範囲で指定してください")
        return str(result)
    raise ValueError(f"変更できない設定です: {key}")


class WebState:
    """スキャン待ち行列、ジョブ履歴、設定、保存ファイルをスレッド安全に扱う。"""

    def __init__(
        self,
        cfg: Config,
        transport: str,
        status_provider: Callable[[], dict] | None = None,
    ):
        self.cfg = cfg
        self.transport = transport
        self.status_provider = status_provider or (lambda: {})
        self.lock = threading.RLock()
        self.jobs: deque[dict] = deque(maxlen=30)
        self.pending: deque[str] = deque()
        self.active_job_id: str | None = None

    def request_scan(self) -> dict:
        with self.lock:
            if self.active_job_id or self.pending:
                raise ScanBusyError("スキャン中、または開始待ちです")
            job = {
                "id": uuid.uuid4().hex[:12],
                "source": "Web UI",
                "status": "queued",
                "created_at": _now(),
                "started_at": None,
                "finished_at": None,
                "file": None,
                "file_url": None,
                "error": None,
            }
            self.jobs.appendleft(job)
            self.pending.append(job["id"])
            return dict(job)

    def has_pending(self) -> bool:
        with self.lock:
            return bool(self.pending)

    def take_scan_request(self) -> str | None:
        with self.lock:
            return self.pending.popleft() if self.pending else None

    def start_scan(self, source: str, requested_id: str | None = None) -> str | None:
        with self.lock:
            if self.active_job_id:
                return None
            job_id = requested_id
            if job_id is None and self.pending:
                job_id = self.pending.popleft()
            job = self._find_job(job_id) if job_id else None
            if job is None:
                job_id = uuid.uuid4().hex[:12]
                job = {
                    "id": job_id,
                    "source": source,
                    "status": "queued",
                    "created_at": _now(),
                    "started_at": None,
                    "finished_at": None,
                    "file": None,
                    "file_url": None,
                    "error": None,
                }
                self.jobs.appendleft(job)
            if job["source"] != "Web UI":
                job["source"] = source
            job["status"] = "scanning"
            job["started_at"] = _now()
            job["error"] = None
            self.active_job_id = job_id
            return job_id

    def processing(self, job_id: str | None) -> None:
        with self.lock:
            job = self._find_job(job_id)
            if job:
                job["status"] = "processing"
            if self.active_job_id == job_id:
                self.active_job_id = None

    def complete(self, job_id: str | None, path: Path | None) -> None:
        with self.lock:
            job = self._find_job(job_id)
            if job:
                if path is None:
                    job["status"] = "failed"
                    job["error"] = "スキャン結果をファイル化できませんでした"
                else:
                    job["status"] = "completed"
                    job["file"] = path.name
                    job["file_url"] = self._download_url(path)
                job["finished_at"] = _now()
            if self.active_job_id == job_id:
                self.active_job_id = None

    def fail(self, job_id: str | None, message: str) -> None:
        with self.lock:
            job = self._find_job(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = message[:300]
                job["finished_at"] = _now()
            if self.active_job_id == job_id:
                self.active_job_id = None

    def jobs_payload(self) -> list[dict]:
        with self.lock:
            return [dict(job) for job in self.jobs]

    def status_payload(self) -> dict:
        try:
            status = dict(self.status_provider() or {})
        except Exception as exc:  # noqa: BLE001 -- 状態取得の失敗で UI を止めない
            status = {"reachable": False, "error": str(exc)[:200]}
        with self.lock:
            status.update(
                {
                    "transport": status.get("transport", self.transport),
                    "scanner": status.get("scanner", self.cfg.get("scanner", "auto")),
                    "scanning": self.active_job_id is not None,
                    "processing": any(job["status"] == "processing" for job in self.jobs),
                    "active_job_id": self.active_job_id,
                }
            )
        return status

    def settings_payload(self) -> dict:
        with self.lock:
            return {
                "transport": self.cfg.get("transport", "auto"),
                "scanner": self.cfg.get("scanner", "auto"),
                "name": self.cfg.name,
                "output_dir": str(self.cfg.output_dir),
                "resolution": int(self.cfg.num("resolution", 300)),
                "mode": self.cfg.get("mode", "color"),
                "simplex": self.cfg.flag("simplex"),
                "pdf": self.cfg.flag("pdf"),
                "blank_removal": self.cfg.flag("blank_removal"),
                "blank_threshold": self.cfg.num("blank_threshold", 0.5),
                "max_sheets": int(self.cfg.num("max_sheets", 100)),
                "interval": int(self.cfg.num("interval", 15)),
                "dim_after": int(self.cfg.num("dim_after", 0)),
                "dim_timer": int(self.cfg.num("dim_timer", 0)),
                "restart_required_fields": sorted(RESTART_REQUIRED),
            }

    def update_settings(self, changes) -> dict:
        if not isinstance(changes, dict) or not changes:
            raise ValueError("変更する設定を指定してください")
        unknown = set(changes) - EDITABLE
        if unknown:
            raise ValueError("変更できない設定です: " + ", ".join(sorted(unknown)))
        normalized = {}
        for key, value in changes.items():
            if f"PANELBEATER_{key.upper()}" in os.environ:
                raise ValueError(f"{key} は環境変数で指定されているため Web UI から変更できません")
            normalized[key] = _normalize_setting(key, value)
        with self.lock:
            self.cfg.values.update(normalized)
            target = self.cfg.source or config_paths()[0]
            _save_config(target, self.cfg.values)
            self.cfg.source = target
            response = self.settings_payload()
            response["changed_fields"] = sorted(normalized)
            response["restart_required"] = bool(set(normalized) & RESTART_REQUIRED)
            return response

    def scans_payload(self) -> list[dict]:
        root = self.cfg.output_dir
        try:
            resolved_root = root.resolve(strict=True)
        except OSError:
            return []
        if not resolved_root.is_dir():
            return []
        result = []
        for path in resolved_root.glob("*.pdf"):
            try:
                resolved = path.resolve(strict=True)
                if not resolved.is_file() or resolved.parent != resolved_root:
                    continue
                stat = resolved.stat()
            except OSError:
                continue
            result.append(
                {
                    "name": resolved.name,
                    "size": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(),
                    "url": "/api/scans/" + quote(resolved.name),
                }
            )
        result.sort(key=lambda item: item["modified_at"], reverse=True)
        return result[:100]

    def scan_path(self, name: str) -> Path | None:
        if not name or name in {".", ".."} or Path(name).name != name:
            return None
        if not name.lower().endswith(".pdf"):
            return None
        try:
            root = self.cfg.output_dir.resolve(strict=True)
            path = (root / name).resolve(strict=True)
            if path.parent != root or not path.is_file():
                return None
            return path
        except OSError:
            return None

    def _download_url(self, path: Path) -> str | None:
        if path.suffix.lower() != ".pdf":
            return None
        try:
            root = self.cfg.output_dir.resolve(strict=True)
            resolved = path.resolve(strict=True)
            if resolved.parent != root or not resolved.is_file():
                return None
            return "/api/scans/" + quote(resolved.name)
        except OSError:
            return None

    def _find_job(self, job_id: str | None) -> dict | None:
        if not job_id:
            return None
        return next((job for job in self.jobs if job["id"] == job_id), None)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _save_config(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = configparser.ConfigParser(interpolation=None)
    parser["panelbeater"] = {key: str(value) for key, value in values.items()}
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            parser.write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class WebUI:
    def __init__(
        self,
        cfg: Config,
        transport: str,
        status_provider: Callable[[], dict] | None = None,
        log: Callable[[str], None] = print,
    ):
        self.cfg = cfg
        self.state = WebState(cfg, transport, status_provider)
        self.host = cfg.get("webui_host", "127.0.0.1")
        try:
            self.port = int(cfg.get("webui_port", "8765"))
        except ValueError as exc:
            raise ValueError("Web UI のポート番号が不正です") from exc
        if not self.host or not 0 <= self.port <= 65535:
            raise ValueError("Web UI の bind アドレスまたはポートが不正です")
        self.allowed_hosts = {"localhost", "127.0.0.1", "::1"}
        if self.host not in {"0.0.0.0", "::", ""}:
            self.allowed_hosts.add(self.host.strip("[]").lower())
        self.allowed_hosts.update(
            item.strip().strip("[]").lower()
            for item in cfg.get("webui_allowed_hosts", "").split(",")
            if item.strip()
        )
        self.log = log
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        page_path = Path(__file__).with_name("web").joinpath("index.html")
        page = page_path.read_bytes()
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            server_version = "panelbeater"

            def log_message(self, fmt, *args):
                return

            def _headers(self, content_type: str, length: int) -> None:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
                )

            def _json(self, value, status: int = 200) -> None:
                data = json.dumps(value, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self._headers("application/json; charset=utf-8", len(data))
                self.end_headers()
                self.wfile.write(data)

            def _same_origin(self) -> bool:
                origin = self.headers.get("Origin")
                host_header = self.headers.get("Host", "")
                try:
                    request_host = urlsplit("//" + host_header).hostname
                    origin_url = urlsplit(origin) if origin else None
                except ValueError:
                    return False
                return bool(
                    request_host
                    and request_host.lower() in self.server.allowed_hosts
                    and origin_url
                    and origin_url.scheme in {"http", "https"}
                    and origin_url.netloc.lower() == host_header.lower()
                )

            def _allowed_host(self) -> bool:
                try:
                    request_host = urlsplit("//" + self.headers.get("Host", "")).hostname
                except ValueError:
                    return False
                return bool(request_host and request_host.lower() in self.server.allowed_hosts)

            def do_GET(self):
                if not self._allowed_host():
                    self._json({"error": "許可されていない Host です"}, 403)
                    return
                path = urlsplit(self.path).path
                if path == "/":
                    self.send_response(200)
                    self._headers("text/html; charset=utf-8", len(page))
                    self.end_headers()
                    self.wfile.write(page)
                elif path == "/api/status":
                    self._json(state.status_payload())
                elif path == "/api/settings":
                    self._json(state.settings_payload())
                elif path == "/api/jobs":
                    self._json(state.jobs_payload())
                elif path == "/api/scans":
                    self._json(state.scans_payload())
                elif path.startswith("/api/scans/"):
                    name = unquote(path[len("/api/scans/") :])
                    target = state.scan_path(name)
                    if target is None:
                        self._json({"error": "PDF が見つかりません"}, 404)
                        return
                    size = target.stat().st_size
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(size))
                    self.send_header(
                        "Content-Disposition",
                        "attachment; filename*=UTF-8''" + quote(target.name),
                    )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    with target.open("rb") as stream:
                        while chunk := stream.read(64 * 1024):
                            self.wfile.write(chunk)
                else:
                    self._json({"error": "見つかりません"}, 404)

            def do_POST(self):
                if not self._same_origin():
                    self._json({"error": "異なる Origin からの要求は許可されません"}, 403)
                    return
                if urlsplit(self.path).path != "/api/scan":
                    self._json({"error": "見つかりません"}, 404)
                    return
                try:
                    job = state.request_scan()
                except ScanBusyError as exc:
                    self._json({"error": str(exc)}, 409)
                    return
                self._json(job, 202)

            def do_PUT(self):
                if not self._same_origin():
                    self._json({"error": "異なる Origin からの要求は許可されません"}, 403)
                    return
                if urlsplit(self.path).path != "/api/settings":
                    self._json({"error": "見つかりません"}, 404)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._json({"error": "Content-Length が不正です"}, 400)
                    return
                if length <= 0 or length > MAX_BODY:
                    self._json({"error": "要求サイズが不正です"}, 413)
                    return
                if self.headers.get_content_type() != "application/json":
                    self._json({"error": "application/json が必要です"}, 415)
                    return
                try:
                    changes = json.loads(self.rfile.read(length))
                    result = state.update_settings(changes)
                except (
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    TypeError,
                    ValueError,
                    OverflowError,
                    OSError,
                ) as exc:
                    self._json({"error": str(exc)[:300]}, 400)
                    return
                self._json(result)

        class Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server((self.host, self.port), Handler)
        self.server.allowed_hosts = self.allowed_hosts
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="panelbeater-webui",
            daemon=True,
        )
        self.thread.start()
        self.log(f"Web UI を http://{self.host}:{self.port}/ で待ち受けます")

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None
