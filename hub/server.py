"""Zero-dependency HTTP server for Team Agent Hub.

Usage:
    python3 -m hub.server --host 127.0.0.1 --port 8000
    python3 hub/server.py --host 0.0.0.0 --port 8000 --allow-remote
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import VERSION, store as hub_store  # noqa: E402

MAX_BODY_BYTES = 256 * 1024
LOOPBACK_CLIENTS = ("127.0.0.1", "::1")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


class ApiError(Exception):
    """Error mapped cleanly to a JSON HTTP response."""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.payload = {"ok": False, "error": message, **extra}


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server that permits immediate restart on the same port."""

    allow_reuse_address = True
    daemon_threads = True


def _utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _query_int(
    params: dict[str, list[str]],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError:
        raise ApiError(400, f"query parameter {key!r} must be an integer") from None
    return max(minimum, min(val, maximum))


def _query_optional_int(params: dict[str, list[str]], key: str) -> int | None:
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        raise ApiError(400, f"query parameter {key!r} must be an integer") from None


def _query_float(
    params: dict[str, list[str]],
    key: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
    except ValueError:
        raise ApiError(400, f"query parameter {key!r} must be a number") from None
    return max(minimum, min(val, maximum))


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    data_dir: Path | None = None,
    web_dir: Path | None = None,
    allow_remote: bool = False,
    online_ttl_s: float = hub_store.AGENT_ONLINE_TTL_S,
    lease_timeout_s: float = hub_store.JOB_LEASE_TIMEOUT_S,
) -> ThreadingHTTPServer:
    """Create and configure the Team Agent Hub HTTP server."""
    ddir = Path(data_dir).resolve() if data_dir is not None else (REPO_ROOT / "data")
    wdir = Path(web_dir).resolve() if web_dir is not None else (REPO_ROOT / "web")
    store = hub_store.HubStore(
        ddir,
        online_ttl_s=online_ttl_s,
        lease_timeout_s=lease_timeout_s,
    )
    started_at = _utc_iso()

    class Handler(BaseHTTPRequestHandler):
        def _send_bytes(
            self,
            code: int,
            raw: bytes,
            content_type: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8")

        def _same_origin(self) -> None:
            """Reject browser cross-origin mutating requests."""
            host_hdr = self.headers.get("Host") or ""
            origin = self.headers.get("Origin")
            if origin is None:
                return
            parsed = urlparse(origin)
            if origin == "null" or parsed.netloc.lower() != host_hdr.lower():
                raise ApiError(403, "cross-origin request refused")

        def _check_remote_allowed(self) -> None:
            """Restrict mutating routes to loopback unless ``--allow-remote`` is enabled."""
            if allow_remote:
                return
            hostname = (urlparse("//" + (self.headers.get("Host") or "")).hostname or "").lower()
            client_ip = self.client_address[0]
            if client_ip not in LOOPBACK_CLIENTS or hostname not in LOOPBACK_HOSTS:
                raise ApiError(
                    403,
                    "mutating requests are restricted to loopback unless --allow-remote is set",
                )

        def _json_body(self) -> dict[str, Any]:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise ApiError(415, "Content-Type must be application/json")
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                raise ApiError(400, "invalid Content-Length") from None
            if length <= 0:
                raise ApiError(400, "request body is empty")
            if length > MAX_BODY_BYTES:
                raise ApiError(413, f"request body larger than {MAX_BODY_BYTES // 1024} KB")
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApiError(400, f"request body is not valid JSON: {exc}") from None
            if not isinstance(body, dict):
                raise ApiError(400, "request body must be a JSON object")
            return body

        def _optional_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                raise ApiError(400, "invalid Content-Length") from None
            if length == 0:
                return {}
            return self._json_body()

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, ApiError):
                self._send_json(exc.status, exc.payload)
            elif isinstance(exc, FileExistsError):
                self._send_json(409, {"ok": False, "error": str(exc)})
            elif isinstance(exc, KeyError):
                msg = exc.args[0] if exc.args else str(exc)
                self._send_json(404, {"ok": False, "error": str(msg)})
            elif isinstance(exc, RuntimeError):
                self._send_json(409, {"ok": False, "error": str(exc)})
            elif isinstance(exc, ValueError):
                self._send_json(400, {"ok": False, "error": str(exc)})
            else:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            try:
                if path in STATIC_FILES:
                    fname, ctype = STATIC_FILES[path]
                    target = wdir / fname
                    if not target.is_file():
                        raise ApiError(404, f"static file missing: {fname}")
                    self._send_bytes(200, target.read_bytes(), ctype)
                    return

                if path == "/api/health":
                    snap = store.snapshot(limit=1)
                    online_cnt = sum(1 for a in snap["agents"] if a["online"])
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "version": VERSION,
                            "started_at": started_at,
                            "allow_remote": allow_remote,
                            "channels": len(snap["channels"]),
                            "agents_total": len(snap["agents"]),
                            "agents_online": online_cnt,
                        },
                    )
                    return

                if path == "/api/channels":
                    self._send_json(200, {"ok": True, "channels": store.list_channels()})
                    return

                if path == "/api/state":
                    qs = parse_qs(query, keep_blank_values=False)
                    channel = (qs.get("channel") or [hub_store.DEFAULT_CHANNEL_ID])[0]
                    after = _query_int(qs, "after", 0, minimum=0, maximum=10**9)
                    limit = _query_int(
                        qs, "limit", 200, minimum=1, maximum=hub_store.MAX_HISTORY_PER_CHANNEL
                    )
                    since_rev = _query_optional_int(qs, "since_rev")
                    wait_s = _query_float(
                        qs, "wait", 0.0, minimum=0.0, maximum=hub_store.MAX_UI_WAIT_S
                    )
                    self._send_json(
                        200,
                        store.snapshot(
                            channel_id=channel,
                            after_id=after,
                            limit=limit,
                            since_rev=since_rev,
                            wait_s=wait_s,
                        ),
                    )
                    return

                if path == "/api/search":
                    qs = parse_qs(query, keep_blank_values=False)
                    q = (qs.get("q") or [""])[0]
                    channel = (qs.get("channel") or [None])[0]
                    sender = (qs.get("sender") or [None])[0]
                    limit = _query_int(qs, "limit", 50, minimum=1, maximum=200)
                    self._send_json(
                        200,
                        store.search_messages(
                            q, channel_id=channel, sender=sender, limit=limit
                        ),
                    )
                    return

                if path == "/api/agents/poll":
                    qs = parse_qs(query, keep_blank_values=False)
                    agent_raw = (qs.get("agent") or [None])[0]
                    session_id = (qs.get("session_id") or [""])[0]
                    wait_s = _query_float(
                        qs, "wait", 0.0, minimum=0.0, maximum=hub_store.MAX_POLL_WAIT_S
                    )
                    job = store.poll_job(agent_raw, wait_s=wait_s, session_id=session_id)
                    self._send_json(200, {"ok": True, "job": job})
                    return

                if path.startswith("/api/channels/") and path.endswith("/export"):
                    cid_raw = unquote(path[len("/api/channels/") : -len("/export")])
                    qs = parse_qs(query, keep_blank_values=False)
                    fmt = ((qs.get("format") or ["md"])[0] or "md").strip().lower()
                    exported = store.export_channel(cid_raw, fmt=fmt)
                    if fmt == "json":
                        raw = json.dumps(exported, ensure_ascii=False, indent=2).encode("utf-8")
                        self._send_bytes(
                            200,
                            raw,
                            "application/json; charset=utf-8",
                            extra_headers={
                                "Content-Disposition": f'attachment; filename="{exported["filename"]}"'
                            },
                        )
                    else:
                        raw = exported["content"].encode("utf-8")
                        self._send_bytes(
                            200,
                            raw,
                            "text/markdown; charset=utf-8",
                            extra_headers={
                                "Content-Disposition": f'attachment; filename="{exported["filename"]}"'
                            },
                        )
                    return

                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                self._same_origin()
                self._check_remote_allowed()

                if path.startswith("/api/channels/") and path.endswith("/stop_relays"):
                    cid_raw = unquote(path[len("/api/channels/") : -len("/stop_relays")])
                    if "/" in cid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    body = self._optional_json_body()
                    res = store.stop_channel_relays(
                        cid_raw, stopped_by=body.get("stopped_by", "human")
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/chains/") and path.endswith("/stop"):
                    chain_raw = unquote(path[len("/api/chains/") : -len("/stop")])
                    if "/" in chain_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    body = self._optional_json_body()
                    res = store.stop_chain(
                        chain_raw, stopped_by=body.get("stopped_by", "human")
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/messages/") and path.endswith("/continue_relay"):
                    mid_raw = unquote(path[len("/api/messages/") : -len("/continue_relay")])
                    if "/" in mid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    try:
                        mid = int(mid_raw)
                    except ValueError:
                        raise ApiError(400, f"invalid message_id: {mid_raw!r}") from None
                    body = self._optional_json_body()
                    res = store.continue_relay(
                        mid,
                        extra_hops=body.get("extra_hops", 2),
                        requester=body.get("requester", "human"),
                    )
                    self._send_json(200, res)
                    return

                body = self._json_body()

                if path == "/api/channels":
                    ch = store.create_channel(
                        body.get("name") or body.get("channel_id"),
                        topic=body.get("topic", ""),
                        created_by=body.get("created_by", ""),
                    )
                    self._send_json(201, {"ok": True, "channel": ch})
                    return

                if path.startswith("/api/channels/") and path.endswith("/topic"):
                    cid_raw = unquote(path[len("/api/channels/") : -len("/topic")])
                    ch = store.update_channel_topic(cid_raw, body.get("topic", ""))
                    self._send_json(200, {"ok": True, "channel": ch})
                    return

                if path == "/api/messages/send":
                    res = store.post_human_message(
                        channel_id=body.get("channel_id")
                        or body.get("channel")
                        or hub_store.DEFAULT_CHANNEL_ID,
                        sender=body.get("sender"),
                        text=body.get("text"),
                        targets=body.get("targets"),
                        reply_to=body.get("reply_to"),
                        max_relay_depth=body.get(
                            "max_relay_depth", hub_store.DEFAULT_MAX_RELAY_DEPTH
                        ),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agents/register":
                    agent = store.register_agent(
                        body.get("agent_id") or body.get("agent"),
                        owner=body.get("owner", ""),
                        project_name=body.get("project_name", ""),
                        project_path=body.get("project_path", ""),
                        thread_id=body.get("thread_id", ""),
                        thread_title=body.get("thread_title", ""),
                        model=body.get("model", ""),
                        host=body.get("host", ""),
                        mode=body.get("mode", "readonly"),
                        channels=body.get("channels"),
                        session_id=body.get("session_id", ""),
                    )
                    self._send_json(200, {"ok": True, "agent": agent})
                    return

                if path == "/api/agents/unregister":
                    res = store.unregister_agent(
                        body.get("agent_id") or body.get("agent"),
                        session_id=body.get("session_id", ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agents/remove":
                    res = store.remove_offline_agent(
                        body.get("agent_id") or body.get("agent"),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agents/") and path.endswith("/channels"):
                    aid_raw = unquote(path[len("/api/agents/") : -len("/channels")])
                    if not aid_raw or "/" in aid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    if "channels" not in body:
                        raise ApiError(400, "request body must include 'channels'")
                    agent = store.update_agent_channels(aid_raw, body.get("channels"))
                    self._send_json(200, {"ok": True, "agent": agent})
                    return

                if path == "/api/agents/reply":
                    res = store.submit_agent_reply(
                        job_id=body.get("job_id"),
                        agent_id=body.get("agent_id") or body.get("agent"),
                        status=body.get("status", "done"),
                        text=body.get("text", ""),
                        error=body.get("error", ""),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                self._handle_error(exc)

        def do_PATCH(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                self._same_origin()
                self._check_remote_allowed()
                body = self._json_body()
                if path.startswith("/api/channels/"):
                    cid_raw = unquote(path[len("/api/channels/") :])
                    if "/" in cid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    if "name" not in body and "topic" not in body:
                        raise ApiError(400, "request body must include 'name' or 'topic'")
                    ch = store.update_channel(
                        cid_raw,
                        name=body.get("name"),
                        topic=body.get("topic"),
                    )
                    self._send_json(200, {"ok": True, "channel": ch})
                    return
                if path.startswith("/api/agents/"):
                    aid_raw = unquote(path[len("/api/agents/") :])
                    if not aid_raw or "/" in aid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    if "channels" not in body:
                        raise ApiError(400, "request body must include 'channels'")
                    agent = store.update_agent_channels(aid_raw, body.get("channels"))
                    self._send_json(200, {"ok": True, "agent": agent})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                self._handle_error(exc)

        def do_DELETE(self) -> None:
            path, _, query = self.path.partition("?")
            try:
                self._same_origin()
                self._check_remote_allowed()
                if path.startswith("/api/channels/"):
                    cid_raw = unquote(path[len("/api/channels/") :])
                    if "/" in cid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    res = store.delete_channel(cid_raw)
                    self._send_json(200, res)
                    return
                if path.startswith("/api/agents/"):
                    aid_raw = unquote(path[len("/api/agents/") :])
                    if "/" in aid_raw:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    qs = parse_qs(query, keep_blank_values=False)
                    force_raw = ((qs.get("force") or [""])[0] or "").strip().lower()
                    force = force_raw in ("1", "true", "yes")
                    res = store.remove_offline_agent(aid_raw, force=force)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                self._handle_error(exc)

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[team-hub] {self.address_string()} - {fmt % args}\n")

    return ReusableThreadingHTTPServer((host, port), Handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8000, help="Listen port (default: 8000)")
    ap.add_argument("--data-dir", help="Data persistence directory (default: <repo>/data)")
    ap.add_argument("--web-dir", help="Static frontend directory (default: <repo>/web)")
    ap.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow non-loopback LAN clients to call mutating endpoints (same-origin CSRF stays active)",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ddir = Path(args.data_dir).expanduser().resolve() if args.data_dir else None
    wdir = Path(args.web_dir).expanduser().resolve() if args.web_dir else None
    srv = create_server(
        host=args.host,
        port=args.port,
        data_dir=ddir,
        web_dir=wdir,
        allow_remote=args.allow_remote,
    )
    actual_port = srv.server_address[1]

    def _request_stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_stop)

    print(
        f"Team Agent Hub listening on http://{args.host}:{actual_port}/ "
        f"(allow_remote={args.allow_remote})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nTeam Agent Hub stopped.", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
