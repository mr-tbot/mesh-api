"""Tests for conversation_memory.py. Stdlib only, no network, no meshtastic."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from conversation_memory import (  # noqa: E402
    STORE_VERSION,
    ConversationMemory,
    estimate_tokens,
    principal_key,
)

MT = "!dfffd31d"
MC = "!mc-01234567"


def mem_cfg(tmpdir, **over):
    cfg = {"enabled": True, "store_path": os.path.join(tmpdir, "conversation_memory.json")}
    cfg.update(over)
    return cfg


class TestPrincipalKey(unittest.TestCase):
    def test_meshtastic_dm_is_a_principal(self):
        self.assertEqual(principal_key("meshtastic", MT, True), f"mt|{MT}|dm")

    def test_channel_stateless_by_default(self):
        self.assertIsNone(principal_key("meshtastic", MT, False, 0))
        self.assertEqual(
            principal_key("meshtastic", MT, False, 0, {"include_channels": True}),
            f"mt|{MT}|ch0")

    def test_dm_and_channel_scopes_are_different_keys(self):
        cfg = {"include_channels": True}
        dm = principal_key("meshtastic", MT, True)
        ch = principal_key("meshtastic", MT, False, 0, cfg)
        self.assertNotEqual(dm, ch)

    def test_unresolvable_and_malformed_ids_are_refused(self):
        for bad in ("Unknown", "unknown", "", None, 12345, "Aliens", "alice", "!12", "!123456789"):
            self.assertIsNone(principal_key("meshtastic", bad, True), bad)

    def test_meshcore_key_prefix_accepted_slug_refused(self):
        self.assertEqual(principal_key("meshcore", MC, True), f"mc|{MC}|dm")
        for bad in ("!mc-denver-rangers", "!mc-mc-unknown", "!mc-unknown", "!mc-0123456"):
            self.assertIsNone(principal_key("meshcore", bad, True), bad)

    def test_networks_without_a_durable_principal_get_none(self):
        self.assertIsNone(principal_key("telegram", "tg-someone", True))
        self.assertIsNone(principal_key("mcp", "MCP", True))
        self.assertIsNone(principal_key("", MT, True))
        self.assertIsNone(principal_key(None, MT, True))

    def test_networks_do_not_collide(self):
        # A MeshCore id and a Meshtastic id must never land on one key even if a
        # slug looked like a node id.
        self.assertNotEqual(principal_key("meshtastic", MT, True), principal_key("meshcore", MC, True))


class TestBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.mem = ConversationMemory(mem_cfg(self.tmp, max_context_tokens=120,
                                             output_reserve_tokens=20, framing_overhead_tokens=10))

    def _fill(self, n, size=60):
        key = f"mt|{MT}|dm"
        for i in range(n):
            self.mem.record_turn(key, f"question {i} " + "a" * size, f"answer {i} " + "b" * size)
        return key

    def test_history_grows_then_is_capped_by_request_budget(self):
        key = self._fill(6)
        # Everything stored is far more than the request budget allows, so the
        # replay must be a newest-first subset, not the whole store.
        self.assertGreater(len(self.mem._store[key]["turns"]), 8)
        msgs = self.mem.messages_for(key, "next question", system_prompt="You are a mesh bot.")
        self.assertGreater(len(msgs), 0)
        self.assertLess(len(msgs), 12)
        budget = 120 - 20 - 10 - estimate_tokens("next question") - estimate_tokens("You are a mesh bot.")
        self.assertLessEqual(sum(estimate_tokens(m["content"]) for m in msgs), budget)

    def test_replay_never_starts_on_an_assistant_turn(self):
        key = self._fill(8)
        msgs = self.mem.messages_for(key, "q" * 400)
        if msgs:
            self.assertEqual(msgs[0]["role"], "user")

    def test_no_history_when_no_key(self):
        self._fill(3)
        self.assertEqual(self.mem.messages_for(None, "hi"), [])

    def test_zero_budget_returns_nothing(self):
        key = self._fill(3)
        mem = ConversationMemory(mem_cfg(self.tmp, max_context_tokens=100, output_reserve_tokens=90,
                                         framing_overhead_tokens=5))
        self.assertEqual(mem.messages_for(key, "c" * 400, "system"), [])

    def test_disabled_memory_is_inert(self):
        mem = ConversationMemory(mem_cfg(self.tmp, enabled=False))
        key = f"mt|{MT}|dm"
        self.assertFalse(mem.record_turn(key, "hi", "hello"))
        self.assertEqual(mem.messages_for(key, "hi"), [])
        self.assertEqual(mem.stats()["conversations"], 0)

    def test_failed_provider_call_is_not_stored(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        self.assertFalse(mem.record_turn(key, "hi", None))
        self.assertFalse(mem.record_turn(key, None, "hello"))
        self.assertEqual(mem.stats()["turns"], 0)


class TestCapsAndRetention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_turn_cap_drops_oldest(self):
        mem = ConversationMemory(mem_cfg(self.tmp, max_turns_per_sender=2,
                                         max_context_tokens=32000))
        key = f"mt|{MT}|dm"
        for i in range(5):
            mem.record_turn(key, f"q{i}", f"a{i}")
        stats = mem.stats()
        self.assertEqual(stats["turns"], 4)  # 2 exchanges
        msgs = mem.messages_for(key, "x")
        self.assertEqual(msgs[0]["content"], "q3")

    def test_byte_cap_per_turn(self):
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_turn=50))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "z" * 500, "y" * 500)
        stats = mem.stats()
        self.assertLessEqual(stats["bytes"], 100)

    def test_multibyte_turn_cap_does_not_split_a_character(self):
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_turn=10))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "😀😀😀😀😀", "ok")
        msgs = mem.messages_for(key, "x")
        self.assertTrue(msgs[0]["content"].encode("utf-8").decode("utf-8"))

    def test_byte_cap_per_conversation(self):
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_conversation=400,
                                         max_turns_per_sender=200, max_context_tokens=32000))
        key = f"mt|{MT}|dm"
        for i in range(20):
            mem.record_turn(key, "c" * 100, "d" * 100)
        self.assertLessEqual(mem.stats()["bytes"], 500)

    def test_conversation_cap_evicts_least_recently_seen(self):
        mem = ConversationMemory(mem_cfg(self.tmp, max_conversations=3))
        for i in range(5):
            mem.record_turn(f"mt|!0000000{i}|dm", f"q{i}", f"a{i}")
            time.sleep(0.011)
        stats = mem.stats()
        self.assertEqual(stats["conversations"], 3)
        msgs = mem.messages_for("mt|!00000004|dm", "x")
        self.assertEqual(msgs[0]["content"], "q4")

    def test_retention_expiry_is_rolling_utc(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "q", "a")
        # Rewind the stored stamp, then prune.
        entry = mem._store[key]
        entry["turns"][0]["ts"] = "2020-01-01T00:00:00Z"
        entry["turns"][1]["ts"] = "2020-01-01T00:00:00Z"
        entry["last_seen"] = "2020-01-01T00:00:00Z"
        self.assertEqual(mem.prune(), 1)
        self.assertEqual(mem.stats()["conversations"], 0)

    def test_prune_on_load(self):
        path = os.path.join(self.tmp, "conversation_memory.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"version": STORE_VERSION, "conversations": {
                "mt|!00000001|dm": {"turns": [{"role": "user", "content": "old", "ts": "2020-01-01T00:00:00Z"},
                                              {"role": "assistant", "content": "old", "ts": "2020-01-01T00:00:00Z"}],
                                    "last_seen": "2020-01-01T00:00:00Z", "bytes": 6}},
                "mt|!00000002|dm": {"turns": [], "last_seen": "2020-01-01T00:00:00Z", "bytes": 0}},
                handle)
        mem = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(mem.stats()["conversations"], 0)


class TestPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_round_trip(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "What is the tallest building?", "The Burj Khalifa.")
        again = ConversationMemory(mem_cfg(self.tmp))
        msgs = again.messages_for(key, "How tall is it?")
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["content"], "The Burj Khalifa.")

    def test_store_file_shape(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.record_turn(f"mt|{MT}|dm", "q", "a")
        with open(mem.store_path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["version"], STORE_VERSION)
        self.assertIn("saved_at", data)
        self.assertEqual(len(data["conversations"]), 1)

    def test_corrupt_file_degrades_to_empty(self):
        path = os.path.join(self.tmp, "conversation_memory.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json at all")
        mem = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(mem.stats()["conversations"], 0)
        mem.record_turn(f"mt|{MT}|dm", "q", "a")  # still usable in memory
        self.assertEqual(mem.stats()["turns"], 2)

    def test_wrong_version_ignored(self):
        path = os.path.join(self.tmp, "conversation_memory.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"version": STORE_VERSION + 1, "conversations": {"x": {"turns": []}}}, handle)
        mem = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(mem.stats()["conversations"], 0)

    def test_oversized_file_ignored(self):
        path = os.path.join(self.tmp, "conversation_memory.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{" + '"a": "' + "x" * 4000 + '"}')
        mem = ConversationMemory(mem_cfg(self.tmp, max_store_bytes=1024))
        self.assertEqual(mem.stats()["conversations"], 0)

    def test_missing_directory_warns_and_keeps_working(self):
        logs = []
        mem = ConversationMemory(mem_cfg(os.path.join(self.tmp, "nope"), ), log=logs.append)
        key = f"mt|{MT}|dm"
        self.assertTrue(mem.record_turn(key, "q", "a"))
        self.assertEqual(mem.messages_for(key, "q")[0]["content"], "q")
        self.assertTrue(any("does not exist" in line for line in logs))

    def test_flush_failure_never_raises(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.cfg["store_path"] = "/proc/definitely/not/writable/memory.json"
        self.assertFalse(mem.flush(force=True))

    def test_forget_and_purge(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.record_turn(f"mt|{MT}|dm", "q1", "a1")
        mem.record_turn("mt|!00000002|dm", "q2", "a2")
        self.assertTrue(mem.forget(f"mt|{MT}|dm"))
        self.assertFalse(mem.forget(f"mt|{MT}|dm"))
        self.assertEqual(mem.stats()["conversations"], 1)
        self.assertEqual(mem.purge(), 1)
        reloaded = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(reloaded.stats()["conversations"], 0)

    def test_forget_sender_clears_all_scopes_for_that_sender_only(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.record_turn(f"mt|{MT}|dm", "private", "reply")
        mem.record_turn(f"mt|{MT}|ch1", "channel", "reply")
        mem.record_turn(f"mc|{MC}|dm", "other radio", "reply")
        self.assertEqual(mem.forget_sender(MT), 2)
        self.assertEqual(mem.stats()["conversations"], 1)
        self.assertEqual(mem.messages_for(f"mc|{MC}|dm", "x")[0]["content"], "other radio")
        # Nothing for an unknown sender, and no crash on junk input.
        self.assertEqual(mem.forget_sender("!99999999"), 0)
        self.assertEqual(mem.forget_sender(None), 0)
        self.assertEqual(mem.forget_sender(12345), 0)


class TestUsageAndConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_usage_is_telemetry_not_budget(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, max_context_tokens=200))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "q", "a", usage={"prompt_tokens": 900, "completion_tokens": 50,
                                              "total_tokens": 950, "source": "provider"})
        self.assertEqual(mem.stats()["last_usage"][key]["total_tokens"], 950)
        # The huge reported total must not have unlocked a bigger replay budget.
        msgs = mem.messages_for(key, "next")
        self.assertLessEqual(sum(estimate_tokens(m["content"]) for m in msgs), 200)

    def test_bad_config_values_are_clamped_not_trusted(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, retention_days=0, max_context_tokens=999999,
                                         max_turns_per_sender=-5, max_conversations="50"))
        self.assertEqual(mem.cfg["retention_days"], 1)
        self.assertEqual(mem.cfg["max_context_tokens"], 32000)
        self.assertEqual(mem.cfg["max_turns_per_sender"], 2)
        self.assertEqual(mem.cfg["max_conversations"], 50)

    def test_webui_nulls_fall_back_to_defaults(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, retention_days=None, max_context_tokens=None))
        self.assertEqual(mem.cfg["retention_days"], 7)
        self.assertEqual(mem.cfg["max_context_tokens"], 1200)


class TestIsolationAndConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_two_senders_never_share_turns(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir))
        mem.record_turn(f"mt|{MT}|dm", "secret question", "secret answer")
        mem.record_turn("mt|!00000002|dm", "public question", "public answer")
        msgs = mem.messages_for("mt|!00000002|dm", "hi")
        self.assertNotIn("secret answer", json.dumps(msgs))

    def test_private_dm_never_replays_into_a_channel(self):
        cfg = {"include_channels": True}
        dm_key = principal_key("meshtastic", MT, True)
        ch_key = principal_key("meshtastic", MT, False, 0, cfg)
        mem = ConversationMemory(mem_cfg(self.tmpdir))
        mem.record_turn(dm_key, "private thing", "private reply")
        self.assertEqual(mem.messages_for(ch_key, "channel question"), [])

    def test_concurrent_writers_do_not_raise_or_lose_turns(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, max_conversations=100,
                                         max_turns_per_sender=200,
                                         content_bytes_per_conversation=200000))
        errors = []

        def worker(n):
            try:
                key = f"mt|!000000{n:02d}|dm"
                for i in range(10):
                    mem.record_turn(key, f"q{n}-{i}", f"a{n}-{i}")
                    mem.messages_for(key, "prompt")
            except Exception as exc:  # pragma: no cover - the assertion is the point
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(mem.stats()["conversations"], 12)
        self.assertEqual(mem.stats()["turns"], 240)


if __name__ == "__main__":
    unittest.main()
