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
import queue as queue_mod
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

        # ---- 8. a withdrawn job must not disturb anybody else's ----
        # The failure being produced is real: Thread.start() raising for the worker
        # (a thread limit on a small box). The old rollback pulled the head of the
        # FIFO queue off with get_nowait(), which threw away a job that had already
        # been accepted, left that job's endpoint busy for the rest of the run, and
        # left the refused job queued anyway.
        real_jobs8 = app._web_jobs
        real_worker8 = app._web_worker
        real_started8 = app._web_worker_started
        jobs8 = queue_mod.Queue(maxsize=app._web_queue_maxsize())
        app._web_jobs = jobs8
        app._web_worker = None
        app._web_worker_started = False
        ran = []
        fail_once = {"left": 1}

        def flaky_start(self, *a, **kw):
            if self.name == "web-tools-worker" and fail_once["left"]:
                fail_once["left"] -= 1
                raise RuntimeError("thread limit reached")
            return real_start(self, *a, **kw)

        threading.Thread.start = flaky_start
        with redirect_stdout(io.StringIO()):
            refused8 = app._submit_web_job(lambda: ran.append("withdrawn"), "http://127.0.0.1:1",
                                           "meshtastic", "!00000011", lambda _t: None)
        held = jobs8.qsize()
        busy_after = set(app._web_endpoint_busy)
        time.sleep(0.3)
        check("a withdrawn job does not throw away an accepted one",
              isinstance(refused8, str) and "unavailable" in refused8.lower()
              and held == 1 and ran == [],
              f"refused={refused8!r} held={held} ran={ran}")
        check("a withdrawn job does not leave its endpoint busy forever",
              "http://127.0.0.1:1" not in busy_after, str(sorted(busy_after)))
        threading.Thread.start = real_start
        with redirect_stdout(io.StringIO()):
            app._submit_web_job(lambda: ran.append("accepted"), "http://127.0.0.1:2",
                                "meshtastic", "!00000012", lambda _t: None)
        drained = wait_for(lambda: ran == ["accepted"] and jobs8.qsize() == 0
                            and jobs8.unfinished_tasks == 0)
        check("the next worker runs the surviving job and keeps queue accounting honest",
              drained and jobs8.unfinished_tasks == 0 and app._web_worker_started is True,
              f"ran={ran} qsize={jobs8.qsize()} unfinished={jobs8.unfinished_tasks}")
        app._web_jobs = real_jobs8
        app._web_worker = real_worker8
        app._web_worker_started = real_started8
        if app._web_worker is None or not app._web_worker.is_alive():
            app._web_worker = None
            app._web_worker_started = False
            app._ensure_web_worker()

        # ---- 9. the built-in AI command is answered off the receive thread ----
        # Slash commands route before every gate, so answering one inline stalls
        # inbound traffic including a following /emergency.
        ai_cmd = sorted(app.AI_COMMANDS)[0]
        threads_seen = []
        real_deliver = app._deliver_ai_reply

        def spy_deliver(ctx, text):
            threads_seen.append(threading.current_thread().name)
            return real_deliver(ctx, text)

        app._deliver_ai_reply = spy_deliver
        bodies.clear()
        sent.clear()
        cmd_answer = app.parse_incoming_text(ai_cmd + " how high is denver", "!00000013",
                                             True, 0, network="meshtastic")
        ok_cmd = wait_for(lambda: len(sent) >= 1)
        check("built-in AI slash command hands off to the worker",
              cmd_answer is app.WEB_TOOLS_ASYNC, repr(cmd_answer))
        check("the searched slash-command answer arrives off the receive thread",
              ok_cmd and threads_seen and all(n == "web-tools-worker" for n in threads_seen),
              str(threads_seen))
        check("the searched slash-command answer is delivered back in the DM",
              ok_cmd and sent[0][0] == "meshtastic" and sent[0][1] is True
              and sent[0][3] == "!00000013", str(sent[0]))
        app._deliver_ai_reply = real_deliver
        # A caller with no message (MCP, dashboard) keeps the plain inline request.
        bodies.clear()
        sent.clear()
        inline = app.handle_command(ai_cmd, ai_cmd + " how high is denver", "MCP", ctx=None)
        check("an AI command with no message context stays a plain inline answer",
              inline == "about 5,280 feet" and not sent and all("tools" not in b for b in bodies),
              f"answer={inline!r} sent={sent}")

        # ---- 10. web_tools.enabled written as "false" is off everywhere ----
        # The master switch decides whether the feature exists, so a quoted false
        # must not leave slash commands or channel agents searching.
        log = io.StringIO()
        with redirect_stdout(log):
            app.WEB_TOOLS_CONFIG["enabled"] = "false"
            app._setup_web_tools()
        check("enabled written as \"false\" disables the feature and warns at setup",
              app.web_tools is None and app.WEB_TOOLS_STATUS == "disabled"
              and "must be true or false" in log.getvalue(),
              f"status={app.WEB_TOOLS_STATUS} log={log.getvalue().strip()[:120]!r}")
        bodies.clear()
        sent.clear()
        app.parse_incoming_text(ai_cmd + " how high is denver", "!00000014", True, 0,
                                network="meshtastic")
        time.sleep(0.4)
        check("a quoted-false enabled leaves the AI command tool-free",
              bool(bodies) and all("tools" not in b for b in bodies), f"{len(bodies)} request(s)")
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!00000015", False, 1, network="meshtastic")
        time.sleep(0.4)
        check("a quoted-false enabled leaves a channel agent tool-free",
              bool(bodies) and all("tools" not in b for b in bodies), f"{len(bodies)} request(s)")
        app.WEB_TOOLS_CONFIG["enabled"] = True
        log = io.StringIO()
        with redirect_stdout(log):
            app._setup_web_tools()
        check("the feature is back on for the rest of the run",
              app.web_tools is not None and app.WEB_TOOLS_STATUS == "ready",
              app.WEB_TOOLS_STATUS)

        total = 17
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
