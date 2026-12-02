"""HTTP API, concurrency, long-polling, and security tests for hub.server."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from hub import server as hub_server


class _LiveServer:
    def __init__(self, srv: Any) -> None:
        self.srv = srv
        self.port = srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        hdrs = dict(headers or {})
        data = raw_body
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    return resp.status, json.loads(raw), resp_hdrs
                except json.JSONDecodeError:
                    return resp.status, raw, resp_hdrs
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            resp_hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            code = exc.code
            exc.close()
            try:
                return code, json.loads(raw), resp_hdrs
            except json.JSONDecodeError:
                return code, raw, resp_hdrs


@contextmanager
def _run_server(data_dir: Path, *, allow_remote: bool = False) -> Iterator[_LiveServer]:
    srv = hub_server.create_server(
        host="127.0.0.1",
        port=0,
        data_dir=data_dir,
        allow_remote=allow_remote,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield _LiveServer(srv)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)


class HubServerTests(unittest.TestCase):
    def test_static_channels_dispatch_long_poll_search_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with _run_server(Path(td) / "data") as srv:
                st, html, _ = srv.request("GET", "/")
                self.assertEqual(st, 200)
                self.assertIn("Team Agent Hub", html)
                for asset in ("/styles.css", "/app.js"):
                    ast, _, _ = srv.request("GET", asset)
                    self.assertEqual(ast, 200, asset)

                st, health, _ = srv.request("GET", "/api/health")
                self.assertEqual(st, 200)
                self.assertTrue(health["ok"])

                # Create channel, update title + topic, and test channel delete protection.
                st, ch_res, _ = srv.request(
                    "POST",
                    "/api/channels",
                    {"name": "adb", "topic": "BrushArt Bench", "created_by": "yaxin"},
                )
                self.assertEqual(st, 201, ch_res)
                st, top_res, _ = srv.request(
                    "PATCH", "/api/channels/adb", {"name": "笔触评测", "topic": "BrushArt Eval v2"}
                )
                self.assertEqual(st, 200, top_res)
                self.assertEqual(top_res["channel"]["name"], "笔触评测")
                self.assertEqual(top_res["channel"]["topic"], "BrushArt Eval v2")

                # Cannot delete default #general -> 409.
                st, _, _ = srv.request("DELETE", "/api/channels/general")
                self.assertEqual(st, 409)

                # Register agent and start concurrent bridge long-poll + UI since_rev long-poll.
                st, reg, _ = srv.request(
                    "POST",
                    "/api/agents/register",
                    {
                        "agent_id": "yaxin-adb",
                        "owner": "Yaxin",
                        "project_name": "Artificial-Desgin-Bench",
                        "thread_id": "tid-1",
                        "thread_title": "BrushArt Benchmark",
                        "host": "macbook",
                    },
                )
                self.assertEqual(st, 200, reg)
                _, initial_snap, _ = srv.request("GET", "/api/state?channel=adb")
                base_rev = initial_snap["rev"]

                bridge_poll: dict[str, Any] = {}
                ui_poll: dict[str, Any] = {}

                def do_bridge_poll() -> None:
                    bridge_poll["t0"] = time.monotonic()
                    bridge_poll["res"] = srv.request("GET", "/api/agents/poll?agent=yaxin-adb&wait=5")
                    bridge_poll["t1"] = time.monotonic()

                def do_ui_poll() -> None:
                    ui_poll["res"] = srv.request(
                        "GET", f"/api/state?channel=adb&since_rev={base_rev}&wait=5"
                    )

                bt = threading.Thread(target=do_bridge_poll, daemon=True)
                ut = threading.Thread(target=do_ui_poll, daemon=True)
                bt.start()
                ut.start()
                time.sleep(0.08)

                st, sent, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"channel_id": "adb", "sender": "xxf", "text": "@yaxin-adb 探针进度如何？"},
                )
                self.assertEqual(st, 200, sent)
                self.assertEqual(len(sent["jobs"]), 1)

                bt.join(timeout=4.0)
                ut.join(timeout=4.0)
                p_st, p_body, _ = bridge_poll["res"]
                self.assertEqual(p_st, 200, p_body)
                self.assertIsNotNone(p_body["job"])
                self.assertEqual(p_body["job"]["channel_id"], "adb")
                self.assertLess(bridge_poll["t1"] - bridge_poll["t0"], 2.0)

                u_st, u_body, _ = ui_poll["res"]
                self.assertEqual(u_st, 200)
                self.assertGreater(u_body["rev"], base_rev)
                self.assertEqual(len(u_body["messages"]), 1)

                # Agent replies into #adb; reply does not leak to #general.
                st, rep, _ = srv.request(
                    "POST",
                    "/api/agents/reply",
                    {
                        "job_id": p_body["job"]["job_id"],
                        "agent_id": "yaxin-adb",
                        "status": "done",
                        "text": "15/23 个探针已合并。@xxf 请查看。",
                    },
                )
                self.assertEqual(st, 200, rep)
                self.assertEqual(rep["message"]["channel_id"], "adb")

                _, gen_state, _ = srv.request("GET", "/api/state?channel=general")
                self.assertEqual(gen_state["messages"], [])

                # Search & Export.
                st, search_res, _ = srv.request("GET", "/api/search?q=15/23")
                self.assertEqual(st, 200)
                self.assertEqual(len(search_res["results"]), 1)

                st, md_body, md_hdrs = srv.request("GET", "/api/channels/adb/export?format=md")
                self.assertEqual(st, 200)
                self.assertIn("text/markdown", md_hdrs["content-type"])
                self.assertIn("# #笔触评测", md_body)
                self.assertIn("15/23 个探针已合并", md_body)

                # Cannot delete online agent without force -> 409; after unregister -> 200.
                st, _, _ = srv.request("DELETE", "/api/agents/yaxin-adb")
                self.assertEqual(st, 409)
                srv.request("POST", "/api/agents/unregister", {"agent_id": "yaxin-adb"})
                st, _, _ = srv.request("DELETE", "/api/agents/yaxin-adb")
                self.assertEqual(st, 200)

                # Relay HTTP endpoints: bounded relay, continue_relay, stop_relays, force agent delete, delete channel.
                srv.request("POST", "/api/agents/register", {"agent_id": "agent-a", "owner": "A", "thread_id": "t-a"})
                srv.request("POST", "/api/agents/register", {"agent_id": "agent-b", "owner": "B", "thread_id": "t-b"})
                st, ms, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"channel_id": "adb", "sender": "lead", "text": "@agent-a 请看", "max_relay_depth": 0},
                )
                self.assertEqual(st, 200)
                _, p_a, _ = srv.request("GET", "/api/agents/poll?agent=agent-a&wait=1")
                st, rep_a, _ = srv.request(
                    "POST",
                    "/api/agents/reply",
                    {"job_id": p_a["job"]["job_id"], "agent_id": "agent-a", "status": "done", "text": "转问 @agent-b"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(rep_a["relay_jobs"], [])

                st, cont, _ = srv.request(
                    "POST",
                    f"/api/messages/{rep_a['message']['id']}/continue_relay",
                    {"extra_hops": 2, "requester": "lead"},
                )
                self.assertEqual(st, 200, cont)
                self.assertEqual(len(cont["jobs"]), 1)

                st, stop_res, _ = srv.request("POST", "/api/channels/adb/stop_relays", {"stopped_by": "lead"})
                self.assertEqual(st, 200, stop_res)
                self.assertEqual(stop_res["cancelled_jobs"], 1)

                st, fdel, _ = srv.request("DELETE", "/api/agents/agent-a?force=1")
                self.assertEqual(st, 200, fdel)
                st, ch_del, _ = srv.request("DELETE", "/api/channels/adb")
                self.assertEqual(st, 200, ch_del)

    def test_security_csrf_content_type_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with _run_server(Path(td) / "data", allow_remote=False) as srv:
                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"sender": "xxf", "text": "hi"},
                    headers={"Origin": "http://evil.example"},
                )
                self.assertEqual(st, 403)

                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"sender": "xxf", "text": "hi"},
                    headers={"Origin": "null"},
                )
                self.assertEqual(st, 403)

                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"sender": "xxf", "text": "hi"},
                    headers={"Host": "10.46.34.250:8000"},
                )
                self.assertEqual(st, 403)

                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    raw_body=b'{"sender":"x","text":"y"}',
                    headers={"Content-Type": "text/plain"},
                )
                self.assertEqual(st, 415)

                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    raw_body=b"{not json",
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 400)

                st, _, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    raw_body=b"x" * (260 * 1024),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 413)

                st, _, _ = srv.request(
                    "POST",
                    "/api/agents/reply",
                    {"job_id": "missing", "agent_id": "yaxin", "status": "done", "text": "x"},
                )
                self.assertEqual(st, 404)

    def test_agent_channel_update_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with _run_server(Path(td) / "data") as srv:
                srv.request("POST", "/api/channels", {"name": "adb", "topic": "BrushArt"})
                srv.request(
                    "POST",
                    "/api/agents/register",
                    {
                        "agent_id": "yaxin-hub",
                        "owner": "Yaxin",
                        "thread_id": "tid-hub",
                        "channels": ["general"],
                        "session_id": "sess-1",
                    },
                )

                st, _, _ = srv.request("PATCH", "/api/agents/missing", {"channels": ["general"]})
                self.assertEqual(st, 404)

                st, _, _ = srv.request("PATCH", "/api/agents/yaxin-hub", {})
                self.assertEqual(st, 400)

                st, res, _ = srv.request("PATCH", "/api/agents/yaxin-hub", {"channels": ["adb"]})
                self.assertEqual(st, 200, res)
                self.assertEqual(res["agent"]["channels"], ["adb"])
                self.assertTrue(res["agent"]["channels_override"])

                # Heartbeat with original CLI channels must keep ["adb"].
                st, hb, _ = srv.request(
                    "POST",
                    "/api/agents/register",
                    {
                        "agent_id": "yaxin-hub",
                        "owner": "Yaxin",
                        "thread_id": "tid-hub",
                        "channels": ["general"],
                        "session_id": "sess-1",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(hb["agent"]["channels"], ["adb"])

                _, m1, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"channel_id": "general", "sender": "u", "text": "@yaxin-hub ping"},
                )
                self.assertEqual(len(m1["jobs"]), 1)
                self.assertEqual(m1["jobs"][0]["status"], "unsubscribed")

                _, m2, _ = srv.request(
                    "POST",
                    "/api/messages/send",
                    {"channel_id": "adb", "sender": "u", "text": "@yaxin-hub ping"},
                )
                self.assertEqual(len(m2["jobs"]), 1)
                self.assertEqual(m2["jobs"][0]["status"], "queued")

                # POST /api/agents/<id>/channels alias -> reset to all channels []
                st, res_post, _ = srv.request(
                    "POST",
                    "/api/agents/yaxin-hub/channels",
                    {"channels": []},
                )
                self.assertEqual(st, 200, res_post)
                self.assertEqual(res_post["agent"]["channels"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
