"""End-to-end checks for the routing context, worker admission and reply delivery.

The web_search feature has to answer a DM later, from a worker thread, without
changing how any other caller is answered. That is where the subtle failures
live, so this run drives the real router and inspects what it actually sends:

  * a caller with no message context (an MCP or Telegram style call, or a
    dashboard send) must never be handed the previous message's routing,
  * channel traffic stays out unless the operator opts it in, and a setting
    written as the string "false" does not silently mean "on",
  * a searched channel answer also goes through the bounded worker,
  * a reply that was queued before a radio reconnect is not sent afterwards,
  * a worker that cannot start refuses the job instead of swallowing it.

The search backend is injected and the model endpoint is a loopback server, so
nothing here reaches the public internet.

    python tests/integration_web_tools_context.py
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8097

sent = []      # (network, is_direct, channel_idx, text, reply_target)
bodies = []    # request bodies POSTed to the model endpoint
gate = threading.Event()


class ScriptedAI(BaseHTTPRequestHandler):
    """Tool round when tools are offered, plain text otherwise."""

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        bodies.append(body)
        gate.wait()
        offered = "tools" in body
        has_result = any(m.get("role") == "tool" for m in body.get("messages", []))
        if offered and not has_result:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "web_search",
                                 "arguments": json.dumps({"query": "denver elevation"})},
                }],
            }
        else:
            message = {"role": "assistant", "content": "about 5,280 feet"}
        raw = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def write_config(rundir):
    cfg = {
        "ai_provider": "openai_compatible",
        "openai_compatible_url": f"http://127.0.0.1:{PORT}/v1",
        "openai_compatible_api_key": "test-key-not-a-secret",
        "openai_compatible_model": "test-model",
        "openai_compatible_timeout": 10,
        "meshtastic_enabled": False,
        "meshcore": {"enabled": False},
        "webui": {"host": "127.0.0.1", "auth": {"enabled": False}},
        "reply_in_channels": True,
        "channel_agents": {"1": {"agent": "ai", "enabled": True}},
        "web_tools": {
            "enabled": True,
            "allow_channels": False,
            "deadline_seconds": 20,
            "per_sender_per_minute": 8,
            "global_per_minute": 30,
        },
    }
    with open(os.path.join(rundir, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


class NoSleepTime:
    """The app's time module with the radio anti-collision delay removed.

    The app sleeps 10 s before answering on Meshtastic. The harness replaces the
    module the app imported, so the checks stay fast; this file keeps using the
    real time module for its own waits.
    """

    sleep = staticmethod(lambda *_: None)
    monotonic = staticmethod(time.monotonic)
    time = staticmethod(time.time)


def wait_for(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def main():
    rundir = tempfile.mkdtemp(prefix="meshapi-ctx-")
    write_config(rundir)
    server = HTTPServer(("127.0.0.1", PORT), ScriptedAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cwd = os.getcwd()
    sys.path.insert(0, ROOT)
    os.chdir(rundir)
    failures = []

    def check(label, ok, detail=""):
        print(("PASS  " if ok else "FAIL  ") + label + (("   " + detail) if detail else ""))
        if not ok:
            failures.append(label)

    try:
        app = __import__("mesh-api")
        app.time = NoSleepTime()

        def fake_dispatch(network, text, is_direct, dest, channel_idx, reply_target=None):
            sent.append((network, bool(is_direct), channel_idx, dest, text, reply_target))

        app.dispatch_response = fake_dispatch
        app.web_tools._search = lambda query, **kw: [
            {"title": "Denver", "href": "https://example.invalid/denver", "body": "5280 ft"}
        ]
        gate.set()

        # ---- 1. a DM search is answered from the worker, on the DM ----
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!0000000a", True, 0, network="meshtastic")
        ok_dm = wait_for(lambda: len(sent) >= 1)
        dm = sent[0] if sent else None
        tool_rounds = sum(1 for b in bodies if "tools" in b)
        check("DM search runs a tool round", tool_rounds >= 1, f"{len(bodies)} request(s)")
        check("DM search is answered off the receive thread, in the DM",
              ok_dm and dm[0] == "meshtastic" and dm[1] is True and dm[3] == "!0000000a",
              str(dm))

        # ---- 2. a context-free call must not inherit that DM ----
        bodies.clear()
        sent.clear()
        answer = app.get_ai_response("weather please", sender_id="!0000000a", network="meshtastic")
        ok_plain = wait_for(lambda: len(bodies) >= 1)
        body = bodies[0] if bodies else {}
        check("context-free call sends the plain one-shot body",
              ok_plain and "tools" not in body and "tool_choice" not in body,
              f"keys={sorted(body.keys())}")
        check("context-free call is answered to its own caller, not queued to the radio",
              answer == "about 5,280 feet" and not sent, f"answer={answer!r} sent={sent}")

        # ---- 3. channels stay out while the switch is off ----
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!0000000b", False, 1, network="meshtastic")
        time.sleep(0.5)
        check("channel request stays tool-free while allow_channels is false",
              bool(bodies) and all("tools" not in b for b in bodies), f"{len(bodies)} request(s)")

        # ---- 4. the string "false" is not a truthy permission ----
        app.WEB_TOOLS_CONFIG["allow_channels"] = "false"
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!0000000c", False, 1, network="meshtastic")
        time.sleep(0.5)
        check("allow_channels written as \"false\" does not enable tools",
              bool(bodies) and all("tools" not in b for b in bodies), f"{len(bodies)} request(s)")
        app.WEB_TOOLS_CONFIG["allow_channels"] = True

        # ---- 5. an opted-in channel gets its answer through the worker too ----
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!0000000d", False, 1, network="meshtastic")
        ok_ch = wait_for(lambda: any("tools" in b for b in bodies))
        ok_ch_sent = wait_for(lambda: len(sent) >= 1)
        ch = sent[0] if sent else None
        check("enabled channel agent gets a tool round", ok_ch, f"{len(bodies)} request(s)")
        check("searched channel answer is delivered back on that channel",
              ok_ch_sent and ch[0] == "meshtastic" and ch[1] is False and ch[2] == 1, str(ch))

        # ---- 6. a reconnect while the search is in flight ----
        gate.clear()
        bodies.clear()
        sent.clear()
        log = io.StringIO()
        with redirect_stdout(log):
            app.parse_incoming_text("how high is denver", "!0000000e", True, 0,
                                    network="meshtastic")
            app.mesh_interface_send_gen += 1   # the radio object was replaced
            gate.set()
            drained = wait_for(lambda: app._web_jobs.unfinished_tasks == 0)
        text = log.getvalue()
        check("reply queued before a reconnect is dropped, not sent on the new radio",
              drained and not sent and "reconnected" in text,
              f"sent={sent} log={text.strip()[-120:]!r}")

        # ---- 7. a worker that cannot start must refuse, not swallow ----
        real_start = threading.Thread.start
        armed = {"on": True}

        def failing_start(self, *a, **kw):
            if armed["on"] and self.name == "web-tools-worker":
                raise RuntimeError("thread limit reached")
            return real_start(self, *a, **kw)

        threading.Thread.start = failing_start
        app._web_worker_started = False
        app._web_worker = None
        bodies.clear()
        sent.clear()
        log = io.StringIO()
        with redirect_stdout(log):
            refused = app.parse_incoming_text("how high is denver", "!0000000f", True, 0,
                                              network="meshtastic")
        time.sleep(0.4)
        drained = app._web_jobs.qsize() == 0
        check("a worker that cannot start answers that the feature is unavailable",
              isinstance(refused, str) and "unavailable" in refused.lower(), repr(refused))
        check("a failed worker start is reported once, not swallowed",
              "Could not start the web search worker" in log.getvalue())
        check("a worker that cannot start leaves no stranded job in the queue", drained)
        check("a failed worker start leaves no half-registered worker",
              app._web_worker is None and app._web_worker_started is False)

        armed["on"] = False
        threading.Thread.start = real_start
        app._ensure_web_worker()
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!00000010", True, 0, network="meshtastic")
        check("the next request works after a failed worker start",
              wait_for(lambda: len(sent) >= 1))

        total = 13
        print(f"\n{total - len(failures)}/{total} checks passed")
        return 1 if failures else 0
    finally:
        gate.set()
        try:
            threading.Thread.start = real_start
        except NameError:
            pass
        os.chdir(cwd)
        server.shutdown()
        sys.path.remove(ROOT)
        shutil.rmtree(rundir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
