"""Unit and end-to-end tests for scripts/t3_bridge.py."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from hub import server as hub_server

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_PATH = REPO_ROOT / "scripts" / "t3_bridge.py"

FAKE_T3_CLI = r"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

log_path = Path(sys.argv[0]).with_name("t3_calls.jsonl")
args = sys.argv[1:]
if args[:2] == ["project", "list"]:
    print(json.dumps([
        {"projectId": "proj-adb", "title": "Artificial-Desgin-Bench", "workspaceRoot": "/tmp/adb"}
    ]))
    sys.exit(0)
if args[:2] == ["thread", "list"]:
    print(json.dumps([
        {"threadId": "tid-1", "projectId": "proj-adb", "title": "BrushArt Benchmark", "status": "idle", "model": "gemini-pro", "updatedAt": "2026-12-02T01:00:00Z"}
    ]))
    sys.exit(0)
if args[:2] == ["thread", "show"]:
    tid = args[-1]
    print(json.dumps({
        "thread": {"threadId": tid, "projectId": "proj-adb", "title": "BrushArt Benchmark", "status": "idle", "model": "gemini-pro"},
        "messages": [{"role": "assistant", "runId": "run-show-1", "text": "shown via fallback"}]
    }))
    sys.exit(0)
if args[:2] == ["thread", "send"]:
    prompt = sys.stdin.read()
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": args, "prompt": prompt}, ensure_ascii=False) + "\n")
    if "TRIGGER_APPROVAL" in prompt:
        sys.exit(2)
    if "RUN_ID_FALLBACK" in prompt:
        print(json.dumps({"runId": "run-show-1"}))
        sys.exit(0)
    print(json.dumps({"reply": "本机只读查询回复：15/23 探针已达标。@xxf 请参阅。"}))
    sys.exit(0)
sys.exit(1)
"""


def _load_bridge() -> Any:
    spec = importlib.util.spec_from_file_location("t3_bridge_mod", BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BridgeTests(unittest.TestCase):
    def test_private_hub_proxy_bypass_naming_and_sqlite_project_discovery(self) -> None:
        bridge = _load_bridge()
        self.assertTrue(bridge.is_private_hub("http://10.46.34.250:8000"))
        self.assertTrue(bridge.is_private_hub("http://127.0.0.1:8000"))
        self.assertTrue(bridge.is_private_hub("http://192.168.1.5:8000"))
        self.assertTrue(bridge.is_private_hub("http://node1.mt:8000"))
        self.assertFalse(bridge.is_private_hub("https://github.com"))

        self.assertEqual(bridge.suggest_agent_name("Yaxin Luo", "Artificial-Desgin-Bench"), "yaxin-luo-artificial-desgin")
        self.assertEqual(bridge.suggest_agent_name("yaxin", "RSI-MoH"), "yaxin-rsi-moh")
        self.assertEqual(bridge.parse_channels_arg("#General, adb, adb"), ["general", "adb"])

        prompt = bridge.build_readonly_prompt(
            "xxf",
            "状态怎样",
            "http://10.46.34.250:8000",
            channel_id="adb",
            project_name="Artificial-Desgin-Bench",
            thread_title="BrushArt",
            reply_context={"sender": "alice", "text": "前文上下文"},
            triggered_by_type="agent",
            relay_depth=1,
            max_relay_depth=3,
            recent_messages=[{"id": 1, "sender": "lead", "text": "前情摘要"}],
            online_agents=[{"agent_id": "xiaofu", "owner": "XxFChen", "project_name": "ADB", "thread_title": "Eval"}],
        )
        self.assertIn("#adb", prompt)
        self.assertIn("Artificial-Desgin-Bench", prompt)
        self.assertIn("前文上下文", prompt)
        self.assertIn("前情摘要", prompt)
        self.assertIn("@xiaofu", prompt)
        self.assertIn("剩余可接力 2 轮", prompt)
        self.assertIn("严禁修改任何文件", prompt)

        # SQLite fallback discovery when `t3 project list` is unavailable.
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ud = tdp / "userdata"
            ud.mkdir()
            db_path = ud / "statev2.sqlite"
            con = sqlite3.connect(db_path)
            con.execute(
                "CREATE TABLE projection_projects ("
                "project_id TEXT, title TEXT, workspace_root TEXT, updated_at TEXT, "
                "deleted_at TEXT, archived_at TEXT, pinned_at TEXT)"
            )
            con.execute(
                "INSERT INTO projection_projects VALUES "
                "('p1', 'TeamHub', '/tmp/team-agent-hub', '2026-12-02T01:00:00Z', NULL, NULL, '2026-12-02'),"
                "('p2', 'Archived', '/tmp/old', '2026-12-01T00:00:00Z', NULL, '2026-12-02', NULL),"
                "('p3', 'Deleted', '/tmp/del', '2026-12-01T00:00:00Z', '2026-12-02', NULL, NULL)"
            )
            con.commit()
            con.close()

            projects = bridge.list_t3_projects(t3_bin=None, t3_base_dir=tdp)
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["title"], "TeamHub")
            self.assertTrue(projects[0]["pinned"])

    def test_dry_run_list_commands_and_full_e2e_roundtrip(self) -> None:
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fake_t3 = tdp / "t3"
            fake_t3.write_text(FAKE_T3_CLI, encoding="utf-8")
            fake_t3.chmod(0o755)
            log_path = tdp / "t3_calls.jsonl"

            self.assertEqual(bridge.extract_reply_text('{"reply": "hello"}'), "hello")
            self.assertEqual(
                bridge.extract_reply_text(
                    '{"runId": "run-show-1"}', t3_bin=str(fake_t3), thread_id="tid-1"
                ),
                "shown via fallback",
            )
            self.assertEqual(bridge.extract_reply_text("plain text answer"), "plain text answer")

            srv = hub_server.create_server(host="127.0.0.1", port=0, data_dir=tdp / "data")
            st_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            st_thread.start()
            try:
                hub_url = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = bridge.make_opener(hub_url)

                # --list-projects & --list-threads
                lp = subprocess.run(
                    [sys.executable, str(BRIDGE_PATH), "--t3-bin", str(fake_t3), "--list-projects"],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                self.assertEqual(lp.returncode, 0, lp.stderr)
                self.assertIn("Artificial-Desgin-Bench", lp.stdout)

                lt = subprocess.run(
                    [sys.executable, str(BRIDGE_PATH), "--t3-bin", str(fake_t3), "--project", "proj-adb", "--list-threads"],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                self.assertEqual(lt.returncode, 0, lt.stderr)
                self.assertIn("tid-1", lt.stdout)

                # --dry-run must succeed without registering or calling `t3 thread send`.
                dry = subprocess.run(
                    [
                        sys.executable, str(BRIDGE_PATH),
                        "--hub", hub_url, "--name", "yaxin-adb",
                        "--project", "proj-adb", "--thread", "tid-1",
                        "--channels", "adb", "--t3-bin", str(fake_t3), "--dry-run",
                    ],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                self.assertEqual(dry.returncode, 0, dry.stderr)
                self.assertIn("BrushArt Benchmark", dry.stdout)
                self.assertIn("严禁修改任何文件", dry.stdout)
                self.assertFalse(log_path.exists())
                state0 = bridge.http_json(opener, "GET", f"{hub_url}/api/state")
                self.assertEqual(state0["agents"], [])

                # Create #adb channel and start BridgeClient round-trip.
                bridge.http_json(opener, "POST", f"{hub_url}/api/channels", {"name": "adb", "topic": "ADB"})

                client = bridge.BridgeClient(
                    hub_url=hub_url,
                    agent_id="yaxin-adb",
                    owner="Yaxin",
                    project_name="Artificial-Desgin-Bench",
                    project_path="/tmp/adb",
                    thread_id="tid-1",
                    thread_title="BrushArt Benchmark",
                    channels=["adb"],
                    t3_bin=str(fake_t3),
                    poll_seconds=1.0,
                    reply_timeout=10.0,
                    heartbeat_interval_s=5.0,
                )
                bt = threading.Thread(target=client.run_forever, daemon=True)
                bt.start()
                try:
                    cur: dict[str, Any] = {}
                    for _ in range(50):
                        cur = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=adb")
                        if cur["agents"] and cur["agents"][0]["online"]:
                            break
                        time.sleep(0.05)
                    self.assertTrue(cur["agents"] and cur["agents"][0]["online"])

                    seed = bridge.http_json(
                        opener,
                        "POST",
                        f"{hub_url}/api/messages/send",
                        {"channel_id": "adb", "sender": "alice", "text": "前文上下文背景"},
                    )
                    bridge.http_json(
                        opener,
                        "POST",
                        f"{hub_url}/api/messages/send",
                        {
                            "channel_id": "adb",
                            "sender": "xxf",
                            "text": "@yaxin-adb 汇报最新进展",
                            "reply_to": seed["message"]["id"],
                        },
                    )
                    for _ in range(80):
                        cur = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=adb")
                        if len(cur["messages"]) >= 3:
                            break
                        time.sleep(0.05)
                    self.assertEqual(len(cur["messages"]), 3, cur)
                    self.assertEqual(cur["messages"][2]["sender_type"], "agent")
                    self.assertIn("15/23 探针已达标", cur["messages"][2]["text"])
                    self.assertEqual(len(cur["jobs"]), 1, "agent @mention must never enqueue new jobs")

                    calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
                    self.assertIn("严禁修改任何文件", calls[0]["prompt"])
                    self.assertIn("前文上下文背景", calls[0]["prompt"])
                    self.assertIn("#adb", calls[0]["prompt"])

                    bridge.http_json(
                        opener,
                        "POST",
                        f"{hub_url}/api/messages/send",
                        {"channel_id": "adb", "sender": "xxf", "text": "@yaxin-adb TRIGGER_APPROVAL"},
                    )
                    for _ in range(80):
                        cur = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=adb")
                        if len(cur["messages"]) >= 5:
                            break
                        time.sleep(0.05)
                    self.assertEqual(cur["jobs"][-1]["status"], "needs_approval")
                    self.assertIn("审批", cur["messages"][-1]["text"])
                finally:
                    client.stop_event.set()
                    bt.join(timeout=5.0)

                _, final_state = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=adb") if False else (0, bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=adb"))
                self.assertFalse(final_state["agents"][0]["online"])

                # 2-agent bounded relay loop (agent-a <-> agent-b with max_relay_depth=2).
                relay_t3 = tdp / "t3_relay"
                relay_t3.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    "args = sys.argv[1:]\n"
                    "if args[:2] == ['thread', 'send']:\n"
                    "    p = sys.stdin.read()\n"
                    "    if '当前绑定会话：Thread A' in p:\n"
                    "        print(json.dumps({'reply': 'A收到，请 @agent-b 补充'}))\n"
                    "    else:\n"
                    "        print(json.dumps({'reply': 'B收到，请 @agent-a 复核'}))\n"
                    "    sys.exit(0)\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                relay_t3.chmod(0o755)
                bridge.http_json(opener, "POST", f"{hub_url}/api/channels", {"name": "relay", "topic": "Relay"})
                ca = bridge.BridgeClient(
                    hub_url=hub_url, agent_id="agent-a", owner="A",
                    thread_id="ta", thread_title="Thread A", channels=["relay"],
                    t3_bin=str(relay_t3), poll_seconds=1.0, reply_timeout=10.0, heartbeat_interval_s=5.0,
                )
                cb = bridge.BridgeClient(
                    hub_url=hub_url, agent_id="agent-b", owner="B",
                    thread_id="tb", thread_title="Thread B", channels=["relay"],
                    t3_bin=str(relay_t3), poll_seconds=1.0, reply_timeout=10.0, heartbeat_interval_s=5.0,
                )
                ta = threading.Thread(target=ca.run_forever, daemon=True)
                tb = threading.Thread(target=cb.run_forever, daemon=True)
                ta.start()
                tb.start()
                try:
                    for _ in range(50):
                        rs = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=relay")
                        if sum(1 for a in rs["agents"] if a["online"] and a["agent_id"] in ("agent-a", "agent-b")) == 2:
                            break
                        time.sleep(0.05)
                    bridge.http_json(
                        opener, "POST", f"{hub_url}/api/messages/send",
                        {"channel_id": "relay", "sender": "human", "text": "@agent-a 开始对齐", "max_relay_depth": 2},
                    )
                    # Expect 1 human + 3 agent replies (depth 0 -> 1 -> 2 -> capped).
                    for _ in range(100):
                        rs = bridge.http_json(opener, "GET", f"{hub_url}/api/state?channel=relay")
                        if len(rs["messages"]) >= 4 and rs["messages"][-1].get("relay_capped"):
                            break
                        time.sleep(0.05)
                    self.assertEqual(len(rs["messages"]), 4, rs)
                    self.assertTrue(rs["messages"][-1]["relay_capped"])
                    self.assertEqual(rs["messages"][-1]["relay_depth"], 2)
                finally:
                    ca.stop_event.set()
                    cb.stop_event.set()
                    ta.join(timeout=5.0)
                    tb.join(timeout=5.0)
            finally:
                srv.shutdown()
                srv.server_close()
                st_thread.join(timeout=3.0)

    def test_register_syncs_server_channel_override(self) -> None:
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            srv = hub_server.create_server(host="127.0.0.1", port=0, data_dir=tdp / "data")
            st_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            st_thread.start()
            try:
                hub_url = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = bridge.make_opener(hub_url)
                bridge.http_json(opener, "POST", f"{hub_url}/api/channels", {"name": "infra", "topic": "Infra"})

                client = bridge.BridgeClient(
                    hub_url=hub_url,
                    agent_id="sync-agent",
                    owner="Yaxin",
                    thread_id="tid-sync",
                    thread_title="Sync Test",
                    channels=["general"],
                    t3_bin="t3",
                )
                reg1 = client.register()
                self.assertEqual(reg1["agent"]["channels"], ["general"])
                self.assertEqual(client.channels, ["general"])

                bridge.http_json(opener, "PATCH", f"{hub_url}/api/agents/sync-agent", {"channels": ["infra"]})
                reg2 = client.register()
                self.assertEqual(reg2["agent"]["channels"], ["infra"])
                self.assertEqual(client.channels, ["infra"])

                bridge.http_json(opener, "PATCH", f"{hub_url}/api/agents/sync-agent", {"channels": []})
                reg3 = client.register()
                self.assertEqual(reg3["agent"]["channels"], [])
                self.assertEqual(client.channels, [])
            finally:
                srv.shutdown()
                srv.server_close()
                st_thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
