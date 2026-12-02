"""Thread-safe multi-channel human-to-agent consultation store.

Design & security guarantees:
- Only human messages (``sender_type="human"``) can enqueue dispatch jobs for mentioned agents.
- Agent replies (``sender_type="agent"``) are always leaf messages with ``mentions=[]`` and never
  trigger downstream agent dispatches (preventing agent-to-agent loops and token runaway).
- Channel metadata and agent directory persist via atomic tmp+os.replace JSON writes;
  channel messages persist append-only in ``channels/<channel_id>/messages.jsonl`` so the store
  remains stable on DolphinFS / BeeGFS FUSE without SQLite file locking issues.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

AGENT_ID_PAT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CHANNEL_ID_PAT = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MENTION_PAT = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_-]{0,31})")

DEFAULT_CHANNEL_ID = "general"
DEFAULT_CHANNEL_TOPIC = "团队跨项目 AI Agent 协作大厅 · @某个agent 进行只读上下文咨询"

AGENT_ONLINE_TTL_S = 30.0
JOB_LEASE_TIMEOUT_S = 360.0
MAX_POLL_WAIT_S = 25.0
MAX_UI_WAIT_S = 15.0
MAX_MESSAGE_CHARS = 16000
MAX_SENDER_CHARS = 60
MAX_TOPIC_CHARS = 240
MAX_HISTORY_PER_CHANNEL = 1000
MAX_JOBS = 1000
VALID_REPLY_STATUSES = ("done", "needs_approval", "failed")


def _utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_single_line(value: Any, max_len: int) -> str:
    return " ".join(str(value or "").split())[:max_len]


def normalize_agent_id(raw: Any) -> str:
    """Validate and canonicalize an agent handle (leading ``@`` optional, lowercase)."""
    if not isinstance(raw, str):
        raise ValueError("agent_id must be a string")
    cleaned = raw.strip().lstrip("@").lower()
    if not AGENT_ID_PAT.fullmatch(cleaned):
        raise ValueError(
            f"invalid agent_id {raw!r}; use 1-32 lowercase letters, digits, '-' or '_'"
        )
    return cleaned


def normalize_channel_id(raw: Any) -> str:
    """Validate and canonicalize a channel slug (leading ``#`` optional, lowercase)."""
    if not isinstance(raw, str):
        raise ValueError("channel_id must be a string")
    cleaned = raw.strip().lstrip("#").lower()
    if not CHANNEL_ID_PAT.fullmatch(cleaned):
        raise ValueError(
            f"invalid channel_id {raw!r}; use 1-32 lowercase letters, digits, or '-'"
        )
    return cleaned


def normalize_channels_list(raw: Any) -> list[str]:
    """Normalize an agent's subscribed channel list (empty list = all channels)."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("channels must be a list of channel ids")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        cid = normalize_channel_id(item)
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def extract_mentions(text: str, extra_targets: list[str] | None = None) -> list[str]:
    """Return deduplicated valid agent handles mentioned in ``text`` and ``extra_targets``."""
    out: list[str] = []
    seen: set[str] = set()
    for match in MENTION_PAT.findall(text or ""):
        aid = match.lower()
        if AGENT_ID_PAT.fullmatch(aid) and aid not in seen:
            seen.add(aid)
            out.append(aid)
    if extra_targets is not None:
        if not isinstance(extra_targets, list):
            raise ValueError("targets must be a list of agent ids")
        for raw in extra_targets:
            aid = normalize_agent_id(raw)
            if aid not in seen:
                seen.add(aid)
                out.append(aid)
    return out


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_jsonl_file(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in content.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _build_reply_preview(msg: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": msg["id"],
        "sender": msg["sender"],
        "sender_type": msg["sender_type"],
        "excerpt": _clean_single_line(msg.get("text") or "", 120),
    }


def _public_channel(rec: dict[str, Any], stats: dict[str, Any] | None) -> dict[str, Any]:
    st = stats or {}
    return {
        "channel_id": rec["channel_id"],
        "name": rec.get("name") or rec["channel_id"],
        "topic": rec.get("topic") or "",
        "is_default": bool(rec.get("is_default")),
        "created_by": rec.get("created_by") or "",
        "created_at": rec.get("created_at") or "",
        "updated_at": rec.get("updated_at") or rec.get("created_at") or "",
        "message_count": int(st.get("message_count") or 0),
        "latest_message_id": int(st.get("latest_message_id") or 0),
        "latest_message_ts": st.get("latest_message_ts") or "",
    }


def _public_agent(
    rec: dict[str, Any],
    now: float,
    online_ttl_s: float,
    *,
    thinking_jobs: list[dict[str, Any]] | None = None,
    queued_count: int = 0,
) -> dict[str, Any]:
    last_mono = float(rec.get("last_seen_mono") or 0.0)
    online = bool(last_mono > 0.0 and (now - last_mono) <= online_ttl_s)
    t_jobs = thinking_jobs or []
    return {
        "agent_id": rec["agent_id"],
        "owner": rec.get("owner") or rec["agent_id"],
        "project_name": rec.get("project_name") or "",
        "project_path": rec.get("project_path") or "",
        "thread_id": rec.get("thread_id") or "",
        "thread_title": rec.get("thread_title") or "",
        "model": rec.get("model") or "",
        "host": rec.get("host") or "",
        "mode": rec.get("mode") or "readonly",
        "channels": list(rec.get("channels") or []),
        "online": online,
        "busy": bool(online and len(t_jobs) > 0),
        "thinking_count": len(t_jobs),
        "queued_count": int(queued_count),
        "active_channel": t_jobs[0]["channel_id"] if t_jobs else "",
        "registered_at": rec.get("registered_at") or "",
        "last_seen_at": rec.get("last_seen_at") or "",
    }


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "channel_id": job["channel_id"],
        "channel_name": job.get("channel_name") or job["channel_id"],
        "message_id": job["message_id"],
        "target_agent": job["target_agent"],
        "sender": job["sender"],
        "text": job["text"],
        "reply_context": dict(job["reply_context"]) if isinstance(job.get("reply_context"), dict) else None,
        "status": job["status"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "reply_message_id": job.get("reply_message_id"),
        "error": job.get("error") or "",
    }


class HubStore:
    """Thread-safe persistence, channel directory, and dispatch queue for Team Agent Hub."""

    def __init__(
        self,
        data_dir: Path,
        online_ttl_s: float = AGENT_ONLINE_TTL_S,
        lease_timeout_s: float = JOB_LEASE_TIMEOUT_S,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.channels_path = self.data_dir / "channels.json"
        self.agents_path = self.data_dir / "agents.json"
        self.channels_dir = self.data_dir / "channels"
        self.online_ttl_s = max(0.01, float(online_ttl_s))
        self.lease_timeout_s = max(0.01, float(lease_timeout_s))

        self._cond = threading.Condition(threading.Lock())
        self._rev = 1
        self._channels: dict[str, dict[str, Any]] = {}
        self._channel_stats: dict[str, dict[str, Any]] = {}
        self._messages_by_channel: dict[str, list[dict[str, Any]]] = {}
        self._agents: dict[str, dict[str, Any]] = {}
        self._jobs: list[dict[str, Any]] = []
        self._jobs_by_id: dict[str, dict[str, Any]] = {}
        self._next_msg_id = 1
        self._load_persisted()

    def _bump_locked(self) -> None:
        self._rev += 1
        self._cond.notify_all()

    def _channel_messages_path(self, channel_id: str) -> Path:
        return self.channels_dir / channel_id / "messages.jsonl"

    def _load_persisted(self) -> None:
        if self.channels_path.is_file():
            try:
                raw = json.loads(self.channels_path.read_text(encoding="utf-8"))
                rows = raw if isinstance(raw, list) else raw.get("channels", []) if isinstance(raw, dict) else []
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    try:
                        cid = normalize_channel_id(item.get("channel_id") or item.get("id") or item.get("name"))
                    except ValueError:
                        continue
                    ts = str(item.get("created_at") or _utc_iso())
                    self._channels[cid] = {
                        "channel_id": cid,
                        "name": _clean_single_line(item.get("name") or cid, 32) or cid,
                        "topic": _clean_single_line(item.get("topic"), MAX_TOPIC_CHARS),
                        "is_default": bool(item.get("is_default") or cid == DEFAULT_CHANNEL_ID),
                        "created_by": _clean_single_line(item.get("created_by") or "system", MAX_SENDER_CHARS),
                        "created_at": ts,
                        "updated_at": str(item.get("updated_at") or ts),
                    }
            except Exception:
                self._channels = {}

        if DEFAULT_CHANNEL_ID not in self._channels:
            now_ts = _utc_iso()
            self._channels[DEFAULT_CHANNEL_ID] = {
                "channel_id": DEFAULT_CHANNEL_ID,
                "name": DEFAULT_CHANNEL_ID,
                "topic": DEFAULT_CHANNEL_TOPIC,
                "is_default": True,
                "created_by": "system",
                "created_at": now_ts,
                "updated_at": now_ts,
            }
            self._save_channels_locked()

        max_id = 0
        for cid in list(self._channels.keys()):
            msgs = _read_jsonl_file(self._channel_messages_path(cid))
            latest_id = 0
            latest_ts = ""
            for m in msgs:
                m.setdefault("channel_id", cid)
                mid = m.get("id")
                if isinstance(mid, int):
                    if mid > max_id:
                        max_id = mid
                    if mid >= latest_id:
                        latest_id = mid
                        latest_ts = str(m.get("ts") or "")
            self._messages_by_channel[cid] = msgs[-MAX_HISTORY_PER_CHANNEL:]
            self._channel_stats[cid] = {
                "message_count": len(msgs),
                "latest_message_id": latest_id,
                "latest_message_ts": latest_ts,
            }
        self._next_msg_id = max_id + 1

        if self.agents_path.is_file():
            try:
                raw = json.loads(self.agents_path.read_text(encoding="utf-8"))
                rows = raw if isinstance(raw, list) else raw.get("agents", []) if isinstance(raw, dict) else []
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    try:
                        aid = normalize_agent_id(item.get("agent_id"))
                    except ValueError:
                        continue
                    try:
                        channels = normalize_channels_list(item.get("channels"))
                    except ValueError:
                        channels = []
                    self._agents[aid] = {
                        "agent_id": aid,
                        "owner": _clean_single_line(item.get("owner") or aid, MAX_SENDER_CHARS),
                        "project_name": _clean_single_line(item.get("project_name"), 120),
                        "project_path": _clean_single_line(item.get("project_path"), 300),
                        "thread_id": _clean_single_line(item.get("thread_id"), 128),
                        "thread_title": _clean_single_line(item.get("thread_title"), 160),
                        "model": _clean_single_line(item.get("model"), 100),
                        "host": _clean_single_line(item.get("host"), 120),
                        "mode": _clean_single_line(item.get("mode") or "readonly", 32) or "readonly",
                        "channels": channels,
                        "session_id": "",
                        "registered_at": str(item.get("registered_at") or ""),
                        "last_seen_at": str(item.get("last_seen_at") or ""),
                        "last_seen_mono": 0.0,  # bridges must reconnect after server restart
                    }
            except Exception:
                self._agents = {}

    def _save_channels_locked(self) -> None:
        payload = [
            {
                "channel_id": rec["channel_id"],
                "name": rec["name"],
                "topic": rec["topic"],
                "is_default": rec["is_default"],
                "created_by": rec["created_by"],
                "created_at": rec["created_at"],
                "updated_at": rec["updated_at"],
            }
            for rec in sorted(
                self._channels.values(),
                key=lambda c: (0 if c["channel_id"] == DEFAULT_CHANNEL_ID else 1, c["channel_id"]),
            )
        ]
        _atomic_write_json(self.channels_path, payload)

    def _save_agents_locked(self) -> None:
        payload = [
            {
                "agent_id": rec["agent_id"],
                "owner": rec["owner"],
                "project_name": rec["project_name"],
                "project_path": rec["project_path"],
                "thread_id": rec["thread_id"],
                "thread_title": rec["thread_title"],
                "model": rec["model"],
                "host": rec["host"],
                "mode": rec["mode"],
                "channels": rec["channels"],
                "registered_at": rec["registered_at"],
                "last_seen_at": rec["last_seen_at"],
            }
            for rec in sorted(self._agents.values(), key=lambda r: r["agent_id"])
        ]
        _atomic_write_json(self.agents_path, payload)

    def _append_message_locked(self, cid: str, msg: dict[str, Any]) -> None:
        path = self._channel_messages_path(cid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
        bucket = self._messages_by_channel.setdefault(cid, [])
        bucket.append(msg)
        if len(bucket) > MAX_HISTORY_PER_CHANNEL:
            self._messages_by_channel[cid] = bucket[-MAX_HISTORY_PER_CHANNEL:]
        st = self._channel_stats.setdefault(
            cid, {"message_count": 0, "latest_message_id": 0, "latest_message_ts": ""}
        )
        st["message_count"] = int(st.get("message_count") or 0) + 1
        st["latest_message_id"] = int(msg["id"])
        st["latest_message_ts"] = str(msg.get("ts") or "")

    def _prune_jobs_locked(self) -> None:
        if len(self._jobs) <= MAX_JOBS:
            return
        active = [j for j in self._jobs if j["status"] in ("queued", "thinking")]
        settled = [j for j in self._jobs if j["status"] not in ("queued", "thinking")]
        keep_settled = max(0, MAX_JOBS - len(active))
        kept = settled[-keep_settled:] if keep_settled else []
        kept_ids = {j["job_id"] for j in active} | {j["job_id"] for j in kept}
        self._jobs = [j for j in self._jobs if j["job_id"] in kept_ids]
        self._jobs_by_id = {j["job_id"]: j for j in self._jobs}

    def _expire_stale_jobs_locked(self, now: float) -> bool:
        changed = False
        ts = _utc_iso()
        for job in self._jobs:
            if job["status"] == "thinking":
                claimed = float(job.get("claimed_at_mono") or 0.0)
                if claimed > 0.0 and (now - claimed) > self.lease_timeout_s:
                    job["status"] = "failed"
                    job["updated_at"] = ts
                    job["error"] = (
                        f"响应租约超时（>{int(self.lease_timeout_s)}s），"
                        "请检查本机 T3 桥接脚本状态或重新 @ 提问"
                    )
                    changed = True
        return changed

    def _is_agent_online_locked(self, rec: dict[str, Any], now: float) -> bool:
        last_mono = float(rec.get("last_seen_mono") or 0.0)
        return bool(last_mono > 0.0 and (now - last_mono) <= self.online_ttl_s)

    def _agent_job_stats_locked(self) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        thinking_by_agent: dict[str, list[dict[str, Any]]] = {}
        queued_by_agent: dict[str, int] = {}
        for job in self._jobs:
            aid = job["target_agent"]
            if job["status"] == "thinking":
                thinking_by_agent.setdefault(aid, []).append(job)
            elif job["status"] == "queued":
                queued_by_agent[aid] = queued_by_agent.get(aid, 0) + 1
        return thinking_by_agent, queued_by_agent

    def _sorted_channels_locked(self) -> list[dict[str, Any]]:
        return [
            _public_channel(rec, self._channel_stats.get(rec["channel_id"]))
            for rec in sorted(
                self._channels.values(),
                key=lambda c: (0 if c["channel_id"] == DEFAULT_CHANNEL_ID else 1, c["channel_id"]),
            )
        ]

    # ------------------------------------------------------------------
    # Channels API
    # ------------------------------------------------------------------

    def list_channels(self) -> list[dict[str, Any]]:
        with self._cond:
            return self._sorted_channels_locked()

    def create_channel(
        self,
        name: Any,
        *,
        topic: Any = "",
        created_by: Any = "",
    ) -> dict[str, Any]:
        cid = normalize_channel_id(name)
        clean_topic = _clean_single_line(topic, MAX_TOPIC_CHARS)
        clean_creator = _clean_single_line(created_by or "teammate", MAX_SENDER_CHARS) or "teammate"
        now_ts = _utc_iso()

        with self._cond:
            if cid in self._channels:
                raise FileExistsError(f"频道 #{cid} 已存在")
            rec = {
                "channel_id": cid,
                "name": cid,
                "topic": clean_topic,
                "is_default": cid == DEFAULT_CHANNEL_ID,
                "created_by": clean_creator,
                "created_at": now_ts,
                "updated_at": now_ts,
            }
            self._channels[cid] = rec
            self._messages_by_channel.setdefault(cid, [])
            self._channel_stats.setdefault(
                cid, {"message_count": 0, "latest_message_id": 0, "latest_message_ts": ""}
            )
            self._channel_messages_path(cid).parent.mkdir(parents=True, exist_ok=True)
            self._save_channels_locked()
            self._bump_locked()
            return _public_channel(rec, self._channel_stats[cid])

    def update_channel_topic(self, channel_id: Any, topic: Any) -> dict[str, Any]:
        cid = normalize_channel_id(channel_id)
        if topic is not None and not isinstance(topic, str):
            raise ValueError("topic must be a string")
        clean_topic = _clean_single_line(topic or "", MAX_TOPIC_CHARS)
        now_ts = _utc_iso()

        with self._cond:
            rec = self._channels.get(cid)
            if rec is None:
                raise KeyError(f"频道 #{cid} 不存在")
            rec["topic"] = clean_topic
            rec["updated_at"] = now_ts
            self._save_channels_locked()
            self._bump_locked()
            return _public_channel(rec, self._channel_stats.get(cid))

    # ------------------------------------------------------------------
    # Agents API
    # ------------------------------------------------------------------

    def register_agent(
        self,
        agent_id: Any,
        *,
        owner: Any = "",
        project_name: Any = "",
        project_path: Any = "",
        thread_id: Any = "",
        thread_title: Any = "",
        model: Any = "",
        host: Any = "",
        mode: Any = "readonly",
        channels: Any = None,
        session_id: Any = "",
    ) -> dict[str, Any]:
        """Register or refresh an online local T3 bridge agent handle."""
        aid = normalize_agent_id(agent_id)
        clean_channels = normalize_channels_list(channels)
        now = time.monotonic()
        ts = _utc_iso()
        clean_mode = _clean_single_line(mode or "readonly", 32)
        if clean_mode not in ("readonly", "custom"):
            clean_mode = "readonly"

        with self._cond:
            prev = self._agents.get(aid) or {}
            rec = {
                "agent_id": aid,
                "owner": _clean_single_line(owner, MAX_SENDER_CHARS) or prev.get("owner") or aid,
                "project_name": _clean_single_line(project_name, 120),
                "project_path": _clean_single_line(project_path, 300),
                "thread_id": _clean_single_line(thread_id, 128),
                "thread_title": _clean_single_line(thread_title, 160),
                "model": _clean_single_line(model, 100),
                "host": _clean_single_line(host, 120),
                "mode": clean_mode,
                "channels": clean_channels,
                "session_id": _clean_single_line(session_id, 64),
                "registered_at": prev.get("registered_at") or ts,
                "last_seen_at": ts,
                "last_seen_mono": now,
            }
            self._agents[aid] = rec
            self._save_agents_locked()
            thinking_map, queued_map = self._agent_job_stats_locked()
            self._bump_locked()
            return _public_agent(
                rec,
                now,
                self.online_ttl_s,
                thinking_jobs=thinking_map.get(aid),
                queued_count=queued_map.get(aid, 0),
            )

    def unregister_agent(self, agent_id: Any, *, session_id: Any = "") -> dict[str, Any]:
        """Mark an agent offline immediately and fail pending queued/thinking jobs."""
        aid = normalize_agent_id(agent_id)
        clean_sid = _clean_single_line(session_id, 64)
        ts = _utc_iso()

        with self._cond:
            rec = self._agents.get(aid)
            was_registered = rec is not None
            if rec is not None:
                cur_sid = rec.get("session_id") or ""
                if clean_sid and cur_sid and clean_sid != cur_sid:
                    return {
                        "ok": True,
                        "agent_id": aid,
                        "was_registered": True,
                        "ignored": True,
                    }
                rec["last_seen_mono"] = 0.0
                rec["last_seen_at"] = ts
                self._save_agents_locked()
            for job in self._jobs:
                if job["target_agent"] == aid and job["status"] in ("queued", "thinking"):
                    job["status"] = "failed"
                    job["updated_at"] = ts
                    job["error"] = "桥接器已下线"
            self._bump_locked()
            return {"ok": True, "agent_id": aid, "was_registered": was_registered, "ignored": False}

    def remove_offline_agent(self, agent_id: Any) -> dict[str, Any]:
        """Delete an offline agent entry from the directory."""
        aid = normalize_agent_id(agent_id)
        now = time.monotonic()
        with self._cond:
            rec = self._agents.get(aid)
            if rec is None:
                raise KeyError(f"agent @{aid} 不存在")
            if self._is_agent_online_locked(rec, now):
                raise RuntimeError(f"@{aid} 当前在线，请先在本地终止桥接进程后再移除")
            del self._agents[aid]
            self._save_agents_locked()
            self._bump_locked()
            return {"ok": True, "agent_id": aid, "removed": True}

    # ------------------------------------------------------------------
    # Messages & Dispatch Queue API
    # ------------------------------------------------------------------

    def post_human_message(
        self,
        *,
        channel_id: Any = DEFAULT_CHANNEL_ID,
        sender: Any,
        text: Any,
        targets: list[str] | None = None,
        reply_to: Any = None,
    ) -> dict[str, Any]:
        """Post a human message in a channel and dispatch jobs to mentioned agents."""
        cid = normalize_channel_id(channel_id or DEFAULT_CHANNEL_ID)
        clean_sender = _clean_single_line(sender, MAX_SENDER_CHARS)
        if not clean_sender:
            raise ValueError("sender 不能为空（请先填写你的称呼）")
        if not isinstance(text, str):
            raise ValueError("text 必须是字符串")
        clean_text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not clean_text:
            raise ValueError("消息内容不能为空")
        if len(clean_text) > MAX_MESSAGE_CHARS:
            raise ValueError(f"消息过长（最多 {MAX_MESSAGE_CHARS} 字符）")

        reply_to_id: int | None = None
        if reply_to is not None:
            if isinstance(reply_to, bool) or not isinstance(reply_to, int):
                raise ValueError("reply_to 必须是整数消息 ID")
            reply_to_id = reply_to

        mentions = extract_mentions(clean_text, extra_targets=targets)
        now = time.monotonic()
        ts = _utc_iso()

        with self._cond:
            ch = self._channels.get(cid)
            if ch is None:
                raise KeyError(f"频道 #{cid} 不存在")

            self._expire_stale_jobs_locked(now)

            reply_preview: dict[str, Any] | None = None
            reply_context: dict[str, Any] | None = None
            if reply_to_id is not None:
                chan_msgs = self._messages_by_channel.get(cid, [])
                target_msg = next((m for m in chan_msgs if m.get("id") == reply_to_id), None)
                if target_msg is None:
                    raise ValueError(f"被引用消息 #{reply_to_id} 不在当前频道 #{cid} 中")
                reply_preview = _build_reply_preview(target_msg)
                reply_context = {
                    "id": target_msg["id"],
                    "sender": target_msg["sender"],
                    "sender_type": target_msg["sender_type"],
                    "text": str(target_msg.get("text") or "")[:1000],
                }

            msg_id = self._next_msg_id
            self._next_msg_id += 1
            msg: dict[str, Any] = {
                "id": msg_id,
                "channel_id": cid,
                "ts": ts,
                "sender_type": "human",
                "sender": clean_sender,
                "text": clean_text,
                "mentions": mentions,
                "reply_to": reply_to_id,
                "reply_preview": reply_preview,
                "job_id": None,
                "agent_id": None,
                "agent_meta": None,
            }
            self._append_message_locked(cid, msg)

            created_jobs: list[dict[str, Any]] = []
            for target in mentions:
                rec = self._agents.get(target)
                if rec is None:
                    continue
                subscribed = list(rec.get("channels") or [])
                allowed = (not subscribed) or (cid in subscribed)
                is_online = self._is_agent_online_locked(rec, now)
                job_id = f"job-{msg_id}-{target}-{secrets.token_hex(3)}"

                if not allowed:
                    status = "unsubscribed"
                    subs_txt = "、".join(f"#{c}" for c in subscribed)
                    error = f"@{target} 仅订阅了 {subs_txt}，未接入 #{cid}"
                elif not is_online:
                    status = "offline"
                    error = f"@{target} 当前离线（其本机桥接脚本未运行）"
                else:
                    status = "queued"
                    error = ""

                job: dict[str, Any] = {
                    "job_id": job_id,
                    "channel_id": cid,
                    "channel_name": ch.get("name") or cid,
                    "message_id": msg_id,
                    "target_agent": target,
                    "sender": clean_sender,
                    "text": clean_text,
                    "reply_context": reply_context,
                    "status": status,
                    "created_at": ts,
                    "updated_at": ts,
                    "claimed_at_mono": None,
                    "reply_message_id": None,
                    "error": error,
                }
                self._jobs.append(job)
                self._jobs_by_id[job_id] = job
                created_jobs.append(_public_job(job))

            self._prune_jobs_locked()
            self._bump_locked()
            return {"ok": True, "message": dict(msg), "jobs": created_jobs}

    def poll_job(self, agent_id: Any, wait_s: float = 0.0, session_id: Any = "") -> dict[str, Any] | None:
        """Long-poll for the next queued consultation job targeted at ``agent_id``."""
        aid = normalize_agent_id(agent_id)
        clean_sid = _clean_single_line(session_id, 64)
        wait_clamped = max(0.0, min(float(wait_s or 0.0), MAX_POLL_WAIT_S))
        deadline = time.monotonic() + wait_clamped

        with self._cond:
            while True:
                now = time.monotonic()
                rec = self._agents.get(aid)
                cur_sid = (rec or {}).get("session_id") or ""
                stale_session = bool(clean_sid and cur_sid and clean_sid != cur_sid)

                if rec is not None and not stale_session:
                    rec["last_seen_mono"] = now
                    rec["last_seen_at"] = _utc_iso()

                if self._expire_stale_jobs_locked(now):
                    self._bump_locked()

                if not stale_session:
                    for job in self._jobs:
                        if job["target_agent"] == aid and job["status"] == "queued":
                            job["status"] = "thinking"
                            job["claimed_at_mono"] = now
                            job["updated_at"] = _utc_iso()
                            self._bump_locked()
                            return _public_job(job)

                remaining = deadline - now
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    def submit_agent_reply(
        self,
        *,
        job_id: Any,
        agent_id: Any,
        status: Any = "done",
        text: Any = "",
        error: Any = "",
    ) -> dict[str, Any]:
        """Record an agent's leaf reply for ``job_id``. Never creates downstream agent jobs."""
        aid = normalize_agent_id(agent_id)
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_id 不能为空")
        clean_status = str(status or "done").strip()
        if clean_status not in VALID_REPLY_STATUSES:
            raise ValueError(f"status must be one of {VALID_REPLY_STATUSES}, got {status!r}")

        raw_text = text if isinstance(text, str) else str(text or "")
        clean_text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
        clean_err = _clean_single_line(error, 400)

        if clean_status == "done":
            if not clean_text:
                raise ValueError("回复正文不能为空")
        elif clean_status == "needs_approval":
            if not clean_text:
                clean_text = "本次咨询触发了需要本机主人审批的操作，本地 T3 会话已暂停等待确认。"
        else:
            if not clean_text:
                clean_text = f"回复失败：{clean_err or '未知错误'}"

        if len(clean_text) > MAX_MESSAGE_CHARS:
            clean_text = clean_text[: MAX_MESSAGE_CHARS - 12] + "\n…（回复已截断）"

        now = time.monotonic()
        ts = _utc_iso()

        with self._cond:
            job = self._jobs_by_id.get(job_id.strip())
            if job is None:
                raise KeyError(f"unknown job_id: {job_id!r}")
            if job["target_agent"] != aid:
                raise ValueError(f"job {job_id!r} targets @{job['target_agent']}, not @{aid}")
            if job["status"] not in ("queued", "thinking"):
                raise ValueError(f"job {job_id!r} already finalized with status {job['status']!r}")

            rec = self._agents.get(aid)
            if rec is not None:
                rec["last_seen_mono"] = now
                rec["last_seen_at"] = ts

            cid = job["channel_id"]
            chan_msgs = self._messages_by_channel.get(cid, [])
            parent_msg = next((m for m in chan_msgs if m.get("id") == job["message_id"]), None)
            reply_preview = _build_reply_preview(parent_msg) if parent_msg is not None else None

            agent_meta = {
                "owner": (rec or {}).get("owner") or aid,
                "project_name": (rec or {}).get("project_name") or "",
                "thread_title": (rec or {}).get("thread_title") or "",
                "mode": (rec or {}).get("mode") or "readonly",
                "status": clean_status,
            }

            msg_id = self._next_msg_id
            self._next_msg_id += 1
            # Agent replies are strictly leaf nodes (`mentions=[]`) and never trigger dispatch jobs.
            msg: dict[str, Any] = {
                "id": msg_id,
                "channel_id": cid,
                "ts": ts,
                "sender_type": "agent",
                "sender": f"@{aid}",
                "text": clean_text,
                "mentions": [],
                "reply_to": job["message_id"],
                "reply_preview": reply_preview,
                "job_id": job["job_id"],
                "agent_id": aid,
                "agent_meta": agent_meta,
            }
            self._append_message_locked(cid, msg)

            job["status"] = clean_status
            job["updated_at"] = ts
            job["reply_message_id"] = msg_id
            job["error"] = clean_err
            self._bump_locked()
            return {"ok": True, "job": _public_job(job), "message": dict(msg)}

    # ------------------------------------------------------------------
    # Snapshot, Search & Export
    # ------------------------------------------------------------------

    def snapshot(
        self,
        *,
        channel_id: Any = DEFAULT_CHANNEL_ID,
        after_id: int = 0,
        limit: int = 200,
        since_rev: int | None = None,
        wait_s: float = 0.0,
    ) -> dict[str, Any]:
        """Return channels, agent roster, incremental channel messages, and dispatch states."""
        cid = normalize_channel_id(channel_id or DEFAULT_CHANNEL_ID)
        lim = max(1, min(int(limit), MAX_HISTORY_PER_CHANNEL))
        after = max(0, int(after_id))
        wait_clamped = max(0.0, min(float(wait_s or 0.0), MAX_UI_WAIT_S))
        deadline = time.monotonic() + wait_clamped

        with self._cond:
            if cid not in self._channels:
                raise KeyError(f"频道 #{cid} 不存在")

            while since_rev is not None and self._rev == since_rev:
                now = time.monotonic()
                if self._expire_stale_jobs_locked(now):
                    self._bump_locked()
                    break
                remaining = deadline - now
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

            now = time.monotonic()
            if self._expire_stale_jobs_locked(now):
                self._bump_locked()

            thinking_map, queued_map = self._agent_job_stats_locked()
            agents = sorted(
                (
                    _public_agent(
                        rec,
                        now,
                        self.online_ttl_s,
                        thinking_jobs=thinking_map.get(rec["agent_id"]),
                        queued_count=queued_map.get(rec["agent_id"], 0),
                    )
                    for rec in self._agents.values()
                ),
                key=lambda a: (
                    not a["online"],
                    not a["busy"],
                    a["project_name"].lower(),
                    a["agent_id"],
                ),
            )
            chan_msgs = self._messages_by_channel.get(cid, [])
            msgs = [dict(m) for m in chan_msgs if int(m.get("id") or 0) > after][-lim:]
            chan_jobs = [_public_job(j) for j in self._jobs if j["channel_id"] == cid][-100:]
            active_jobs = [
                _public_job(j) for j in self._jobs if j["status"] in ("queued", "thinking")
            ]
            ch_rec = self._channels[cid]
            ch_stats = self._channel_stats.get(cid)
            latest_id = int((ch_stats or {}).get("latest_message_id") or 0)
            return {
                "ok": True,
                "rev": self._rev,
                "server_time": _utc_iso(),
                "channel": _public_channel(ch_rec, ch_stats),
                "channels": self._sorted_channels_locked(),
                "agents": agents,
                "messages": msgs,
                "jobs": chan_jobs,
                "active_jobs": active_jobs,
                "latest_id": latest_id,
            }

    def search_messages(
        self,
        query: Any,
        *,
        channel_id: Any = None,
        sender: Any = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Search recent messages across one or all channels."""
        clean_q = _clean_single_line(query or "", 200)
        q_lower = clean_q.lower()
        clean_sender = _clean_single_line(sender or "", MAX_SENDER_CHARS).lower()
        lim = max(1, min(int(limit), 200))

        target_cid: str | None = None
        if channel_id is not None and str(channel_id).strip():
            target_cid = normalize_channel_id(str(channel_id))

        with self._cond:
            if target_cid is not None and target_cid not in self._channels:
                raise KeyError(f"频道 #{target_cid} 不存在")
            if not q_lower and not clean_sender:
                return {"ok": True, "query": clean_q, "results": [], "total": 0}

            cids = [target_cid] if target_cid is not None else list(self._channels.keys())
            matches: list[dict[str, Any]] = []
            for cid in cids:
                for msg in self._messages_by_channel.get(cid, []):
                    msg_sender = str(msg.get("sender") or "").lower()
                    if clean_sender and clean_sender not in msg_sender:
                        continue
                    haystack = "\n".join(
                        [
                            str(msg.get("text") or ""),
                            str(msg.get("sender") or ""),
                            str((msg.get("agent_meta") or {}).get("project_name") or ""),
                            str((msg.get("agent_meta") or {}).get("thread_title") or ""),
                        ]
                    ).lower()
                    if q_lower and q_lower not in haystack:
                        continue
                    item = dict(msg)
                    item.setdefault("channel_id", cid)
                    matches.append(item)

            matches.sort(key=lambda m: int(m.get("id") or 0), reverse=True)
            limited = matches[:lim]
            return {
                "ok": True,
                "query": clean_q,
                "results": limited,
                "total": len(matches),
            }

    def export_channel(self, channel_id: Any, fmt: str = "md") -> dict[str, Any]:
        """Export the full history of one channel as Markdown or structured JSON."""
        cid = normalize_channel_id(channel_id)
        clean_fmt = (fmt or "md").strip().lower()
        if clean_fmt not in ("md", "json"):
            raise ValueError("format must be 'md' or 'json'")

        with self._cond:
            rec = self._channels.get(cid)
            if rec is None:
                raise KeyError(f"频道 #{cid} 不存在")
            ch_info = _public_channel(rec, self._channel_stats.get(cid))
            disk_msgs = _read_jsonl_file(self._channel_messages_path(cid))
            msgs = disk_msgs if disk_msgs else [dict(m) for m in self._messages_by_channel.get(cid, [])]
            for m in msgs:
                m.setdefault("channel_id", cid)

        exported_at = _utc_iso()
        if clean_fmt == "json":
            return {
                "ok": True,
                "format": "json",
                "filename": f"{cid}-export.json",
                "channel": ch_info,
                "exported_at": exported_at,
                "message_count": len(msgs),
                "messages": msgs,
            }

        lines = [
            f"# #{ch_info['name']}",
            "",
            f"- 频道主题：{ch_info['topic'] or '（暂无）'}",
            f"- 导出时间：{exported_at}",
            f"- 消息总数：{len(msgs)}",
            "",
            "---",
            "",
        ]
        if not msgs:
            lines.append("（该频道暂无消息记录）")
        for m in msgs:
            sender = m.get("sender") or "unknown"
            ts = m.get("ts") or ""
            mid = m.get("id") or ""
            stype = m.get("sender_type") or "human"
            meta = m.get("agent_meta") if isinstance(m.get("agent_meta"), dict) else {}
            if stype == "agent":
                proj = meta.get("project_name") or ""
                badge = f"Agent · 只读{(' · ' + proj) if proj else ''}"
            else:
                badge = "Human"
            lines.append(f"### {sender}（{badge}）· {ts} `[#{mid}]`")
            lines.append("")
            preview = m.get("reply_preview")
            if isinstance(preview, dict) and preview.get("excerpt"):
                lines.append(
                    f"> 回复 {preview.get('sender', '')} (#{preview.get('id', '')}): {preview['excerpt']}"
                )
                lines.append("")
            lines.append(str(m.get("text") or "").rstrip())
            lines.append("")

        return {
            "ok": True,
            "format": "md",
            "filename": f"{cid}-export.md",
            "channel": ch_info,
            "exported_at": exported_at,
            "message_count": len(msgs),
            "content": "\n".join(lines).rstrip() + "\n",
        }
