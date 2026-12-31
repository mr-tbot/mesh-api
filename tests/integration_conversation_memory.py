"""End-to-end check of conversation memory through the real MESH-API routing path.

This is not a unit test of a helper: it imports mesh-api.py, feeds a message to
``parse_incoming_text`` exactly as the radio pipeline does, and inspects the HTTP
body that the app actually POSTs to an OpenAI-compatible endpoint. Run it from a
scratch directory so it writes its own config.json and data/ next to itself.

    python tests/integration_conversation_memory.py
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RUNDIR = os.path.join(ROOT, ".itrun")

received = []


class FakeAI(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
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


def write_config():
    src = os.path.join(ROOT, "commands_config.json")
    dst = os.path.join(RUNDIR, "commands_config.json")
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
    cfg = {
        "ai_provider": "openai_compatible",
        "openai_compatible_url": "http://127.0.0.1:8099/v1",
        "openai_compatible_api_key": "test-key-not-a-secret",
        "openai_compatible_model": "test-model",
        "openai_compatible_timeout": 10,
        "meshtastic_enabled": False,
        "meshcore": {"enabled": False},
        "webui": {"host": "127.0.0.1", "auth": {"enabled": False}},
        "memory": {
            "enabled": True,
            "store_path": os.path.join(RUNDIR, "data", "conversation_memory.json"),
            "retention_days": 7,
            "max_context_tokens": 400,
        },
    }
    with open(os.path.join(RUNDIR, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def main():
    os.makedirs(os.path.join(RUNDIR, "data"), exist_ok=True)
    # Start every run from zero: leftover state from a previous run would make
    # the "first request has no history" check meaningless.
    for stale in os.listdir(RUNDIR):
        path = os.path.join(RUNDIR, stale)
        if os.path.isdir(path):
            for leaf in os.listdir(path):
                os.remove(os.path.join(path, leaf))
        elif stale.endswith(".json") or stale.endswith(".log"):
            os.remove(path)
    write_config()

    server = HTTPServer(("127.0.0.1", 8099), FakeAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    os.chdir(RUNDIR)
    sys.path.insert(0, ROOT)
    app = __import__("mesh-api")

    checks = []

    def check(name, ok, detail=""):
        checks.append((name, ok, detail))
        print(("PASS  " if ok else "FAIL  ") + name + (f"   {detail}" if detail else ""))

    # The feature is opt-in and must be off in a stock install.
    stock = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    check("stock config.json does not enable memory", "memory" not in stock or
          not stock.get("memory", {}).get("enabled"))

    # 1. First DM from a node: one-shot payload, exactly as before.
    received.clear()
    app._request_ctx.routing = None
    reply1 = app.parse_incoming_text("What is the tallest building?", "!dfffd31d", True, 0,
                                     network="meshtastic")
    body1 = received[-1]
    roles1 = [m["role"] for m in body1["messages"]]
    check("first DM reply came back", reply1 == "answer 1", f"reply={reply1!r}")
    check("first request has no history", roles1 == ["system", "user"], f"roles={roles1}")

    # 2. Follow-up from the same node: the earlier exchange must be replayed.
    reply2 = app.parse_incoming_text("How tall is it?", "!dfffd31d", True, 0, network="meshtastic")
    body2 = received[-1]
    roles2 = [m["role"] for m in body2["messages"]]
    contents2 = [m["content"] for m in body2["messages"]]
    check("second request replays the first exchange",
          roles2 == ["system", "user", "assistant", "user"], f"roles={roles2}")
    check("replayed text is the real first exchange",
          "What is the tallest building?" in contents2[1] and contents2[2] == "answer 1",
          f"contents={contents2[1:3]}")
    stats = app.conversation_memory.stats()
    check("model answer recorded in the store",
          stats["conversations"] == 1 and stats["turns"] == 4,
          json.dumps({"conversations": stats["conversations"], "turns": stats["turns"]}))
    check("usage captured as telemetry from the provider",
          stats["last_usage"].get("mt|!dfffd31d|dm", {}).get("source") == "provider",
          json.dumps(stats["last_usage"]))
    check("state file written where config said",
          os.path.exists(app.conversation_memory.store_path), app.conversation_memory.store_path)

    # 3. A different node must not see the first node's conversation.
    received.clear()
    app.parse_incoming_text("What was I just asking?", "!00000002", True, 0, network="meshtastic")
    roles3 = [m["role"] for m in received[-1]["messages"]]
    check("other node gets no history", roles3 == ["system", "user"], f"roles={roles3}")

    # 4. A channel message from the same node stays stateless by default.
    received.clear()
    app.parse_incoming_text("anything on the channel?", "!dfffd31d", False, 1, network="meshtastic")
    if received:
        roles4 = [m["role"] for m in received[-1]["messages"]]
        check("channel message gets no history by default", roles4 == ["system", "user"],
              f"roles={roles4}")
    else:
        check("channel message suppressed by reply gate (no history either)", True)

    # 5. A private turn must not surface in a channel reply when channels are on.
    app.conversation_memory.cfg["include_channels"] = True
    received.clear()
    app.parse_incoming_text("channel follow-up", "!dfffd31d", False, 1, network="meshtastic")
    if received:
        blob = json.dumps(received[-1]["messages"])
        check("private DM text absent from a channel request",
              "tallest building" not in blob, blob[:160])
    else:
        check("channel reply gated (no leak possible)", True)

    # 6. A custom ai_prompt command in the same DM carries the DM context.
    received.clear()
    app.parse_incoming_text("/ask one more thing", "!dfffd31d", True, 0, network="meshtastic")
    if received:
        roles6 = [m["role"] for m in received[-1]["messages"]]
        check("custom ai_prompt command reuses the DM conversation", "assistant" in roles6,
              f"roles={roles6}")
    else:
        check("custom ai_prompt command reached the model", False, "no request recorded")

    # 7. Forgetting works from the store the app is using.
    received.clear()
    reply = app.parse_incoming_text("/forget", "!dfffd31d", True, 0, network="meshtastic")
    check("/forget command clears the sender's turns",
          "Cleared 1" in (reply or "") and
          app.conversation_memory.messages_for("mt|!dfffd31d|dm", "x") == [] and
          app.conversation_memory.messages_for("mt|!00000002|dm", "x") != [],
          f"reply={reply!r}")
    received.clear()
    app.parse_incoming_text("and now?", "!dfffd31d", True, 0, network="meshtastic")
    roles7 = [m["role"] for m in received[-1]["messages"]]
    check("after /forget the conversation starts over", roles7 == ["system", "user"],
          f"roles={roles7}")

    # 8. The idle sweep the monitor thread runs is safe on an empty and a
    #    populated store.
    check("idle prune sweep is safe", app.conversation_memory.prune() >= 0)

    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} integration checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    server.shutdown()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
