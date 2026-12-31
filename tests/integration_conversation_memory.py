"""End-to-end check of conversation memory through the real MESH-API routing path.

This is not a unit test of a helper: it imports mesh-api.py, feeds a message to
``parse_incoming_text`` exactly as the radio pipeline does, and inspects the HTTP
body that the app actually POSTs to an OpenAI-compatible endpoint. Every check
that claims isolation *requires* a request to have been sent: an assertion that
passes because nothing was POSTed proves nothing, so channel checks configure a
channel agent and then fail loudly if the request never arrives.

    python tests/integration_conversation_memory.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import conversation_memory      # noqa: E402  (needs ROOT on the path)

received = []
pause = threading.Event()      # set to make the provider stall
paused = threading.Event()     # set by the handler once it is stalled
resume = threading.Event()     # released by the test


class FakeAI(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if pause.is_set():
            paused.set()
            resume.wait(20)
        received.append(body)
        turn = len(received)
        payload = {
            "choices": [{"message": {"content": f"answer {turn}"}}],
            "usage": {"prompt_tokens": 120 + 40 * turn, "completion_tokens": 7,
                      "total_tokens": 127 + 40 * turn},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def base_cfg(rundir, port, **memory):
    mem = {"enabled": True, "store_path": os.path.join(rundir, "data", "conversation_memory.json"),
           "retention_days": 7, "max_context_tokens": 400,
           # Generous for the flood check below: 1000 stranger guards must fit, so
           # the check measures whether a flood displaces a real sender's guard
           # rather than whether the byte cap works (that is pinned separately,
           # with a deliberately small budget).
           "gen_guard_seconds": 60, "gen_protect_seconds": 30, "gen_guard_bytes": 20000}
    mem.update(memory)
    return {
        "ai_provider": "openai_compatible",
        "openai_compatible_url": f"http://127.0.0.1:{port}/v1",
        "openai_compatible_api_key": "test-key-not-a-secret",
        "openai_compatible_model": "test-model",
        "openai_compatible_timeout": 10,
        "meshtastic_enabled": False,
        "meshcore": {"enabled": False},
        "webui": {"host": "127.0.0.1", "auth": {"enabled": False}},
        "reply_in_channels": True,
        "ai_respond_on_longfast": True,
        "channel_agents": {"1": {"agent": "ai"}},
        "memory": mem,
    }


def write_config(rundir, port, cfg_over=None):
    src = os.path.join(ROOT, "commands_config.json")
    dst = os.path.join(rundir, "commands_config.json")
    commands = {"commands": []}
    if os.path.exists(src):
        with open(src, encoding="utf-8") as handle:
            commands = json.load(handle)
    for entry in commands.get("commands", []):
        if str(entry.get("command", "")).lower() == "/ask":
            entry.setdefault("ai_prompt", "{user_input}")
            break
    else:
        commands.setdefault("commands", []).append(
            {"command": "/ask", "description": "Ask the AI", "ai_prompt": "{user_input}"})
    with open(dst, "w", encoding="utf-8") as handle:
        json.dump(commands, handle, indent=2)
    cfg = base_cfg(rundir, port)
    for key, value in (cfg_over or {}).items():
        if value is None:
            cfg.pop(key, None)
        elif isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)   # nested block: change only the keys named
        else:
            cfg[key] = value
    with open(os.path.join(rundir, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def roles(body):
    return [m["role"] for m in body["messages"]]


def main():
    rundir = tempfile.mkdtemp(prefix="meshapi-it-memory-")
    os.makedirs(os.path.join(rundir, "data"), exist_ok=True)
    port = free_port()
    write_config(rundir, port)

    server = HTTPServer(("127.0.0.1", port), FakeAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    os.chdir(rundir)
    sys.path.insert(0, ROOT)
    app = __import__("mesh-api")

    checks = []

    def check(name, ok, detail=""):
        checks.append((name, ok, detail))
        print(("PASS  " if ok else "FAIL  ") + name + (f"   {detail}" if detail else ""))

    def dm(text, node="!11223344"):
        received.clear()
        reply = app.parse_incoming_text(text, node, True, 0, network="meshtastic")
        return reply, (received[-1] if received else None)

    def ch(text, node="!11223344", channel=1):
        received.clear()
        reply = app.parse_incoming_text(text, node, False, channel, network="meshtastic")
        return reply, (received[-1] if received else None)

    # The feature is opt-in and must be off in a stock install.
    stock = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    check("stock config.json does not enable memory", "memory" not in stock or
          not stock.get("memory", {}).get("enabled"))

    # A caller cannot name a conversation scope directly.
    try:
        app.get_ai_response("x", memory_key="mt|!11223344|dm")
        check("get_ai_response accepts no raw memory_key", False, "keyword was accepted")
    except TypeError as exc:
        check("get_ai_response accepts no raw memory_key", "memory_key" in str(exc), str(exc))

    # 1. First DM from a node: one-shot payload, exactly as before.
    reply1, body1 = dm("What is the tallest building?")
    check("first DM reply came back", reply1 == "answer 1", f"reply={reply1!r}")
    check("first request has no history", body1 and roles(body1) == ["system", "user"],
          f"roles={roles(body1) if body1 else None}")

    # 2. Follow-up from the same node: the earlier exchange must be replayed.
    _reply2, body2 = dm("How tall is it?")
    contents2 = [m["content"] for m in body2["messages"]]
    check("second request replays the first exchange",
          roles(body2) == ["system", "user", "assistant", "user"], f"roles={roles(body2)}")
    check("replayed text is the real first exchange",
          "What is the tallest building?" in contents2[1] and contents2[2] == "answer 1",
          f"contents={contents2[1:3]}")
    stats = app.conversation_memory.stats()
    check("model answer recorded in the store",
          stats["conversations"] == 1 and stats["turns"] == 4,
          json.dumps({"conversations": stats["conversations"], "turns": stats["turns"]}))
    check("usage captured as telemetry from the provider",
          stats["last_usage"].get("mt|!11223344|dm", {}).get("source") == "provider",
          json.dumps(stats["last_usage"]))
    check("state file written where config said",
          os.path.exists(app.conversation_memory.store_path), app.conversation_memory.store_path)

    # 3. A different node must not see the first node's conversation.
    _r3, body3 = dm("What was I just asking?", node="!00000002")
    check("other node gets no history", body3 and roles(body3) == ["system", "user"],
          f"roles={roles(body3) if body3 else None}")

    # 4. A call that is not handling a message must stay stateless even though it
    #    runs on the same thread that just served a DM. This is the leak the
    #    thread-local context used to allow.
    received.clear()
    raw = app.get_ai_response("who is the prime minister of norway?")
    check("context-free call still reaches the model", bool(received), f"reply={raw!r}")
    if received:
        blob = json.dumps(received[-1]["messages"])
        check("context-free call carries no DM history",
              roles(received[-1]) == ["system", "user"] and "tallest building" not in blob,
              f"roles={roles(received[-1])} blob={blob[:120]}")
    check("context-free call records nothing",
          app.conversation_memory.stats()["turns"] == 6   # 2 DM + 1 other-node DM, unchanged
          and "mt|!11223344|dm" in app.conversation_memory._store
          and len(app.conversation_memory.messages_for("mt|!11223344|dm", "x")) == 4,
          json.dumps(app.conversation_memory.stats()))

    # 5. Channel with an agent and channel memory off: the request must be sent,
    #    and it must carry no history of the private conversation.
    _r5, body5 = ch("anything on the channel?")
    check("channel agent request was actually sent", bool(body5), "no request recorded")
    if body5:
        check("channel message gets no history while include_channels is off",
              roles(body5) == ["system", "user"], f"roles={roles(body5)}")
        check("private DM text absent from that channel request",
              "tallest building" not in json.dumps(body5["messages"]),
              json.dumps(body5["messages"])[:160])

    # 6. With channels opted in, the channel gets its own memory and still no DM.
    app.conversation_memory.cfg["include_channels"] = True
    _r6a, body6a = ch("channel question one")
    check("channel scope now records a conversation",
          app.conversation_memory.messages_for("mt|!11223344|ch1", "x") != [],
          json.dumps(list(app.conversation_memory._store)))
    _r6b, body6b = ch("channel question two")
    check("second channel request replays the channel exchange",
          body6b and roles(body6b) == ["system", "user", "assistant", "user"],
          f"roles={roles(body6b) if body6b else None}")
    if body6b:
        blob = json.dumps(body6b["messages"])
        check("channel replay contains only channel text",
              "channel question one" in blob and "tallest building" not in blob, blob[:200])
    _r6c, body6c = dm("back to the DM please")
    check("DM request does not gain channel turns",
          body6c and "channel question one" not in json.dumps(body6c["messages"]),
          json.dumps(body6c["messages"])[:200] if body6c else "no request")

    # 7. A custom ai_prompt command in the same DM carries the DM context.
    _r7, body7 = dm("/ask one more thing")
    check("custom ai_prompt command reached the model", bool(body7), "no request recorded")
    check("custom ai_prompt command reuses the DM conversation",
          body7 and "assistant" in roles(body7), f"roles={roles(body7) if body7 else None}")

    # 8. /forget on a shared channel is refused: the sender id there is not an
    #    authenticated identity, and the reply would confirm history exists.
    reply8, _b8 = ch("/forget")
    check("/forget refused on a channel", "direct message" in (reply8 or "").lower(),
          f"reply={reply8!r}")

    # 9. /forget from a DM clears that sender, acknowledges without counts.
    reply9, _b9 = dm("/forget")
    check("/forget from a DM clears only that sender",
        app.conversation_memory.messages_for("mt|!11223344|dm", "x") == []
        and app.conversation_memory.messages_for("mt|!00000002|dm", "x") != [],
        f"reply={reply9!r}")
    check("/forget acknowledgement carries no counts",
          reply9 is not None and not any(d.isdigit() for d in reply9), f"reply={reply9!r}")
    _r9b, body9b = dm("and now?")
    check("after /forget the conversation starts over",
          body9b and roles(body9b) == ["system", "user"], f"roles={roles(body9b) if body9b else None}")

    # 10. /forget while the provider is still answering must not be undone by the
    #     late write from the in-flight request.
    dm("question that will be forgotten mid-flight")
    key = "mt|!11223344|dm"
    gen_before = app.conversation_memory.generation(key)
    pause.set()
    worker = threading.Thread(target=lambda: app.parse_incoming_text(
        "stalled question", "!11223344", True, 0, network="meshtastic"), daemon=True)
    worker.start()
    paused.wait(10)
    app.parse_incoming_text("/forget", "!11223344", True, 0, network="meshtastic")
    resume.set()
    worker.join(15)
    pause.clear()
    paused.clear()
    resume.clear()
    check("late answer cannot resurrect forgotten history",
          app.conversation_memory.messages_for(key, "x") == []
          and app.conversation_memory.generation(key) != gen_before,
          json.dumps(app.conversation_memory.messages_for(key, "x")))

    # 10b. The same race on a sender's very first message: nothing is on disk
    #      yet, so the generation bump is the only thing that can honour the
    #      request, and the reply must not reveal that nothing had been stored.
    key10 = "mt|!00000003|dm"
    app.conversation_memory.forget_sender("mt", "!00000003")
    pause.set()
    worker10 = threading.Thread(target=lambda: app.parse_incoming_text(
        "first ever message, then instantly forgotten", "!00000003", True, 0,
        network="meshtastic"), daemon=True)
    worker10.start()
    paused.wait(10)
    reply10 = app.parse_incoming_text("/forget", "!00000003", True, 0, network="meshtastic")
    resume.set()
    worker10.join(15)
    pause.clear()
    paused.clear()
    resume.clear()
    check("a first exchange forgotten mid-flight is never stored",
          app.conversation_memory.messages_for(key10, "x") == [],
          json.dumps(app.conversation_memory.messages_for(key10, "x")))
    check("/forget says the same thing whether or not history existed",
          reply10 is not None and "cleared" in reply10.lower()
          and not any(d.isdigit() for d in reply10)
          and "nothing" not in reply10.lower(),
          f"reply={reply10!r}")

    # 11. The idle sweep the monitor thread runs is safe on an empty and a
    #     populated store.
    check("idle prune sweep is safe", app.conversation_memory.prune() >= 0)

    # 12. A stream of /forget from senders who never had a conversation must not
    #     leave a permanent table behind. On an open install radio sender ids are
    #     spoofable, so this is a remote vector, and it goes through the real
    #     router rather than the store API.
    for i in range(1000):
        app.parse_incoming_text("/forget", f"!{i:08x}", True, 0, network="meshtastic")
    stats = app.conversation_memory.stats()
    budget = app.conversation_memory.cfg["gen_guard_bytes"]
    # Everything in this flood was raised seconds ago, so it is all inside the
    # protection window and none of it is offered up to the ordinary budget. The
    # bound that holds here is the ceiling; the budget is enforced once entries
    # are allowed to age out, which the next check shows.
    ceiling = budget * conversation_memory._GEN_GUARD_CEILING_FACTOR
    check("a flood of /forget from strangers stays bounded",
          stats["generation_guard_bytes"] <= ceiling,
          f"guards={stats['generation_guards']} "
          f"bytes={stats['generation_guard_bytes']} ceiling={ceiling} budget={budget}")
    # 12b. The consequence of the flood, end to end: a real sender says /forget
    #      while the provider is still answering, and 1000 stranger /forget
    #      commands arrive inside that window. A cap that evicted guards purely by
    #      age dropped this sender's marker (its conversation had just been
    #      deleted, which makes it an orphan) and the withdrawn answer was stored.
    key11 = "mt|!000000ab|dm"
    app.conversation_memory.forget_sender("mt", "!000000ab")
    gen11 = app.conversation_memory.generation(key11)
    pause.set()
    worker11 = threading.Thread(target=lambda: app.parse_incoming_text(
        "question withdrawn under a flood", "!000000ab", True, 0, network="meshtastic"),
        daemon=True)
    worker11.start()
    paused.wait(10)
    for i in range(1000):
        app.parse_incoming_text("/forget", f"!{0x1000 + i:08x}", True, 0, network="meshtastic")
    app.parse_incoming_text("/forget", "!000000ab", True, 0, network="meshtastic")
    resume.set()
    worker11.join(15)
    pause.clear()
    paused.clear()
    resume.clear()
    check("a stranger flood cannot re-admit a withdrawn answer",
          app.conversation_memory.messages_for(key11, "x") == []
          and app.conversation_memory.generation(key11) > gen11,
          json.dumps(app.conversation_memory.stats()) + " "
          + json.dumps(app.conversation_memory.messages_for(key11, "x")))
    stats2 = app.conversation_memory.stats()
    check("the guard table still fits its ceiling after the second flood",
          stats2["generation_guard_bytes"] <= ceiling,
          json.dumps(stats2))
    # Age the entries out and let the idle sweep reclaim them: now the configured
    # budget itself is what the table comes back to.
    original = app.conversation_memory._clock
    app.conversation_memory._clock = lambda: original() + 3600
    try:
        app.conversation_memory.prune()
    finally:
        app.conversation_memory._clock = original
    stats2b = app.conversation_memory.stats()
    check("an aged-out guard table comes back down to its configured budget",
          stats2b["generation_guard_bytes"] <= budget,
          json.dumps(stats2b))

    # 12d. The same flood in the other order, which is the one that breaks an
    #      age-based exemption: the user says /forget while the provider is
    #      answering, and the stranger flood arrives *after* that. The victim's
    #      guard is then the oldest in the table, so a cap that respects the
    #      protection window only by age releases it first, and the withdrawn
    #      answer is stored again. Nothing the flood can do changes the fact that
    #      this conversation has a provider request open, which is the property the
    #      guard is exempt on.
    key12d = "mt|!000000ac|dm"
    gen12d = app.conversation_memory.generation(key12d)
    pause.set()
    worker12d = threading.Thread(target=lambda: app.parse_incoming_text(
        "withdrawn first, then flooded", "!000000ac", True, 0, network="meshtastic"),
        daemon=True)
    worker12d.start()
    paused.wait(10)
    app.parse_incoming_text("/forget", "!000000ac", True, 0, network="meshtastic")
    for i in range(1000):
        app.parse_incoming_text("/forget", f"!{0x3000 + i:08x}", True, 0, network="meshtastic")
    resume.set()
    worker12d.join(15)
    pause.clear()
    paused.clear()
    resume.clear()
    stats12d = app.conversation_memory.stats()
    check("a flood that arrives after the /forget cannot re-admit the withdrawn answer",
          app.conversation_memory.messages_for(key12d, "x") == []
          and app.conversation_memory.generation(key12d) > gen12d,
          json.dumps(stats12d) + " " + json.dumps(app.conversation_memory.messages_for(key12d, "x")))
    check("the guard table still fits its ceiling with an open request held out of it",
          stats12d["generation_guard_bytes"] <= ceiling and stats12d["open_requests"] == 0,
          json.dumps(stats12d))

    # 12c. An undersized byte budget must still stop somewhere, and it must pay
    #      for that headroom with the guards that are worth least. Small budget,
    #      real store object, real clock.
    tight = conversation_memory.ConversationMemory(
        {"enabled": True, "store_path": os.path.join(rundir, "data", "tight_memory.json"),
         "gen_guard_seconds": 300, "gen_protect_seconds": 120, "gen_guard_bytes": 1040})
    peak = 0
    for i in range(500):
        tight.invalidate_sender("mt", f"!{i:08x}")
        peak = max(peak, tight.stats()["generation_guard_bytes"])
    stats3 = tight.stats()
    newest = tight.generation("mt|!000001f3|dm")     # the last guard raised
    oldest = tight.generation("mt|!00000000|dm")     # the first guard raised
    check("an undersized budget stops at its ceiling and releases the oldest guards",
          1040 < peak <= 2080 and 1040 < stats3["generation_guard_bytes"] <= 2080
          and newest == 1 and oldest == 0,
          json.dumps({"peak": peak, **stats3, "newest": newest, "oldest": oldest}))

    reply_flood, _bf = dm("/forget")
    check("the flood did not change what /forget says to a real sender",
          reply_flood is not None and "cleared" in reply_flood.lower()
          and "could not be written" not in reply_flood,
          f"reply={reply_flood!r}")

    # 13. A second install with memory off must not intercept /forget and must not
    #     open a store at all.
    rundir2 = tempfile.mkdtemp(prefix="meshapi-it-memory-off-")
    os.makedirs(os.path.join(rundir2, "data"), exist_ok=True)
    port2 = free_port()
    write_config(rundir2, port2, {"memory": {"enabled": False}})
    server2 = HTTPServer(("127.0.0.1", port2), FakeAI)
    threading.Thread(target=server2.serve_forever, daemon=True).start()
    app2 = None
    try:
        os.chdir(rundir2)
        sys.modules.pop("mesh-api", None)
        app2 = __import__("mesh-api")
        check("memory-off install has no store object", app2.conversation_memory is None,
              repr(app2.conversation_memory))
        received.clear()
        reply_off = app2.parse_incoming_text("/forget", "!11223344", True, 0, network="meshtastic")
        check("memory-off install does not answer /forget as a built-in",
              "stored" not in (reply_off or "").lower() and "Cleared" not in (reply_off or ""),
              f"reply={reply_off!r}")
    except Exception as exc:  # noqa: BLE001
        check("memory-off install imports cleanly", False, f"{exc.__class__.__name__}: {exc}")
    finally:
        server2.shutdown()
        if app2 is not None:
            try:
                app2.conversation_memory and app2.conversation_memory.flush()
            except Exception:
                pass
    sys.modules.pop("mesh-api", None)
    os.chdir(ROOT)
    time.sleep(0.1)

    # ---- the startup warning that pairs the guard window with provider timeouts ----
    # gen_protect_seconds and the provider timeouts are separate settings, and the
    # guard guarantee only holds while the window outlasts the slowest reply. The
    # warning is the operator's only notice of the mismatch, so which provider it
    # names matters.
    class _Window:
        # The check reads the two guard windows the way the constructor leaves
        # them: protection is always below expiry, and the warning has to name
        # both because raising only the first is not achievable on its own.
        cfg = {"gen_protect_seconds": 120, "gen_guard_seconds": 300}

    _TIMEOUT_ATTRS = ("OPENAI_COMPAT_TIMEOUT", "GROK_TIMEOUT", "OPENROUTER_TIMEOUT",
                      "GROQ_TIMEOUT", "DEEPSEEK_TIMEOUT", "MISTRAL_TIMEOUT")
    saved = {name: getattr(app, name) for name in _TIMEOUT_ATTRS}
    saved["AI_ENDPOINTS"] = app.AI_ENDPOINTS
    saved["info_print"] = app.info_print
    printed = []
    try:
        app.info_print = printed.append
        app.AI_ENDPOINTS = {}
        for name in _TIMEOUT_ATTRS:
            setattr(app, name, 60)
        app.OPENAI_COMPAT_TIMEOUT, app.GROK_TIMEOUT = 300, 500
        app._memory_guard_timeout_check(_Window())
        warned = [line for line in printed if "conversation memory" in line]
        check("the timeout warning names the slowest provider, not the first slow one",
              len(warned) == 1 and "grok_timeout" in warned[0] and "500s" in warned[0]
              and "at least 500" in warned[0],
              f"warned={warned}")
        printed.clear()
        app.OPENAI_COMPAT_TIMEOUT, app.GROK_TIMEOUT = 60, 30
        app._memory_guard_timeout_check(_Window())
        check("the timeout warning stays quiet when every provider answers inside the window",
              not [line for line in printed if "conversation memory" in line],
              f"printed={printed}")
        printed.clear()
        app.AI_ENDPOINTS = {"fast": {"model": "m"}, "slow": {"model": "m", "timeout": 400}}
        app._memory_guard_timeout_check(_Window())
        warned = [line for line in printed if "conversation memory" in line]
        check("a named endpoint timeout is covered by the warning too",
              len(warned) == 1 and "endpoint slow" in warned[0] and "400s" in warned[0],
              f"warned={warned}")
        printed.clear()
        # A fractional timeout is legal (requests takes a float) and a value just
        # over the window is exactly the case the warning exists for.
        app.AI_ENDPOINTS = {}
        app.OPENAI_COMPAT_TIMEOUT = 120.75
        app._memory_guard_timeout_check(_Window())
        warned = [line for line in printed if "conversation memory" in line]
        check("a fractional timeout just over the window still warns",
              len(warned) == 1 and "120.75s" in warned[0],
              f"warned={warned}")
        printed.clear()
        app.OPENAI_COMPAT_TIMEOUT, app.GROK_TIMEOUT = 60, 300
        app._memory_guard_timeout_check(_Window())
        warned = [line for line in printed if "conversation memory" in line]
        # gen_protect_seconds is clamped below gen_guard_seconds, so naming only
        # the protection window would send the operator to a setting that the
        # constructor quietly lowers back down.
        check("the warning names both guard windows",
              len(warned) == 1 and "gen_protect_seconds" in warned[0]
              and "gen_guard_seconds" in warned[0] and "300" in warned[0],
              f"warned={warned}")
    except Exception as exc:  # noqa: BLE001
        check("the timeout warning works", False, f"{exc.__class__.__name__}: {exc}")
    finally:
        for name, value in saved.items():
            setattr(app, name, value)

    # The same rule checked where it actually matters: at startup, in a real process,
    # reading a config a person edited by hand. In-process calls cannot show that the
    # gate runs during import, nor that a quoted value is survivable rather than fatal.
    boot_dir = tempfile.mkdtemp(prefix="meshapi-boot-memory-")
    with open(os.path.join(boot_dir, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"meshtastic_enabled": False, "meshcore": {"enabled": False},
                   "memory": {"enabled": "false", "include_channels": "true"}}, fh, indent=2)
    boot = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, %r); m = __import__('mesh-api'); "
         "print('BOOTMEM store', m.conversation_memory, 'flag', m._memory_enabled_flag())"
         % ROOT],
        cwd=boot_dir, capture_output=True, text=True, timeout=180)
    boot_out = boot.stdout + boot.stderr
    check("a quoted memory switch boots quietly off, named once, with no store",
          boot.returncode == 0 and "Traceback" not in boot_out
          and "memory.enabled must be true or false; using false" in boot_out
          and "BOOTMEM store None flag False" in boot_out,
          f"rc={boot.returncode} warns={[l for l in boot_out.splitlines() if 'memory.' in l][:3]} "
          f"last={(boot.stdout.strip().splitlines() or [''])[-1]!r}")
    shutil.rmtree(boot_dir, ignore_errors=True)

    # The settings page. There is no browser in this suite, so these are source pins
    # on the page the app serves: both switches exist, are wired in both directions,
    # and saving the form cannot delete the memory keys the form does not show. The
    # defaults are pinned against the code's own reading of the config so the two
    # cannot drift apart.
    src = open(os.path.join(ROOT, "mesh-api.py"), encoding="utf-8").read()
    memory_mod = __import__("conversation_memory")
    for cid in ("cfg_memory_enabled", "cfg_memory_include_channels"):
        check(f"settings page carries {cid}",
              f'<input type="checkbox" id="{cid}">' in src
              and f"setCfgVal('{cid}'" in src and f"cfgVal('{cid}')" in src)
    check("the form shows both switches at the default the code uses",
          "mem.enabled === true" in src and "mem.include_channels === true" in src
          and memory_mod.DEFAULTS["enabled"] is False
          and memory_mod.DEFAULTS["include_channels"] is False)
    check("saving the form keeps memory keys it has no field for",
          "cfg.memory = Object.assign({}, (_loadedConfig && _loadedConfig.memory) || {}" in src)
    check("the shipped config writes the switches as real booleans",
          isinstance(stock.get("memory", {}).get("enabled"), bool)
          and isinstance(stock.get("memory", {}).get("include_channels"), bool),
          repr({k: stock.get("memory", {}).get(k)
                for k in ("enabled", "include_channels")}))

    # A quoted "false" has to mean off. This one is checked at the startup gate as
    # well as in the module, because the gate decides whether a store is built at
    # all, and a store that exists but stays quiet is a confusing thing to debug.
    saved_cfg = dict(app.MEMORY_CONFIG)
    try:
        app.MEMORY_CONFIG["enabled"] = "false"
        check("a quoted memory.enabled does not turn memory on",
              app._memory_enabled_flag() is False)
        app._setup_conversation_memory()
        check("a quoted memory.enabled builds no store at startup",
              app.conversation_memory is None, repr(app.conversation_memory))
    finally:
        app.MEMORY_CONFIG.clear()
        app.MEMORY_CONFIG.update(saved_cfg)
        app._setup_conversation_memory()
    check("memory comes back after the quoted-value section",
          app.conversation_memory is not None)

    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} integration checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    server.shutdown()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
