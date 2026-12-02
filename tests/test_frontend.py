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

function makeClassList(el) {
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
    value: "",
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
      fns.forEach(fn => fn(ev));
    },
    appendChild: (child) => { child.parentNode = el; el.children.push(child); return child; },
    removeChild: (child) => { el.children = el.children.filter(c => c !== child); return child; },
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    focus: () => {},
    click: () => {},
    scrollIntoView: () => {},
    setSelectionRange: () => {},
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
  documentElement: makeEl("html"),
  body: makeEl("body"),
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("created-" + tag),
  addEventListener: (ev, fn) => {
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  },
};

const windowObj = {
  location: { origin: base, hash: "" },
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

  // Create channel #adb via form
  getEl("new-channel-btn").onclick();
  assert.strictEqual(getEl("modal-new-channel").hidden, false);
  getEl("new-channel-name").value = "adb";
  getEl("new-channel-topic").value = "Artificial Design Bench";
  await getEl("form-new-channel").onsubmit({ preventDefault: () => {} });
  await until("switched to #adb", () => getEl("active-channel-title").textContent === "#adb");

  // Edit topic via modal
  getEl("edit-topic-btn").onclick();
  getEl("edit-topic-input").value = "BrushArt Eval Sync";
  await getEl("form-edit-topic").onsubmit({ preventDefault: () => {} });
  await until("topic updated", () => getEl("active-channel-topic").textContent === "BrushArt Eval Sync");

  // Register an agent via API and wait for UI agent directory update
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
  await until("agent rendered in sidebar", () => getEl("agent-list").innerHTML.includes("@yaxin-adb"));
  assert(getEl("agent-list").innerHTML.includes("Artificial-Desgin-Bench"));

  // Send human @mention message from UI
  getEl("sender-name-input").value = "xxf";
  getEl("message-input").value = "@yaxin-adb 当前进度怎样？";
  await getEl("send-btn").onclick();
  await until("human message + queued pill rendered", () =>
    getEl("message-list").innerHTML.includes("当前进度怎样？") &&
    getEl("message-list").innerHTML.includes("排队中")
  );

  // Poll job and submit agent reply via API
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

  // Search drawer flow
  getEl("open-search-btn").onclick();
  getEl("search-input").value = "探针验证";
  await getEl("search-submit-btn").onclick();
  await until("search results rendered", () => getEl("search-results").innerHTML.includes("18/23"));

  // Connect guide generator
  getEl("open-guide-btn").onclick();
  assert(getEl("guide-cmd-dryrun").textContent.includes("--dry-run"));
  assert(getEl("guide-cmd-live").textContent.includes("scripts/t3_bridge.py"));

  // Stop background poll loop cleanly before exiting
  const st = hub.getState();
  if (st.pollTimer) clearTimeout(st.pollTimer);
  if (st.pollAbort) st.pollAbort.abort();

  process.stdout.write(JSON.stringify({
    ok: true,
    channel: getEl("active-channel-title").textContent,
    topic: getEl("active-channel-topic").textContent,
    agentCount: getEl("agent-count-badge").textContent,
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
                self.assertEqual(out["channel"], "#adb")
                self.assertEqual(out["topic"], "BrushArt Eval Sync")
                self.assertEqual(out["agentCount"], "1/1")
            finally:
                srv.shutdown()
                srv.server_close()
                st_thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
