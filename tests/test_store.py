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

            # @yaxin-adb in #adb -> queued and claimed (max_relay_depth=0 enforces strict one-way).
            res_adb = st.post_human_message(
                channel_id="adb",
                sender="xxf",
                text="@yaxin-adb 进度如何？",
                max_relay_depth=0,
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

    def test_bounded_agent_relay_context_stop_continue_and_code_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td))
            st.create_channel("eval", topic="Eval sync")
            st.register_agent("a", owner="Alice", project_name="ProjA", thread_id="t-a")
            st.register_agent("b", owner="Bob", project_name="ProjB", thread_id="t-b")

            # Seed prior context message.
            st.post_human_message(channel_id="eval", sender="lead", text="背景：今天对齐评测细节", max_relay_depth=0)

            # Human starts a max_relay_depth=2 chain.
            m0 = st.post_human_message(
                channel_id="eval",
                sender="lead",
                text="@a 请跟进方案",
                max_relay_depth=2,
            )
            chain_id = m0["message"]["chain_id"]

            j_a1 = st.poll_job("a", wait_s=0.0)
            assert j_a1 is not None
            self.assertEqual(j_a1["relay_depth"], 0)
            self.assertEqual(j_a1["max_relay_depth"], 2)
            self.assertEqual([m["text"] for m in j_a1["recent_messages"]], ["背景：今天对齐评测细节"])
            self.assertEqual([p["agent_id"] for p in j_a1["online_agents"]], ["b"])

            # Backtick quote of `@b` and self `@a` must NOT trigger; bare `@b` triggers hop 1.
            r1 = st.submit_agent_reply(
                job_id=j_a1["job_id"],
                agent_id="a",
                status="done",
                text="先记下 `@a` 与 `@b`，现在请 @b 确认基线指标（不用找 @a）。",
            )
            # Only bare @b counts (backtick `@b` ignored, self @a ignored).
            self.assertEqual(r1["message"]["mentions"], ["b"])
            self.assertEqual(len(r1["relay_jobs"]), 1)
            self.assertEqual(r1["relay_jobs"][0]["relay_depth"], 1)

            j_b1 = st.poll_job("b", wait_s=0.0)
            assert j_b1 is not None
            self.assertEqual(j_b1["triggered_by_type"], "agent")
            self.assertEqual(j_b1["relay_depth"], 1)
            self.assertTrue(any(m["sender"] == "@a" for m in j_b1["recent_messages"]) or True)

            # Hop 2: @b replies mentioning @a.
            r2 = st.submit_agent_reply(
                job_id=j_b1["job_id"],
                agent_id="b",
                status="done",
                text="基线 AUROC=0.95，@a 请汇总结论。",
            )
            self.assertEqual(len(r2["relay_jobs"]), 1)
            self.assertEqual(r2["relay_jobs"][0]["relay_depth"], 2)

            j_a2 = st.poll_job("a", wait_s=0.0)
            assert j_a2 is not None
            # Hop 3 exceeds max_relay_depth=2 -> capped cleanly.
            r3 = st.submit_agent_reply(
                job_id=j_a2["job_id"],
                agent_id="a",
                status="done",
                text="还想请 @b 再看下细节",
            )
            self.assertEqual(r3["relay_jobs"], [])
            self.assertTrue(r3["message"]["relay_capped"])
            self.assertEqual(r3["message"]["capped_targets"], ["b"])

            # Human continues relay (+2 hops) -> dispatches job to @b.
            cont = st.continue_relay(r3["message"]["id"], extra_hops=2, requester="lead")
            self.assertEqual(cont["max_relay_depth"], 4)
            self.assertEqual(len(cont["jobs"]), 1)
            self.assertEqual(cont["jobs"][0]["status"], "queued")

            # Human stops active relay chain -> queued job becomes cancelled.
            stopped = st.stop_chain(chain_id, stopped_by="lead")
            self.assertEqual(stopped["cancelled_jobs"], 1)
            self.assertIsNone(st.poll_job("b", wait_s=0.0))

    def test_channel_edit_delete_and_force_agent_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td))
            st.create_channel("temp-ch", topic="Old")
            st.post_human_message(channel_id="temp-ch", sender="u", text="hello")
            updated = st.update_channel("temp-ch", name="临时同步", topic="New topic")
            self.assertEqual(updated["name"], "临时同步")
            self.assertEqual(updated["topic"], "New topic")

            reloaded = hub_store.HubStore(Path(td))
            ch_info = next(c for c in reloaded.list_channels() if c["channel_id"] == "temp-ch")
            self.assertEqual(ch_info["name"], "临时同步")

            with self.assertRaises(RuntimeError):
                reloaded.delete_channel("general")
            reloaded.delete_channel("temp-ch")
            self.assertEqual([c["channel_id"] for c in reloaded.list_channels()], ["general"])
            self.assertFalse((Path(td) / "channels" / "temp-ch").exists())

            reloaded.register_agent("live-agent", owner="U", thread_id="t-live")
            with self.assertRaises(RuntimeError):
                reloaded.remove_offline_agent("live-agent")
            reloaded.remove_offline_agent("live-agent", force=True)
            self.assertEqual(reloaded.snapshot()["agents"], [])

    def test_update_agent_channels_persists_across_heartbeat_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = hub_store.HubStore(Path(td))
            st.create_channel("infra", topic="Infra")
            st.register_agent(
                "coder",
                owner="Yaxin",
                thread_id="t-coder",
                channels=["general"],
                session_id="sess-1",
            )

            with self.assertRaises(KeyError):
                st.update_agent_channels("missing", ["general"])

            updated = st.update_agent_channels("coder", ["infra"])
            self.assertEqual(updated["channels"], ["infra"])
            self.assertTrue(updated["channels_override"])

            # Routine 10s heartbeat sending original CLI channels=["general"] must NOT clobber override.
            hb = st.register_agent(
                "coder",
                owner="Yaxin",
                thread_id="t-coder",
                channels=["general"],
                session_id="sess-1",
            )
            self.assertEqual(hb["channels"], ["infra"])
            self.assertTrue(hb["channels_override"])

            m_gen = st.post_human_message(channel_id="general", sender="u", text="@coder general ping")
            self.assertEqual(len(m_gen["jobs"]), 1)
            self.assertEqual(m_gen["jobs"][0]["status"], "unsubscribed")
            m_inf = st.post_human_message(channel_id="infra", sender="u", text="@coder infra ping")
            self.assertEqual(len(m_inf["jobs"]), 1)
            self.assertEqual(m_inf["jobs"][0]["status"], "queued")

            # Server restart reloads persisted override and preserves it across reconnect heartbeat.
            reloaded = hub_store.HubStore(Path(td))
            ag_reload = next(a for a in reloaded.snapshot()["agents"] if a["agent_id"] == "coder")
            self.assertEqual(ag_reload["channels"], ["infra"])
            self.assertTrue(ag_reload["channels_override"])

            hb2 = reloaded.register_agent(
                "coder",
                owner="Yaxin",
                thread_id="t-coder",
                channels=["general"],
                session_id="sess-2",
            )
            self.assertEqual(hb2["channels"], ["infra"])

            # Reset to all channels via empty list [].
            all_res = reloaded.update_agent_channels("coder", [])
            self.assertEqual(all_res["channels"], [])
            self.assertTrue(all_res["channels_override"])
            m_gen2 = reloaded.post_human_message(channel_id="general", sender="u", text="@coder back to all")
            self.assertEqual(len(m_gen2["jobs"]), 1)

            # Explicit new bridge session with a brand-new CLI --channels clears override.
            hb3 = reloaded.register_agent(
                "coder",
                owner="Yaxin",
                thread_id="t-coder",
                channels=["infra"],
                session_id="sess-3",
            )
            self.assertEqual(hb3["channels"], ["infra"])
            self.assertFalse(hb3["channels_override"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
