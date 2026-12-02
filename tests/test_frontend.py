"""Frontend syntax, Markdown/XSS safety, and live-DOM smoke tests (via Node.js)."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from hub import server as hub_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"

JS_UNIT_AND_SMOKE = r"""
const fs = require("fs");
const assert = require("assert");

const [htmlPath, jsPath, base] = process.argv.slice(2);
const html = fs.readFileSync(htmlPath, "utf8");
const code = fs.readFileSync(jsPath, "utf8");

// Extract all element ids from web/index.html so stub DOM covers every static element.
const ids = Array.from(html.matchAll(/\bid="([^"]+)"/g)).map(m => m[1]);

const els = new Map();
const docListeners = new Map();
const storage = new Map();
const copiedRecords = [];
let lastCreatedTextarea = null;

function makeClassList() {
  const set = new Set();
  return {
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    toggle: (c) => (set.has(c) ? set.delete(c) : set.add(c)),
    contains: (c) => set.has(c),
  };
}

function makeEl(id) {
  const listeners = new Map();
  const attrs = new Map();
  const el = {
    id,
    innerHTML: "",
    textContent: "",
    value: id === "relay-depth-select" ? "4" : "",
    hidden: false,
    disabled: false,
    checked: id === "search-all-channels",
    scrollHeight: 200,
    scrollTop: 0,
    clientHeight: 200,
    offsetWidth: 100,
    options: [{ text: "all" }, { text: "current" }],
    style: {},
    dataset: {},
    children: [],
    classList: makeClassList(),
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    addEventListener: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    dispatchEvent: (ev) => {
      const fns = listeners.get(ev.type) || [];
      return Promise.all(fns.map(fn => fn(ev)));
    },
    appendChild: (child) => { child.parentNode = el; el.children.push(child); return child; },
    removeChild: (child) => { el.children = el.children.filter(c => c !== child); return child; },
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    focus: () => {},
    select: () => { el._selected = true; },
    click: () => {},
    scrollIntoView: () => {},
    setSelectionRange: (a, b) => { el._selRange = [a, b]; },
  };
  return el;
}

for (const id of ids) {
  els.set(id, makeEl(id));
}

const getEl = (id) => {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
};

const document = {
  readyState: "complete",
  activeElement: null,
  documentElement: makeEl("html"),
  body: makeEl("body"),
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => {
    const created = makeEl("created-" + tag);
    if (tag === "textarea") lastCreatedTextarea = created;
    return created;
  },
  execCommand: (cmd) => {
    if (cmd === "copy" && lastCreatedTextarea && lastCreatedTextarea.parentNode === document.body) {
      copiedRecords.push({
        value: lastCreatedTextarea.value,
        selected: Boolean(lastCreatedTextarea._selected),
      });
      return true;
    }
    return false;
  },
  addEventListener: (ev, fn) => {
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  },
};

const windowObj = {
  isSecureContext: false,
  location: { origin: base, hash: "" },
  confirm: () => true,
  addEventListener: () => {},
};
windowObj.window = windowObj;

const localStorageObj = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
};

const liveFetch = (path, opts) => {
  const url = String(path).startsWith("http") ? path : base + path;
  return fetch(url, opts);
};

const until = async (desc, pred) => {
  for (let i = 0; i < 200; i += 1) {
    if (pred()) return;
    await new Promise((r) => setTimeout(r, 25));
  }
  throw new Error("Timed out waiting for: " + desc);
};

(async () => {
  const runner = new Function(
    "window", "document", "localStorage", "navigator", "fetch", "URL", "URLSearchParams", "AbortController",
    code
  );
  runner(
    windowObj, document, localStorageObj, {}, liveFetch, URL, URLSearchParams, AbortController
  );

  const hub = windowObj.__TEAM_HUB__;
  assert(hub && typeof hub.renderMarkdown === "function", "__TEAM_HUB__ helpers must be exposed");

  // 1. Markdown & XSS safety checks
  const xss = hub.renderMarkdown(
    '<script>alert(1)</script>\n<img src=x onerror=alert(2)>\n[click](javascript:alert(3))\n\n```python\nprint("<ok>")\n```\n\n| A | B |\n|---|---|\n| 1 | @yaxin-adb |'
  );
  assert(!xss.includes("<script>"), "raw <script> must be escaped");
  assert(!xss.includes("<img "), "raw <img> must be escaped");
  assert(!xss.includes("javascript:"), "javascript: href must be blocked");
  assert(xss.includes("&lt;script&gt;"), "escaped script present");
  assert(xss.includes('<pre><code>print(&quot;&lt;ok&gt;&quot;)</code></pre>'), "fenced code block rendered safely");
  assert(xss.includes('<table class="md-table">'), "markdown table rendered");
  assert(xss.includes('data-mention="yaxin-adb"'), "@mention pill rendered");

  // 1b. Non-HTTPS HTTP copy fallback (navigator.clipboard undefined -> textarea + execCommand('copy'))
  const fakeBtn = makeEl("copy-btn-sample");
  fakeBtn.textContent = "复制";
  const copyOk = await hub.copyText("hello plain http copy", "已复制", fakeBtn);
  assert.strictEqual(copyOk, true, "execCommand fallback must succeed over plain HTTP");
  assert.strictEqual(copiedRecords.length, 1);
  assert.strictEqual(copiedRecords[0].value, "hello plain http copy");
  assert.strictEqual(copiedRecords[0].selected, true);
  assert.strictEqual(fakeBtn.textContent, "已复制 ✓");
  assert.strictEqual(document.body.children.filter(c => c.id === "created-textarea").length, 0);

  // 2. Slug & bridge command checks
  assert.strictEqual(hub.slugifyChannel(" #Infra-Lab! "), "infra-lab");
  const cmd = hub.buildBridgeCommand({
    hubUrl: "http://10.46.34.250:8000/",
    name: "@Yaxin-ADB",
    project: "/Users/me/My Repo",
    scope: "current",
    channel: "adb",
    dryRun: true,
  });
  assert(cmd.includes("--hub http://10.46.34.250:8000"));
  assert(cmd.includes("--name yaxin-adb"));
  assert(cmd.includes("--project '/Users/me/My Repo'"));
  assert(cmd.includes("--channels adb"));
  assert(cmd.includes("--dry-run"));

  // 3. Live DOM flow against running hub server
  await until("initial #general load", () => getEl("active-channel-title").textContent === "#general");

  // Default #general cannot be deleted
  getEl("channel-settings-btn").onclick();
  assert.strictEqual(getEl("delete-channel-btn").hidden, true);
  getEl("modal-edit-topic").hidden = true;

  // Create channel #adb via form
  getEl("new-channel-btn").onclick();
  assert.strictEqual(getEl("modal-new-channel").hidden, false);
  getEl("new-channel-name").value = "adb";
  getEl("new-channel-topic").value = "Artificial Design Bench";
  await getEl("form-new-channel").onsubmit({ preventDefault: () => {} });
  await until("switched to #adb", () => getEl("active-channel-title").textContent === "#adb");

  // Edit title + topic via channel settings modal (#delete-channel-btn visible for non-default)
  getEl("edit-topic-btn").onclick();
  assert.strictEqual(getEl("delete-channel-btn").hidden, false);
  getEl("edit-channel-name-input").value = "笔触评测";
  getEl("edit-topic-input").value = "BrushArt Eval Sync";
  await getEl("form-edit-topic").onsubmit({ preventDefault: () => {} });
  await until(
    "channel title and topic updated",
    () =>
      getEl("active-channel-title").textContent === "#笔触评测" &&
      getEl("active-channel-topic").textContent === "BrushArt Eval Sync"
  );

  // Register two agents via API and wait for UI agent directory update
  await liveFetch("/api/agents/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      agent_id: "yaxin-adb",
      owner: "Yaxin",
      project_name: "Artificial-Desgin-Bench",
      thread_id: "tid-1",
      thread_title: "BrushArt Benchmark",
      host: "mac",
    }),
  });
  await liveFetch("/api/agents/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      agent_id: "xiaofu",
      owner: "XxFChen",
      project_name: "Artificial-Desgin-Bench",
      thread_id: "tid-2",
      thread_title: "Eval Pipeline",
      host: "mac2",
    }),
  });
  await until("agents rendered in sidebar", () => getEl("agent-list").innerHTML.includes("@yaxin-adb"));
  assert(getEl("agent-list").innerHTML.includes("Artificial-Desgin-Bench"));

  // Send human @mention message with relay depth = 0
  getEl("relay-depth-select").value = "0";
  await getEl("relay-depth-select").dispatchEvent({ type: "change" });
  getEl("sender-name-input").value = "xxf";
  getEl("message-input").value = "@yaxin-adb 当前进度怎样？";
  await getEl("send-btn").onclick();
  await until("human message + queued pill rendered", () =>
    getEl("message-list").innerHTML.includes("当前进度怎样？") &&
    getEl("message-list").innerHTML.includes("排队中")
  );
  assert.strictEqual(getEl("stop-relay-btn").hidden, false, "stop-relay button visible while job queued");

  // Poll job and submit agent reply mentioning @xiaofu (with max_relay_depth=0 -> should NOT auto-dispatch, wait: max_relay_depth=0 skips peer_mentions; test max_relay_depth=1 then depth 2 capped!)
  const pollResp = await liveFetch("/api/agents/poll?agent=yaxin-adb&wait=1").then(r => r.json());
  assert(pollResp.job && pollResp.job.job_id, "job should be queued for yaxin-adb");
  await liveFetch("/api/agents/reply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      job_id: pollResp.job.job_id,
      agent_id: "yaxin-adb",
      status: "done",
      text: "已完成 **18/23** 探针验证。",
    }),
  });
  await until("agent reply rendered in UI", () =>
    getEl("message-list").innerHTML.includes("AGENT · 只读") &&
    getEl("message-list").innerHTML.includes("<strong>18/23</strong>")
  );

  // Test relay depth=2 capped -> continue_relay -> stop_relays
  getEl("relay-depth-select").value = "2";
  await getEl("relay-depth-select").dispatchEvent({ type: "change" });
  getEl("message-input").value = "@yaxin-adb 启动接力测试";
  await getEl("send-btn").onclick();
  const pj1 = await liveFetch("/api/agents/poll?agent=yaxin-adb&wait=1").then(r => r.json());
  await liveFetch("/api/agents/reply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: pj1.job.job_id, agent_id: "yaxin-adb", status: "done", text: "请 @xiaofu 看下" }),
  });
  const pj2 = await liveFetch("/api/agents/poll?agent=xiaofu&wait=1").then(r => r.json());
  await liveFetch("/api/agents/reply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: pj2.job.job_id, agent_id: "xiaofu", status: "done", text: "请 @yaxin-adb 确认" }),
  });
  const pj3 = await liveFetch("/api/agents/poll?agent=yaxin-adb&wait=1").then(r => r.json());
  const repCapped = await liveFetch("/api/agents/reply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: pj3.job.job_id, agent_id: "yaxin-adb", status: "done", text: "请 @xiaofu 最后确认" }),
  }).then(r => r.json());
  await until("capped relay banner rendered", () =>
    getEl("message-list").innerHTML.includes("继续接力 (+2 轮)")
  );

  // Simulate clicking continue-relay button via #message-list click handler
  const fakeContTarget = makeEl("cont-target");
  fakeContTarget.setAttribute("data-continue-relay", String(repCapped.message.id));
  fakeContTarget.closest = (sel) => (sel === "[data-continue-relay]" ? fakeContTarget : null);
  await getEl("message-list").dispatchEvent({ type: "click", target: fakeContTarget });
  await until("stop-relay shown after continue", () => getEl("stop-relay-btn").hidden === false);
  await getEl("stop-relay-btn").onclick();
  await until("cancelled pill shown", () => getEl("message-list").innerHTML.includes("已停止接力"));

  // Unregister xiaofu and delete it directly via sidebar delete button handler
  await liveFetch("/api/agents/unregister", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ agent_id: "xiaofu" }),
  });
  await until("offline delete button rendered", () => getEl("agent-list").innerHTML.includes('data-delete-agent="xiaofu"'));
  const fakeDelAgent = makeEl("del-xiaofu");
  fakeDelAgent.setAttribute("data-delete-agent", "xiaofu");
  fakeDelAgent.closest = (sel) => (sel === "[data-delete-agent]" ? fakeDelAgent : null);
  await getEl("agent-list").dispatchEvent({ type: "click", target: fakeDelAgent });
  await until("xiaofu removed from sidebar", () => !getEl("agent-list").innerHTML.includes("@xiaofu"));

  // Inspect @yaxin-adb and manually update listened channels from ALL -> [#adb] -> ALL
  const fakeInspect = makeEl("inspect-yaxin");
  fakeInspect.setAttribute("data-inspect-agent", "yaxin-adb");
  fakeInspect.closest = (sel) => (sel === "[data-inspect-agent]" ? fakeInspect : null);
  await getEl("agent-list").dispatchEvent({ type: "click", target: fakeInspect });
  await until("inspector modal populated", () => getEl("inspector-title").textContent.includes("@yaxin-adb"));
  assert.strictEqual(getEl("inspector-all-channels").checked, true);
  assert.strictEqual(getEl("inspector-ch-adb").checked, false);

  getEl("inspector-ch-adb").checked = true;
  getEl("inspector-ch-adb").onchange();
  assert.strictEqual(getEl("inspector-all-channels").checked, false);
  assert(getEl("inspector-ch-hint").textContent.includes("#adb"));

  await getEl("inspector-save-channels-btn").onclick();
  await until("yaxin-adb updated to #adb", () => {
    const ag = (hub.getState().agents || []).find((a) => a.agent_id === "yaxin-adb");
    return Boolean(ag && Array.isArray(ag.channels) && ag.channels.length === 1 && ag.channels[0] === "adb");
  });
  assert(getEl("agent-list").innerHTML.includes("#adb"));

  getEl("inspector-all-channels").checked = true;
  getEl("inspector-all-channels").onchange();
  assert.strictEqual(getEl("inspector-ch-adb").checked, false);
  await getEl("inspector-save-channels-btn").onclick();
  await until("yaxin-adb restored to all channels", () => {
    const ag = (hub.getState().agents || []).find((a) => a.agent_id === "yaxin-adb");
    return Boolean(ag && Array.isArray(ag.channels) && ag.channels.length === 0);
  });

  // Search drawer flow
  getEl("open-search-btn").onclick();
  getEl("search-input").value = "探针验证";
  await getEl("search-submit-btn").onclick();
  await until("search results rendered", () => getEl("search-results").innerHTML.includes("18/23"));

  // Connect guide generator
  getEl("open-guide-btn").onclick();
  assert(getEl("guide-cmd-dryrun").textContent.includes("--dry-run"));
  assert(getEl("guide-cmd-live").textContent.includes("scripts/t3_bridge.py"));

  const finalTitle = getEl("active-channel-title").textContent;
  const finalTopic = getEl("active-channel-topic").textContent;
  const finalAgentCount = getEl("agent-count-badge").textContent;

  // Delete custom channel #adb and verify switch back to #general
  await getEl("delete-channel-btn").onclick();
  await until("switched back to #general after delete", () => getEl("active-channel-title").textContent === "#general");

  // Stop background poll loop cleanly before exiting
  const st = hub.getState();
  if (st.pollTimer) clearTimeout(st.pollTimer);
  if (st.pollAbort) st.pollAbort.abort();

  process.stdout.write(JSON.stringify({
    ok: true,
    channel: finalTitle,
    topic: finalTopic,
    agentCount: finalAgentCount,
    afterDelete: getEl("active-channel-title").textContent,
  }));
  process.exit(0);
})().catch(err => {
  console.error(err.stack || String(err));
  process.exit(1);
});
"""


@unittest.skipUnless(shutil.which("node"), "node binary not available")
class FrontendTests(unittest.TestCase):
    def test_app_js_syntax(self) -> None:
        proc = subprocess.run(
            ["node", "--check", str(WEB_DIR / "app.js")],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_markdown_xss_and_live_dom_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            srv = hub_server.create_server(host="127.0.0.1", port=0, data_dir=tdp / "data")
            st_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            st_thread.start()
            try:
                smoke_js = tdp / "smoke.js"
                smoke_js.write_text(JS_UNIT_AND_SMOKE, encoding="utf-8")
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                proc = subprocess.run(
                    ["node", str(smoke_js), str(WEB_DIR / "index.html"), str(WEB_DIR / "app.js"), base],
                    capture_output=True, text=True, check=False, timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                out = json.loads(proc.stdout)
                self.assertTrue(out["ok"])
                self.assertEqual(out["channel"], "#笔触评测")
                self.assertEqual(out["topic"], "BrushArt Eval Sync")
                self.assertEqual(out["agentCount"], "1/1")
                self.assertEqual(out["afterDelete"], "#general")
            finally:
                srv.shutdown()
                srv.server_close()
                st_thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
