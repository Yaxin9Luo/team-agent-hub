"""Unit tests for hub.store (HubStore)."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from hub import store as hub_store


class HubStoreTests(unittest.TestCase):
    def test_channels_lifecycle_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td))
            channels = st.list_channels()
            self.assertEqual([c["channel_id"] for c in channels], ["general"])
            self.assertTrue(channels[0]["is_default"])

            created = st.create_channel("#Infra-Lab", topic="Infra discussion", created_by="yaxin")
            self.assertEqual(created["channel_id"], "infra-lab")
            self.assertEqual(created["topic"], "Infra discussion")

            with self.assertRaises(FileExistsError):
                st.create_channel("infra-lab")
            with self.assertRaises(ValueError):
                st.create_channel("Invalid Space!")

            updated = st.update_channel_topic("infra-lab", "Updated topic")
            self.assertEqual(updated["topic"], "Updated topic")
            with self.assertRaises(KeyError):
                st.update_channel_topic("missing-channel", "x")

    def test_multi_project_agents_human_only_routing_and_channel_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td), online_ttl_s=0.15, lease_timeout_s=0.15)
            st.create_channel("adb", topic="Artificial Design Bench")

            a1 = st.register_agent(
                "@Yaxin-ADB",
                owner="Yaxin",
                project_name="Artificial-Desgin-Bench",
                project_path="/Users/yaxin/Artificial-Desgin-Bench",
                thread_id="tid-1",
                thread_title="BrushArt Benchmark",
                model="gemini-pro",
                host="mac",
                channels=["adb"],
                session_id="sess-1",
            )
            a2 = st.register_agent(
                "yaxin-reward",
                owner="Yaxin",
                project_name="RSI-MoH",
                project_path="/Users/yaxin/RSI-MoH",
                thread_id="tid-2",
                thread_title="Reward Model Tuning",
                host="mac",
                channels=None,
                session_id="sess-2",
            )
            self.assertEqual(a1["agent_id"], "yaxin-adb")
            self.assertEqual(a1["channels"], ["adb"])
            self.assertTrue(a1["online"])
            self.assertEqual(a2["channels"], [])

            # Emails must not be extracted as @mentions.
            self.assertEqual(
                hub_store.extract_mentions("请联系 foo.bar@company.com 或 @yaxin-adb"),
                ["yaxin-adb"],
            )

            # @yaxin-adb in #general -> unsubscribed; @yaxin-reward -> queued.
            res_gen = st.post_human_message(
                channel_id="general",
                sender="xxf",
                text="请 @yaxin-adb 和 @yaxin-reward 看下",
            )
            by_target = {j["target_agent"]: j for j in res_gen["jobs"]}
            self.assertEqual(by_target["yaxin-adb"]["status"], "unsubscribed")
            self.assertEqual(by_target["yaxin-reward"]["status"], "queued")
            self.assertIsNone(st.poll_job("yaxin-adb", wait_s=0.0, session_id="sess-1"))

            # @yaxin-adb in #adb -> queued and claimed.
            res_adb = st.post_human_message(
                channel_id="adb",
                sender="xxf",
                text="@yaxin-adb 进度如何？",
            )
            self.assertEqual(len(res_adb["jobs"]), 1)
            job_adb = res_adb["jobs"][0]
            self.assertEqual(job_adb["status"], "queued")

            claimed = st.poll_job("yaxin-adb", wait_s=0.0, session_id="sess-1")
            self.assertIsNotNone(claimed)
            assert claimed is not None
            self.assertEqual(claimed["status"], "thinking")
            self.assertEqual(claimed["channel_id"], "adb")

            # Agent shows busy=True while thinking.
            snap_busy = st.snapshot(channel_id="adb")
            agent_view = next(a for a in snap_busy["agents"] if a["agent_id"] == "yaxin-adb")
            self.assertTrue(agent_view["busy"])
            self.assertEqual(agent_view["thinking_count"], 1)
            self.assertEqual(agent_view["active_channel"], "adb")

            # Agent reply mentioning @yaxin-reward MUST NOT enqueue any job for yaxin-reward.
            replied = st.submit_agent_reply(
                job_id=claimed["job_id"],
                agent_id="yaxin-adb",
                status="done",
                text="已完成 18/23 探针，请 @yaxin-reward 复核一下。",
            )
            self.assertEqual(replied["message"]["sender_type"], "agent")
            self.assertEqual(replied["message"]["mentions"], [])
            self.assertEqual(replied["message"]["channel_id"], "adb")
            self.assertEqual(replied["message"]["agent_meta"]["project_name"], "Artificial-Desgin-Bench")

            # Stale session_id cannot unregister newer session.
            st.register_agent("yaxin-adb", owner="Yaxin", thread_id="tid-1", session_id="sess-new")
            ignored = st.unregister_agent("yaxin-adb", session_id="sess-1")
            self.assertTrue(ignored["ignored"])
            snap_still_up = st.snapshot(channel_id="adb")
            self.assertTrue(
                next(a for a in snap_still_up["agents"] if a["agent_id"] == "yaxin-adb")["online"]
            )

            # Cannot remove online agent; can remove offline agent.
            with self.assertRaises(RuntimeError):
                st.remove_offline_agent("yaxin-adb")
            st.unregister_agent("yaxin-adb", session_id="sess-new")
            st.remove_offline_agent("yaxin-adb")
            self.assertNotIn("yaxin-adb", [a["agent_id"] for a in st.snapshot()["agents"]])

    def test_reply_to_lease_ttl_search_export_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td), online_ttl_s=0.12, lease_timeout_s=0.12)
            st.create_channel("paper", topic="Paper drafts")
            st.register_agent("yaxin", owner="Yaxin", project_name="PaperRepo", thread_id="t-1")

            m1 = st.post_human_message(channel_id="paper", sender="alice", text="第一条讨论背景")
            m1_id = m1["message"]["id"]

            # Cross-channel reply_to must be rejected.
            with self.assertRaises(ValueError):
                st.post_human_message(channel_id="general", sender="bob", text="hi", reply_to=m1_id)

            # Same-channel reply_to populates preview and job reply_context.
            m2 = st.post_human_message(
                channel_id="paper",
                sender="bob",
                text="@yaxin 基于上面的背景补充一下实验设置",
                reply_to=m1_id,
            )
            self.assertEqual(m2["message"]["reply_preview"]["id"], m1_id)
            self.assertEqual(m2["jobs"][0]["reply_context"]["text"], "第一条讨论背景")

            claimed = st.poll_job("yaxin", wait_s=0.0)
            assert claimed is not None
            time.sleep(0.16)
            snap_expired = st.snapshot(channel_id="paper")
            failed_job = next(j for j in snap_expired["jobs"] if j["job_id"] == claimed["job_id"])
            self.assertEqual(failed_job["status"], "failed")
            self.assertIn("超时", failed_job["error"])

            # Online TTL expired -> posting creates offline job status.
            m3 = st.post_human_message(channel_id="paper", sender="bob", text="@yaxin offline check")
            self.assertEqual(m3["jobs"][0]["status"], "offline")

            # Search & Export.
            sr = st.search_messages("实验设置")
            self.assertEqual(len(sr["results"]), 1)
            self.assertEqual(sr["results"][0]["channel_id"], "paper")

            md_exp = st.export_channel("paper", fmt="md")
            self.assertIn("# #paper", md_exp["content"])
            self.assertIn("第一条讨论背景", md_exp["content"])
            json_exp = st.export_channel("paper", fmt="json")
            self.assertEqual(json_exp["message_count"], 3)

            # Reload from disk preserves channels & messages; agents start offline.
            reloaded = hub_store.HubStore(Path(td))
            self.assertEqual([c["channel_id"] for c in reloaded.list_channels()], ["general", "paper"])
            rsnap = reloaded.snapshot(channel_id="paper")
            self.assertEqual(len(rsnap["messages"]), 3)
            self.assertTrue(all(not a["online"] for a in rsnap["agents"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
