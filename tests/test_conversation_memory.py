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
    DEFAULTS,
    STORE_VERSION,
    ConversationMemory,
    estimate_tokens,
    principal_key,
)

MT = "!11223344"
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
        self.assertEqual(principal_key("meshcore", MC, True, verified=False), f"mc|{MC}|dm")
        for bad in ("!mc-denver-rangers", "!mc-mc-unknown", "!mc-unknown", "!mc-0123456",
                    "!mc-deadbeefg", "!mc-zz998877"):
            self.assertIsNone(principal_key("meshcore", bad, True, verified=False), bad)

    def test_display_name_slug_that_looks_like_a_key_prefix_is_refused(self):
        # A MeshCore channel sender name is parsed out of the message text. If it
        # happens to normalise to eight hex-ish characters it must not be treated
        # as a peer identity, so channel scope requires a verified id.
        slug = "!mc-abcdef12"
        self.assertEqual(principal_key("meshcore", slug, True, verified=False), f"mc|{slug}|dm")
        cfg = {"include_channels": True}
        self.assertIsNone(principal_key("meshcore", slug, False, 1, cfg, verified=False))
        self.assertEqual(principal_key("meshcore", slug, False, 1, cfg, verified=True),
                         f"mc|{slug}|ch1")

    def test_channel_index_must_be_an_integer(self):
        cfg = {"include_channels": True}
        for bad in ("1", None, [], True):
            key = principal_key("meshtastic", MT, False, bad, cfg)
            if key is not None:
                self.assertTrue(key.endswith("|chNone"), key)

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
        # The cap has to be a cap. The first version of this test passed while the
        # store held ten times the configured limit, because trimming subtracted
        # from a running total that had already been blown by the newest exchange.
        # 600, not 400: the constructor clamps this setting to its documented
        # floor, and the store must obey the *effective* value.
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_conversation=600,
                                         max_turns_per_sender=200, max_context_tokens=32000))
        self.assertEqual(mem.cfg["content_bytes_per_conversation"], 600)
        key = f"mt|{MT}|dm"
        for i in range(20):
            mem.record_turn(key, "c" * 100, "d" * 100)
        self.assertLessEqual(mem.stats()["bytes"], 600)
        msgs = mem.messages_for(key, "x")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"] * 3)

    def test_newest_exchange_alone_over_cap_is_dropped_whole(self):
        # A single oversized exchange must not be stored (and must not leave an
        # orphan assistant turn behind), even though it is the newest thing.
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_conversation=600))
        key = f"mt|{MT}|dm"
        self.assertFalse(mem.record_turn(key, "q" * 400, "a" * 400))
        self.assertEqual(mem.messages_for(key, "x"), [])
        mem.record_turn(key, "small", "answer")
        msgs = mem.messages_for(key, "x")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])

    def test_reload_validates_pairs_timestamps_and_key_shape(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "q1", "a1")
        path = mem.store_path
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        entry = data["conversations"][key]
        entry["turns"].insert(0, {"role": "assistant", "content": "orphan", "ts": entry["turns"][0]["ts"]})
        entry["turns"].append({"role": "user", "content": "dangling", "ts": entry["turns"][-1]["ts"]})
        entry["last_seen"] = 12345  # wrong type, hand-edited
        data["conversations"]["nonsense"] = {"turns": [], "last_seen": "2020-01-01T00:00:00Z"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        reloaded = ConversationMemory(mem_cfg(self.tmp))
        msgs = reloaded.messages_for(key, "x")
        self.assertEqual([m["content"] for m in msgs], ["q1", "a1"])
        self.assertNotIn("nonsense", reloaded._store)
        # Eviction after a bad load must not raise on the bogus timestamp.
        small = ConversationMemory(mem_cfg(self.tmp, max_conversations=1))
        small._store = dict(reloaded._store)
        small._store["mt|!00000002|dm"] = {"turns": [{"role": "user", "content": "q", "ts": "x"}],
                                           "last_seen": None, "bytes": 1}
        small._evict_locked()

    def test_expired_conversation_is_not_replayed_before_the_sweep(self):
        mem = ConversationMemory(mem_cfg(self.tmp, retention_days=1))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "old question", "old answer")
        entry = mem._store[key]
        for turn in entry["turns"]:
            turn["ts"] = "2020-01-01T00:00:00Z"
        entry["last_seen"] = "2020-01-01T00:00:00Z"
        self.assertEqual(mem.messages_for(key, "new question"), [])
        self.assertEqual(mem.prune(), 1)

    def test_forget_during_an_in_flight_request_is_not_resurrected(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "first", "reply")
        gen = mem.generation(key)
        mem.forget(key)
        # The provider finally answers the request that started before /forget.
        self.assertFalse(mem.record_turn(key, "first", "late reply", expect_gen=gen))
        self.assertEqual(mem.messages_for(key, "x"), [])
        # A write with no generation guard still works (nothing to race).
        self.assertTrue(mem.record_turn(key, "later", "fresh"))

    def test_flush_refuses_a_store_a_later_start_would_reject(self):
        mem = ConversationMemory(mem_cfg(self.tmp, max_store_bytes=1500, max_conversations=1000,
                                         content_bytes_per_conversation=20000))
        self.assertEqual(mem.cfg["max_store_bytes"], 1500)
        for i in range(40):
            mem.record_turn(f"mt|!0000{i:04d}|dm", "q" * 40, "a" * 40)
        self.assertTrue(os.path.exists(mem.store_path))
        # Whatever did make it to disk must be a file a later start will accept,
        # even though the live store has since outgrown the serialized budget.
        with open(mem.store_path, encoding="utf-8") as fh:
            written = len(fh.read().encode("utf-8"))
        self.assertLess(written, 1500)
        reloaded = ConversationMemory(mem_cfg(self.tmp, max_store_bytes=1500))
        self.assertLess(reloaded.stats()["conversations"], 40)
        self.assertGreater(reloaded.stats()["conversations"], 0)
        self.assertTrue(mem.messages_for("mt|!00000039|dm", "still here"))

    def test_usage_telemetry_follows_retained_conversations(self):
        mem = ConversationMemory(mem_cfg(self.tmp, max_conversations=1))
        self.assertEqual(mem.cfg["max_conversations"], 1)
        mem.record_turn("mt|!00000001|dm", "q1", "a1")
        mem.record_usage("mt|!00000001|dm", {"prompt_tokens": 5, "completion_tokens": 5,
                                             "total_tokens": 10})
        time.sleep(0.011)
        time.sleep(0.011)
        mem.record_turn("mt|!00000002|dm", "q2", "a2")
        mem.record_usage("mt|!00000002|dm", {"prompt_tokens": 7, "completion_tokens": 7,
                                             "total_tokens": 14})
        self.assertIn("mt|!00000002|dm", mem._usage)
        self.assertNotIn("mt|!00000001|dm", mem._usage)
        self.assertTrue(mem.flush(force=True))
        reloaded = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(list(reloaded._usage), ["mt|!00000002|dm"])

    def test_eviction_order_is_exact_even_within_one_second(self):
        mem = ConversationMemory(mem_cfg(self.tmp, max_conversations=2))
        key_a, key_b, key_c = "mt|!00000001|dm", "mt|!00000002|dm", "mt|!00000003|dm"
        for key in (key_a, key_b, key_c):
            mem.record_turn(key, "q", "a")  # same second, no sleeps
        self.assertNotIn(key_a, mem._store)
        self.assertIn(key_c, mem._store)
        # Reading counts as use, so a busy conversation is not the one evicted.
        mem.messages_for(key_c, "still talking")
        mem.record_turn("mt|!00000004|dm", "q", "a")
        self.assertIn(key_c, mem._store)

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

    def test_forget_sender_is_scoped_and_structured(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.record_turn(f"mt|{MT}|dm", "private", "reply")
        mem.record_turn(f"mt|{MT}|ch1", "channel", "reply")
        mem.record_turn(f"mc|{MC}|dm", "other radio", "reply")
        # A DM /forget clears only that sender's direct-message scope on that
        # radio: not their channel history, and nobody else's on another radio.
        self.assertEqual(mem.forget_sender("mt", MT), 1)
        self.assertEqual(mem.messages_for(f"mt|{MT}|ch1", "x")[0]["content"], "channel")
        self.assertEqual(mem.messages_for(f"mc|{MC}|dm", "x")[0]["content"], "other radio")
        # An explicit scope list widens it back out.
        self.assertEqual(mem.forget_sender("mt", MT, scopes=("dm", "ch1")), 1)
        self.assertEqual(mem.stats()["conversations"], 1)
        # Matching is structured, so an id that is a prefix of another id, or a
        # channel index that looks like part of an id, cannot widen the delete.
        mem.record_turn(f"mc|{MC}|dm", "other radio again", "reply")
        mem._store["mt|!12345678|dm"] = {"turns": [{"role": "user", "content": "someone else",
                                                    "ts": "2026-01-01T00:00:00Z"}],
                                         "last_seen": "2026-01-01T00:00:00Z", "bytes": 12, "seq": 1}
        self.assertEqual(mem.forget_sender("mt", "!1234567"), 0)
        self.assertEqual(mem.forget_sender("mt", "!12345678"), 1)
        # Network may be named either way: the radio name ("meshcore") or the
        # store prefix ("mc"). Naming the wrong one must not silently match
        # nothing, so both spellings resolve to the same scope.
        self.assertEqual(mem.forget_sender("meshcore", MC), 1)
        mem.record_turn(f"mc|{MC}|dm", "other radio again", "reply")
        self.assertEqual(mem.forget_sender("mc", MC), 1)
        # Nothing for an unknown sender, and no crash on junk input.
        self.assertEqual(mem.forget_sender("mt", "!99999999"), 0)
        self.assertEqual(mem.forget_sender("meshtastic", MT), 0)
        self.assertEqual(mem.forget_sender("mt", None), 0)
        self.assertEqual(mem.forget_sender("mt", 12345), 0)
        self.assertEqual(mem.forget_sender("mt", MT, scopes=()), 0)

    def test_invalidate_sender_blocks_a_pending_first_exchange(self):
        """The /forget race on a message that was never stored yet.

        The handler invalidates before it deletes, so the case that matters is a
        sender with nothing on disk: the delete finds nothing, and only the
        generation bump can stop the answer that is still on its way.
        """
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        # generation() only reads the map, so a conversation that was never
        # written has no entry here at all. That is why the handler has to
        # invalidate by identity instead of scanning the map.
        gen = mem.generation(key)
        self.assertEqual(mem.stats()["conversations"], 0)
        self.assertEqual(mem.forget_sender("mt", MT), 0)
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        # The provider finally answers the request that started before /forget.
        mem.record_turn(key, "never asked for", "late answer", expect_gen=gen)
        self.assertEqual(mem.messages_for(key, "x"), [])
        # Scope and principal still match strictly: a prefix id and the other
        # radio must not have their generations raised.
        other = f"mc|{MC}|dm"
        other_gen = mem.generation(other)
        mem.invalidate_sender("mt", "!1234567")
        mem.invalidate_sender("mc", MT)
        self.assertEqual(mem.generation(other), other_gen)
        # A sender id that is not an accepted principal has no memory and must
        # not be able to create entries in the generation map.
        self.assertEqual(mem.invalidate_sender("mt", "whoever"), 0)
        self.assertEqual(mem.generation("mt|whoever|dm"), 0)
        self.assertEqual(mem.invalidate_sender("mt", None), 0)
        self.assertEqual(mem.invalidate_sender("mt", MT, scopes=()), 0)

    def test_invalidate_sender_is_inert_when_memory_is_disabled(self):
        """Symmetry with record_turn and messages_for.

        The router never reaches this with memory off, but the guard should not
        depend on that: a disabled instance must not record anything at all.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, enabled=False))
        self.assertFalse(mem.enabled)
        self.assertEqual(mem.invalidate_sender("mt", MT), 0)
        self.assertEqual(mem.generation(f"mt|{MT}|dm"), 0)

    def test_stranger_flood_cannot_grow_the_guard_table(self):
        """/forget from many senders who never had a conversation stays capped.

        Radio sender ids are spoofable, so a stream of /forget from ids that were
        never stored must not become a permanent per-id table. The bound is hard,
        not deferred: it holds during the flood, because a bound that only applies
        once a window has passed is not a bound against a flood.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, max_conversations=5, gen_guard_bytes=1600),
                                 clock=lambda: 1000.0)
        for i in range(5):
            mem.record_turn(f"mt|!0000000{i}|dm", "asked", "answered")
        peak = 0
        for i in range(500):
            mem.invalidate_sender("mt", f"!{i:08x}")
            peak = max(peak, mem.stats()["generation_guard_bytes"])
        # Every guard in this flood is brand new, so the ordinary budget is not
        # available to pay for them; the hard bound that holds is the ceiling.
        self.assertLessEqual(peak, 3200)
        self.assertGreater(peak, 1600)
        self.assertEqual(mem.stats()["conversations"], 5)

    def test_stranger_flood_cannot_displace_an_in_flight_guard(self):
        """The cap must never evict the guard that is currently protecting an answer.

        A /forget deletes its conversation, which turns its own guard into an
        orphan, and orphan guards are exactly what a cap wants to trim. Trimming by
        age regardless of the protection window let a stranger flood re-admit the
        reply the user had just withdrawn.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, max_conversations=2,
                                         gen_guard_bytes=20000, gen_protect_seconds=120),
                                 clock=lambda: 1000.0)
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "earlier question", "earlier answer")
        gen = mem.generation(key)
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        self.assertEqual(mem.generation(key), gen + 1)
        for i in range(200):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertEqual(mem.generation(key), gen + 1)
        # The provider finally answers the withdrawn request: still refused.
        mem.record_turn(key, "late question", "late answer", expect_gen=gen)
        self.assertEqual([t["content"] for t in mem.messages_for(key, "x")],
                         ["earlier question", "earlier answer"])

    def test_a_young_guard_survives_a_flood_its_budget_can_cover(self):
        """The case that matters operationally: a stranger flood cannot re-admit
        an answer that somebody just withdrew.

        This is the review's High finding stated as a test. A /forget deletes its
        own conversation, which turns its guard into an orphan, and orphan guards
        are exactly what a cap wants to trim. Trimming by age alone let a flood of
        /forget from ids that never had a conversation drop the one marker that was
        currently refusing a real user's in-flight answer. The budget here is sized
        to hold the flood, which is the realistic configuration.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=50000),
                                 clock=lambda: clock["t"])
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "asked", "answered")
        asked_gen = mem.generation(key)                # what the request was built against
        mem.forget_sender("mt", MT)                    # the user says /forget
        self.assertEqual(mem.messages_for(key, "x"), [])
        for i in range(500):
            clock["t"] += 0.5                          # a busy radio
            mem.invalidate_sender("mt", f"!{i:08x}")   # flood inside the protection window
        self.assertLessEqual(mem.stats()["generation_guard_bytes"], 50000)
        self.assertEqual(mem.generation(key), asked_gen + 1)
        # The provider finally answers the withdrawn request.
        mem.record_turn(key, "late", "late answer", expect_gen=asked_gen)
        self.assertEqual(mem.messages_for(key, "x"), [])

    def test_an_undersized_budget_releases_the_oldest_protected_guards(self):
        """Memory wins in the end, and it says so by choosing the oldest victims.

        A budget too small for a flood is a configuration nobody should run, but it
        must not turn into unbounded memory: past twice the budget the cap starts
        releasing protected guards, oldest first, and trims back to the budget.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=1040),
                                 clock=lambda: clock["t"])
        peak = 0
        for i in range(500):
            mem.invalidate_sender("mt", f"!{i:08x}")
            peak = max(peak, mem.stats()["generation_guard_bytes"])
        self.assertLessEqual(peak, 2080)
        self.assertGreater(peak, 1040)             # the budget really was exceeded
        # Two ways this probe can lie, and it did: the ids are formatted in hex, so
        # 500 of them run 0x00000000..0x000001f3, and the key needs the scope suffix
        # that principal_key builds. Query the bare id and generation() answers 0 for
        # every entry, which looks like total eviction instead of a working table.
        present = [i for i in range(500) if mem.generation(f"mt|!{i:08x}|dm") == 1]
        self.assertTrue(present)
        self.assertEqual(present[-1], 499)                        # newest kept
        self.assertGreater(present[0], 400)                       # oldest released
        self.assertEqual(present, list(range(present[0], 500)))
        stats = mem.stats()
        self.assertLessEqual(stats["generation_guard_bytes"], 2080)   # the ceiling holds
        self.assertGreater(stats["generation_guard_bytes"], 1040)     # budget is a target
        clock["t"] += 301                       # let the window pass, then sweep
        mem.prune()
        self.assertLessEqual(mem.stats()["generation_guard_bytes"], 1040)

    def test_a_guard_with_no_stamp_is_not_treated_as_ancient(self):
        """Unknown age is not maximum age.

        Both passes over the guard table (expiry and the byte cap) classify an
        entry with no recorded timestamp as protected. They used to disagree: the
        cap read a missing stamp as 0, i.e. as old as the clock can show, which on
        a host whose monotonic clock starts high would drop the newest guard in
        the first reclaim pass. Guards are not persisted today, so no live code
        path produces a missing stamp; the test exists so that a later change
        which does persist them cannot reintroduce the split.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=1040),
                                 clock=lambda: 1e12)
        key = f"mt|{MT}|dm"
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        del mem._gen_ts[key]                          # the entry this test is about
        for i in range(200):
            mem.invalidate_sender("mt", f"!{i:08x}")  # a flood, over the budget
        self.assertEqual(mem.generation(key), 1)
        # And the guard is still doing its job, rather than the key having been
        # dropped and reset to an unprotected zero: the withdrawn answer stays out,
        # while a fresh exchange from the same sender is stored normally.
        mem.record_turn(key, "late", "late answer", expect_gen=0)
        self.assertEqual(mem.messages_for(key, "x"), [])
        mem.record_turn(key, "asked again", "answered again")
        self.assertEqual([t["content"] for t in mem.messages_for(key, "x")],
                         ["asked again", "answered again"])
        # The "unknown age" sentinel stays a comparison value: the store this run
        # writes must stay plain JSON, so a future change that starts persisting
        # guard timestamps cannot quietly emit Infinity into the file.
        mem.flush(force=True)
        with open(mem.store_path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("Infinity", raw)
        json.loads(raw)

    def test_guard_for_a_live_conversation_outlives_the_window(self):
        """An invalidation is not swept while its conversation still exists.

        A /forget during an in-flight exchange can leave the conversation in the
        store (only an older exchange was deleted), so the generation that blocks
        the late answer must survive the expiry sweep, not just the sweep that
        drops guards for conversations that are gone.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=60), clock=lambda: clock["t"])
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "earlier question", "earlier answer")
        gen = mem.generation(key)
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        self.assertEqual(mem.generation(key), gen + 1)
        clock["t"] += 600
        mem.invalidate_sender("mt", "!00000002")     # runs the sweep
        self.assertEqual(mem.generation(key), gen + 1)
        mem.record_turn(key, "late question", "late answer", expect_gen=gen)
        self.assertEqual([t["content"] for t in mem.messages_for(key, "x")],
                         ["earlier question", "earlier answer"])

    def test_generation_guards_expire_once_the_window_has_passed(self):
        """A guard only has to outlive one provider round trip."""
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=60), clock=lambda: clock["t"])
        key = f"mt|!00000001|dm"
        self.assertEqual(mem.invalidate_sender("mt", "!00000001"), 1)
        self.assertEqual(mem.generation(key), 1)
        # Inside the window the guard still protects, so the late write is refused.
        clock["t"] += 30
        mem.invalidate_sender("mt", "!00000002")
        self.assertEqual(mem.generation(key), 1)
        # Past the window a guard for a conversation that does not exist is
        # dropped. record_turn never raises a generation itself, so a stored
        # conversation with no /forget has no guard to keep.
        clock["t"] += 61
        mem.invalidate_sender("mt", "!00000003")
        self.assertEqual(mem.generation(key), 0)
        self.assertEqual(mem.generation(f"mt|!00000002|dm"), 0)
        # An expired guard does not silently re-open the conversation it was
        # guarding: the store is still empty for that sender.
        self.assertEqual(mem.messages_for(key, "x"), [])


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

    def test_a_clamped_protection_window_is_reported(self):
        """An operator who raised protection and got it lowered has to be told.

        gen_protect_seconds is clamped below gen_guard_seconds, so a config that
        asks for a wide window silently gets a narrow one. The startup warning about
        slow provider timeouts tells the operator to raise that same setting, which
        is a loop nobody escapes unless the clamp itself is reported.
        """
        lines = []
        mem = ConversationMemory(mem_cfg(self.tmpdir, gen_guard_seconds=60,
                                         gen_protect_seconds=500), log=lines.append)
        self.assertEqual(mem.cfg["gen_guard_seconds"], 60)
        self.assertEqual(mem.cfg["gen_protect_seconds"], 59)
        notes = [line for line in lines if "gen_protect_seconds" in line]
        self.assertEqual(len(notes), 1, lines)
        self.assertIn("gen_guard_seconds", notes[0])
        # A window that already sits inside the expiry horizon gets no notice.
        quiet = []
        ConversationMemory(mem_cfg(self.tmpdir, gen_guard_seconds=300,
                                   gen_protect_seconds=120), log=quiet.append)
        self.assertEqual([line for line in quiet if "gen_protect_seconds" in line], [])

    def test_pathological_config_cannot_raise(self):
        # A malformed opt-in block must cost the operator memory, not the bot:
        # the store constructor may never raise into the startup path.
        for bad in (["not", "a", "path"], {"path": "x"}, 12345, "", "   "):
            mem = ConversationMemory(mem_cfg(self.tmpdir, store_path=bad))
            self.assertTrue(mem.store_path.endswith("conversation_memory.json"), bad)
        mem = ConversationMemory(mem_cfg(self.tmpdir, retention_days=float("inf"),
                                         max_context_tokens=float("nan"),
                                         max_turns_per_sender=None))
        self.assertEqual(mem.cfg["retention_days"], DEFAULTS["retention_days"])
        self.assertEqual(mem.cfg["max_context_tokens"], DEFAULTS["max_context_tokens"])
        self.assertEqual(mem.cfg["max_turns_per_sender"], DEFAULTS["max_turns_per_sender"])
        mem.record_turn(f"mt|{MT}|dm", "q", "a")
        self.assertEqual(len(mem.messages_for(f"mt|{MT}|dm", "x")), 2)

    def test_webui_nulls_fall_back_to_defaults(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, retention_days=None, max_context_tokens=None))
        self.assertEqual(mem.cfg["retention_days"], 7)
        self.assertEqual(mem.cfg["max_context_tokens"], 1200)


class TestRadioIdentitiesFromTheRealConstructor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="meshapi-mem-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    """Identity checks built from meshcore_core's own id builder, not hand-written ids.

    The first version of these checks only tried slugs of the wrong length, which
    is exactly why an eight-character display name slipped through review.
    """

    def _sender_id(self, prefix, name):
        from meshcore_core import MeshCoreManager
        return MeshCoreManager._sender_id(object(), prefix, name)

    def test_two_contacts_sharing_eight_chars_share_a_conversation(self):
        # Known, documented limit: the radio truncates the pubkey to eight
        # characters, so these two contacts are the same principal as far as the
        # radio can tell. The store cannot do better than the id it is given, so
        # the behaviour is pinned here and disclosed in CONFIGURATION.md rather
        # than silently trusted.
        alice = self._sender_id("deadbeef01234567", "Alice")
        bob = self._sender_id("deadbeef89abcdef", "Bob")
        self.assertEqual(alice, bob)
        key = principal_key("meshcore", alice, True)
        self.assertEqual(key, "mc|!mc-deadbeef|dm")

    def test_eight_char_channel_name_is_never_a_principal(self):
        slug = self._sender_id("", "deadbeef")
        self.assertEqual(slug, "!mc-deadbeef")
        cfg = {"include_channels": True}
        self.assertIsNone(principal_key("meshcore", slug, False, 1, cfg, verified=False))
        self.assertIsNone(principal_key("meshcore", slug, False, 1, cfg, verified=False))

    def test_forget_cannot_wipe_a_different_scope_sharing_an_id(self):
        # The radio hands a DM principal and a channel name the same string; the
        # store keeps them in different scopes and a DM forget must not reach
        # across, which the old substring match did.
        mem = ConversationMemory(mem_cfg(self.tmp))
        mem.record_turn("mc|!mc-deadbeef|dm", "my bank pin is 1234", "ok")
        mem.record_turn("mc|!mc-deadbeef|ch1", "channel chatter", "ok")
        self.assertEqual(mem.forget_sender("meshcore", "!mc-deadbeef"), 1)
        self.assertEqual(mem.messages_for("mc|!mc-deadbeef|ch1", "x")[0]["content"],
                         "channel chatter")
        self.assertEqual(mem.messages_for("mc|!mc-deadbeef|dm", "x"), [])

    def test_forget_does_not_leave_usage_for_a_forgotten_conversation(self):
        mem = ConversationMemory(mem_cfg(self.tmp))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "q", "a")
        gen = mem.generation(key)
        mem.forget(key)
        mem.record_usage(key, {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                         expect_gen=gen)
        self.assertEqual(mem.stats()["last_usage"], {})
        mem.flush(force=True)
        reloaded = ConversationMemory(mem_cfg(self.tmp))
        self.assertEqual(reloaded.stats()["last_usage"], {})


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


class TestGuardLifetimeUnderPressure(unittest.TestCase):
    """The guard that refuses a late answer has to survive what the cap does.

    Every check here is about the same failure from a different side: the
    generation guard is a privacy guarantee held in a capped table, and the
    pressure on that table comes from other people's traffic.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_a_flood_after_the_forget_cannot_evict_the_guard_of_an_open_request(self):
        """The order of a flood is not a defence, and a budget is not a knob.

        The order that matters is the one a reviewer found: the user sends /forget
        while a provider call is open, and a stranger flood arrives *after* that.
        Age ordering then puts the user's guard first in the eviction queue,
        because it is the oldest guard in the table and it is exactly the guard
        whose provider call is still running. A byte budget smaller than the flood
        drops the one entry that is refusing an answer on its way, and the
        withdrawn exchange is stored again.

        The exemption that holds is "a provider call for this conversation is open
        right now", counted where the generation is read. A /forget does not open a
        provider call, so a flood cannot inflate it and no flood size can beat it.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=1040),
                                 clock=lambda: clock["t"])
        key = f"mt|{MT}|dm"
        # The user asks something; the app reads the generation and the provider
        # call starts.
        mem.begin_request(key)
        asked_gen = mem.generation(key)
        self.assertEqual(asked_gen, 0)
        # The user changes their mind and sends /forget mid-flight.
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        self.assertEqual(mem.generation(key), asked_gen + 1)
        # Strangers flood the bot after the /forget, all at the same instant, so
        # the user's guard is the oldest in the table and the first victim of the
        # byte cap.
        for i in range(300):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertGreater(mem.stats()["generation_guard_bytes"], 2080 - 94)
        # The provider finally answers the request that started before /forget.
        self.assertFalse(mem.record_turn(key, "asked", "late answer", expect_gen=asked_gen))
        self.assertEqual(mem.messages_for(key, "x"), [])
        # The exemption is a count, not a free pass: once the request closes, the
        # guard is an ordinary old guard and the next flood releases it.
        mem.end_request(key)
        self.assertEqual(mem.inflight_count(), 0)
        for i in range(300, 600):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertEqual(mem.generation(key), 0)

    def test_the_in_flight_table_is_bounded_by_concurrency_not_by_traffic(self):
        """A /forget flood must not grow the table that protects the flood's victims.

        If the exemption were recorded per /forget (or per id seen), an attacker
        could make it bigger at will, which is the resource the cap exists to
        bound. Only an open provider request counts, and the number of those is
        capped by the app's own worker count.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=1040),
                                 clock=lambda: clock["t"])
        for i in range(400):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertEqual(mem.inflight_count(), 0)
        self.assertEqual(len(mem._inflight), 0)

    def test_an_unbalanced_in_flight_count_stops_counting_after_the_window(self):
        """A request thread that died must not pin a guard for the life of the run.

        begin_request() and end_request() are a pair, and a pair that never closes
        is a bug somewhere else. The sweep stops honouring a count that is older
        than the longest span anything can still be in flight, so the worst case of
        a leak is a guard that outlives its window, not a permanent one.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=60,
                                         gen_protect_seconds=30, gen_guard_bytes=1040),
                                 clock=lambda: clock["t"])
        key = f"mt|{MT}|dm"
        mem.begin_request(key)
        self.assertEqual(mem.invalidate_sender("mt", MT), 1)
        clock["t"] += 30                      # inside the window: still exempt
        for i in range(60):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertEqual(mem.generation(key), 1)
        self.assertEqual(mem.inflight_count(), 1)
        clock["t"] += 61                      # no request can still be open
        for i in range(60, 300):
            mem.invalidate_sender("mt", f"!{i:08x}")
        self.assertEqual(mem.inflight_count(), 0)
        self.assertEqual(mem.generation(key), 0)

    def test_the_ceiling_releases_only_as_many_guards_as_the_budget_needs(self):
        """Over-eviction spends privacy guarantees the budget never asked for.

        The reclaim pass used to estimate how many guards to drop from a fixed
        per-entry cost and then drop that many. When a real entry costs more than
        the estimate, the estimate names too many victims, and each victim is a
        withdrawn conversation that stops being refused. The table is built under a
        generous budget and the budget is tightened once, so a single sweep makes
        the decision and the outcome is a number this test can name: 300 guards at
        94 accounted bytes down to a 1040 byte budget means a 2080 byte ceiling, 22
        entries fit, 23 do not, and the sweep must stop there.
        """
        clock = {"t": 1000.0}
        mem = ConversationMemory(mem_cfg(self.tmp, gen_guard_seconds=300,
                                         gen_protect_seconds=120, gen_guard_bytes=16 * 1024 * 1024),
                                 clock=lambda: clock["t"])
        for i in range(300):
            mem.invalidate_sender("mt", f"!{i:08x}")
        # The budget counts an entry as 64 bytes plus 2 per character of the key.
        cost = 64 + 2 * len("mt|!00000000|dm")
        self.assertEqual(cost, 94)
        self.assertEqual(mem.stats()["generation_guard_bytes"], 300 * cost)
        mem.cfg["gen_guard_bytes"] = 1040
        mem.prune()
        stats = mem.stats()
        self.assertEqual(stats["generation_guard_bytes"], 22 * cost)
        self.assertLessEqual(stats["generation_guard_bytes"], 2 * 1040)
        self.assertGreater(stats["generation_guard_bytes"] + cost, 2 * 1040)
        kept = [i for i in range(300) if mem.generation(f"mt|!{i:08x}|dm") == 1]
        self.assertEqual(len(kept), 22)
        self.assertEqual(kept[-1], 299)                    # newest always kept
        self.assertEqual(kept, list(range(kept[0], 300)))  # oldest released

    def test_an_expired_conversation_is_not_resurrected_by_the_next_exchange(self):
        """What reading refuses, writing must not quietly restore.

        Retention is checked when a conversation is replayed, so an expired
        conversation never reaches the prompt. It used to still be in the store,
        and the next exchange appended to it: the answer to the new question was
        stored with the expired history attached, and the following request saw
        both.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, retention_days=1))
        key = f"mt|{MT}|dm"
        mem.record_turn(key, "old question", "old answer")
        entry = mem._store[key]
        for turn in entry["turns"]:
            turn["ts"] = "2020-01-01T00:00:00Z"
        entry["last_seen"] = "2020-01-01T00:00:00Z"
        self.assertEqual(mem.messages_for(key, "new question"), [])
        self.assertTrue(mem.record_turn(key, "new question", "new answer"))
        self.assertEqual([t["content"] for t in mem.messages_for(key, "x")],
                         ["new question", "new answer"])
        self.assertEqual(len(mem._store[key]["turns"]), 2)
        # Nothing expired is left waiting in the store to be swept later.
        self.assertEqual(mem.prune(), 0)

    def test_an_exchange_larger_than_the_conversation_budget_destroys_nothing(self):
        """Refusing to store an oversized exchange is not a licence to trim.

        An exchange bigger than the whole per-conversation budget cannot be stored.
        The code that noticed this used to store the trimmed result anyway, which is
        an entry with no turns in it: it occupies one of the max_conversations slots
        so a real sender can be evicted for an empty record, and when the entry
        already held a conversation the trim destroyed that conversation on the way
        to storing nothing.
        """
        mem = ConversationMemory(mem_cfg(self.tmp, content_bytes_per_conversation=200,
                                         max_conversations=2))
        key = f"mt|{MT}|dm"
        other = "mt|!00000002|dm"
        mem.record_turn(key, "small question", "small answer")
        self.assertFalse(mem.record_turn(key, "q" * 2000, "a" * 2000))
        self.assertEqual([t["content"] for t in mem.messages_for(key, "x")],
                         ["small question", "small answer"])
        # A brand new sender with an oversized exchange leaves no trace at all.
        self.assertFalse(mem.record_turn(other, "q" * 2000, "a" * 2000))
        self.assertNotIn(other, mem._store)
        self.assertEqual(mem.stats()["conversations"], 1)
        self.assertTrue(all(entry["turns"] for entry in mem._store.values()))
        # The slot that would have been taken by an empty record is still usable.
        mem.record_turn(other, "second question", "second answer")
        self.assertEqual(mem.stats()["conversations"], 2)
        self.assertEqual([t["content"] for t in mem.messages_for(other, "x")],
                         ["second question", "second answer"])


class TestBooleanSwitches(unittest.TestCase):
    """The two memory switches are read as booleans, not as truthiness.

    bool("false") is True in Python. An operator who hand-edits "false" into
    config.json means off, and a truthy read would start remembering conversations
    they refused, which is the setting with the least room for surprise: it decides
    whether a file of past conversations exists on the machine at all. A quoted value
    falls back to the documented default, and says so once per bad spelling rather
    than once per message.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_quoted_false_does_not_enable_channel_memory(self):
        for bad in ("false", "False", 0, [], "no"):
            self.assertIsNone(
                principal_key("meshtastic", MT, False, 0, {"include_channels": bad}),
                bad)

    def test_quoted_true_does_not_enable_channel_memory_either(self):
        # Not a boolean, so the documented default stands. Silently honouring
        # "true" would leave the same config file meaning different things
        # depending on whose parser read it.
        self.assertIsNone(principal_key("meshtastic", MT, False, 0,
                                        {"include_channels": "true"}))

    def test_real_booleans_are_honoured(self):
        self.assertEqual(
            principal_key("meshtastic", MT, False, 0, {"include_channels": True}),
            f"mt|{MT}|ch0")
        self.assertIsNone(principal_key("meshtastic", MT, False, 0,
                                       {"include_channels": False}))

    def test_quoted_false_does_not_enable_the_store(self):
        mem = ConversationMemory(mem_cfg(self.tmpdir, enabled="false"))
        self.assertIs(mem.enabled, False)

    def test_bad_switch_is_reported_once_per_spelling(self):
        import io
        import contextlib
        from conversation_memory import _WARNED_BOOLS
        _WARNED_BOOLS.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for _ in range(5):
                principal_key("meshtastic", MT, False, 0, {"include_channels": "false"})
            principal_key("meshtastic", MT, False, 0, {"include_channels": 1})
        lines = [line for line in buf.getvalue().splitlines() if "include_channels" in line]
        self.assertEqual(len(lines), 2, buf.getvalue())
        _WARNED_BOOLS.clear()


if __name__ == "__main__":
    unittest.main()
