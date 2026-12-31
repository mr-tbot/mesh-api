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
import subprocess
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


def _refusing_start(self, *args, **kwargs):
    """Stand in for the box running out of threads."""
    raise RuntimeError("can't start new thread")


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

    attempted = []

    # One row per pool retirement: (entries abandoned, unfinished count at the
    # swap, endpoint slots still marked queued). A non-zero row means a section
    # left work or a held slot behind and the helper swept it up.
    retirement_log = []

    # Sections that dequeue by hand report a missing entry here instead of blocking
    # the whole run.
    hand_dequeue_failures = []

    def check(label, ok, detail=""):
        # The total is counted, not written down: a hand-counted number can drift
        # from the checks that actually ran, and a count that quietly exceeds the
        # real number of checks is how a skipped check looks like a passing one.
        attempted.append(label)
        print(("PASS  " if ok else "FAIL  ") + label + (("   " + detail) if detail else ""))
        if not ok:
            failures.append(label)

    try:
        app = __import__("mesh-api")

        app.time = NoSleepTime()

        def answers():
            """Sends that are a turn's answer, not the search progress note.

            A searched turn now sends the note before its answer, so a wait on `sent`
            can be satisfied by the note and an index into `sent` can read the note's
            destination instead of the answer's. Element 4 is the text.
            """
            note = getattr(app, "WEB_TOOLS_PROGRESS_TEXT", "")
            return [s for s in sent if note not in s[4]]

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
        ok_dm = wait_for(lambda: len(answers()) >= 1)
        dm = answers()[0] if sent else None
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
        # The scope flags are consulted for every message that reaches the AI path,
        # so this section pins two things at once: the quoted value must not act
        # like permission, and one typo in config.json must not turn into a warning
        # line per radio message.
        app.WEB_TOOLS_CONFIG["allow_channels"] = "false"
        bodies.clear()
        sent.clear()
        flag_warns = []
        for tag in ("!0000000c", "!000000c1"):
            log4 = io.StringIO()
            with redirect_stdout(log4):
                app.parse_incoming_text("how high is denver", tag, False, 1,
                                        network="meshtastic")
                time.sleep(0.5)
            flag_warns.extend(line for line in log4.getvalue().splitlines()
                              if "allow_channels must be true or false" in line)
        check("allow_channels written as \"false\" does not enable tools",
              bool(bodies) and all("tools" not in b for b in bodies), f"{len(bodies)} request(s)")
        check("a quoted scope boolean warns about once, not once per message",
              len(flag_warns) == 1, f"{len(flag_warns)} warning line(s) over 2 messages")
        app.WEB_TOOLS_CONFIG["allow_channels"] = True

        # ---- 5. an opted-in channel gets its answer through the worker too ----
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!0000000d", False, 1, network="meshtastic")
        ok_ch = wait_for(lambda: any("tools" in b for b in bodies))
        ok_ch_sent = wait_for(lambda: len(answers()) >= 1)
        ch = answers()[0] if sent else None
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
              app._web_worker is None)

        armed["on"] = False
        threading.Thread.start = real_start
        app._ensure_web_worker()
        bodies.clear()
        sent.clear()
        app.parse_incoming_text("how high is denver", "!00000010", True, 0, network="meshtastic")
        check("the next request works after a failed worker start",
              wait_for(lambda: len(answers()) >= 1))

        def hand_dequeue(who):
            """Take one entry off the live queue, with a bound and a receipt.

            Several sections need to be the consumer for a moment in order to put a
            wrapper in a specific position. Two rules keep that from distorting the
            run:

            - The get is bounded, and an empty queue is recorded by name. An unbounded
              get() hangs the run at the watchdog if admission refused the job, which
              is a worse report than a failed check naming the section.
            - A successful dequeue is settled here, by the code that did it. Settling
              at the call sites instead means a site can take an entry and forget the
              count, and an empty site that settles anyway raises
              "task_done() called too many times" out of the middle of an unrelated
              section rather than reporting the lost job.

            The return value is the entry, or None when there was none.
            """
            try:
                item = app._web_jobs.get(timeout=3.0)
            except queue_mod.Empty:
                hand_dequeue_failures.append(who)
                return None
            app._web_jobs.task_done()
            return item

        def retire_queue(reason):
            """Replace the live queue with a fresh one, recording what it discarded.

            Every queue replacement in this run goes through here, including the ones
            whose own section is testing something else. An uninstrumented swap is a
            place where a leaked entry or a held slot can hide, and two accounting
            leaks survived an earlier revision exactly that way: the reset quietly
            swept the leftovers and every later check looked clean.

            Settling is waited for first. A correct worker publishes its reply, then
            releases its endpoint slot and settles its queue entry, and a sample taken
            inside that window reports a leak that never happened; two controlled
            schedules turned correct code into a failed check that way. The bound is
            short, and a retirement that cannot settle is recorded as dirty rather
            than being waited on forever.

            A slot counts as stranded when nobody is running it. Marked "queued" was
            the original test, but a slot left marked "running" with a dead worker
            blocks the next request for that endpoint just as effectively, and nothing
            else in the run reports it.
            """
            old = app._web_jobs
            settled = wait_for(
                lambda: old.unfinished_tasks == 0
                and not [s for s in app._web_endpoint_busy.values()
                         if s.get("worker") is not None and not s["worker"].is_alive()],
                timeout=2.0)
            abandoned = 0
            while True:
                try:
                    old.get_nowait()
                except queue_mod.Empty:
                    break
                abandoned += 1
                old.task_done()
            stranded = tuple(sorted(
                f"{key}:{state.get('phase')}"
                for key, state in app._web_endpoint_busy.items()
                if state.get("phase") == "queued"
                or (state.get("worker") is not None and not state["worker"].is_alive())))
            retirement_log.append((reason, abandoned, old.unfinished_tasks, stranded,
                                   settled))
            fresh = queue_mod.Queue(maxsize=app._web_queue_maxsize())
            app._web_jobs = fresh
            return fresh

        def drain_web_pool():
            """Retire every web worker so the next submit is the one under test.

            The spawn helper hands back an already live worker, so a consumer left
            over from an earlier section both answers the job this section means to
            refuse and runs it, and the result then depends on which section ran
            last. Handing the pool a new queue is what an obsolete worker notices.
            """
            retire_queue("drain")
            return wait_for(lambda: not [t for t in threading.enumerate()
                                         if t.name == "web-tools-worker"
                                         and t.is_alive()], timeout=3.0)

        # ---- 8. a refused job must never enter the queue ----
        # A request that comes back "unavailable" must be exactly that. The first
        # version of this code enqueued the job, discovered the worker had died,
        # and then tried to undo it: first with Queue.get_nowait(), which pulled off
        # whoever happened to be at the head (somebody else's accepted job), then by
        # flagging the entry cancelled. Neither is safe. A worker parked in get()
        # takes an entry the instant it lands and is past its cancellation check
        # before any later code can set the flag, so a "refused" search would still
        # call the search engine and still reply, after the apology. Refusing before
        # the enqueue has no such window.
        ran = []
        real_launcher = app._start_web_worker_locked

        def dead_worker_launcher(jobs_arg):
            dead = threading.Thread(target=lambda: None, name="web-tools-worker")
            dead.start()          # exits at once: a worker that is already gone
            return dead

        app._start_web_worker_locked = dead_worker_launcher
        pool_quiet8 = drain_web_pool()
        app._web_worker = None
        with redirect_stdout(io.StringIO()):
            refused8 = app._submit_web_job(lambda: ran.append("refused"), "http://127.0.0.1:1",
                                           "meshtastic", "!00000011", lambda _t: None)
        jobs8 = app._web_jobs
        check("a job with no live worker is refused",
              pool_quiet8 and isinstance(refused8, str) and "unavailable" in refused8.lower()
              and ran == [],
              f"quiet={pool_quiet8} refused={refused8!r} ran={ran}")
        check("a refused job never reaches the queue, so it can never reach the backend",
              jobs8.qsize() == 0 and jobs8.unfinished_tasks == 0 and ran == [],
              f"qsize={jobs8.qsize()} unfinished={jobs8.unfinished_tasks} ran={ran}")
        check("a refused request leaves its endpoint free rather than busy forever",
              "http://127.0.0.1:1" not in app._web_endpoint_busy,
              str(sorted(app._web_endpoint_busy)))
        app._start_web_worker_locked = real_launcher
        with redirect_stdout(io.StringIO()):
            app._submit_web_job(lambda: ran.append("accepted"), "http://127.0.0.1:2",
                                "meshtastic", "!00000012", lambda _t: None)
        drained = wait_for(lambda: "accepted" in ran and jobs8.qsize() == 0
                           and jobs8.unfinished_tasks == 0)
        check("the endpoint works again on the next request after a refused one",
              drained and app._web_worker is not None and app._web_worker.is_alive(),
              f"ran={ran} qsize={jobs8.qsize()} unfinished={jobs8.unfinished_tasks}")

        # A slot held by a job that can never run is reclaimed by the next request
        # for that endpoint instead of staying locked for the whole run.
        stale_worker = threading.Thread(target=lambda: None, name="web-tools-worker")
        stale_worker.start()
        wait_for(lambda: not stale_worker.is_alive(), timeout=2.0)
        app._web_endpoint_busy["http://127.0.0.1:3"] = {
            "cancel": False, "phase": "queued", "worker": stale_worker}
        with redirect_stdout(io.StringIO()):
            refused8b = app._submit_web_job(lambda: ran.append("reclaimed"), "http://127.0.0.1:3",
                                            "meshtastic", "!00000013", lambda _t: None)
        check("a stale endpoint slot is reclaimed, not obeyed",
              refused8b is None and wait_for(lambda: "reclaimed" in ran, timeout=5.0),
              f"refused={refused8b!r} ran={ran} busy={sorted(app._web_endpoint_busy)}")

        # The other side of the same rule: a job that is genuinely in front of a
        # live worker owns its endpoint slot, and a second arrival for that
        # endpoint is refused. Treating "not started yet" as abandonment here would
        # let two searches run against one model endpoint at once.
        slot_ran = []

        def slow_slot_job():
            time.sleep(1.5)
            slot_ran.append("slot a")

        with redirect_stdout(io.StringIO()):
            busy_a = app._submit_web_job(slow_slot_job, "http://127.0.0.1:4",
                                         "meshtastic", "!0000001a", lambda _t: None)
            wait_for(lambda: "http://127.0.0.1:4" in app._web_endpoint_busy, timeout=2.0)
            phase_at_check = (app._web_endpoint_busy.get("http://127.0.0.1:4") or {}).get("phase")
            busy_b = app._submit_web_job(lambda: slot_ran.append("slot b"), "http://127.0.0.1:4",
                                         "meshtastic", "!0000001b", lambda _t: None)
        check("a job holding its endpoint slot is not dispossessed by a second arrival",
              busy_a is None and isinstance(busy_b, str) and "already running" in busy_b
              and "slot b" not in slot_ran,
              f"first={busy_a!r} second={busy_b!r} phase={phase_at_check} slot={slot_ran}")
        wait_for(lambda: "slot a" in slot_ran, timeout=5.0)

        # The release of an endpoint slot has to be by identity. A wrapper that is
        # already running is not listening for cancellation any more, so if the
        # bookkeeping for that endpoint is handed to another job while it is still
        # in flight, the wrapper's finally block must not take that new slot away:
        # popping by endpoint key alone would free the live job's slot and let a
        # second search start against the same model endpoint.
        #
        # Reachability note, so the check is not over-claimed: while a wrapper is
        # running, the reclaim rule above deliberately refuses to touch the slot
        # (phase is "running"), so the only way a wrapper finishes behind a new
        # owner is a worker that dies between taking the job off the queue and
        # running it. That is not something this harness can make the product do
        # without editing the product, so the interleaving is built directly and
        # the invariant under test is the release, not the reclaim.
        theft2 = []
        park = threading.Event()

        def parked_launcher(jobs_arg):
            # A worker that is alive but never polls: the live job has to stay
            # queued while we look at what the stale wrapper released.
            t = threading.Thread(target=lambda: park.wait(10), name="web-tools-worker")
            t.start()
            return t

        drained_here = drain_web_pool()
        real_launcher2 = app._start_web_worker_locked
        app._start_web_worker_locked = parked_launcher
        app._web_worker = None
        stolen_key = "http://127.0.0.1:5"
        app._web_endpoint_busy.pop(stolen_key, None)
        with redirect_stdout(io.StringIO()):
            first = app._submit_web_job(lambda: theft2.append("stale ran"), stolen_key,
                                        "meshtastic", "!0000001c", lambda _t: None)
            stale_wrapper = hand_dequeue("stale-wrapper")
            # Everything below depends on this section having actually taken an entry.
            # If admission refused the job, hand_dequeue has already recorded which
            # section lost it, and skipping the dependent steps lets the run reach the
            # named check instead of failing on a missing slot.
            stale_state = None
            live_state = None
            if stale_wrapper is not None:
                # ... and that worker is gone before the wrapper ran, so the endpoint
                # is handed to the next arrival instead.
                stale_state = app._web_endpoint_busy.pop(stolen_key)
                live_state = dict(stale_state)
                live_state["phase"] = "queued"
                app._web_endpoint_busy[stolen_key] = live_state
                stale_wrapper()                        # the old job now gets its turn
            held_after = app._web_endpoint_busy.get(stolen_key)
            phase_after = (held_after or {}).get("phase")
            # What a lost slot would cost: a second search admitted for an endpoint
            # that already has one in flight.
            third = app._submit_web_job(lambda: theft2.append("theft ran"), stolen_key,
                                        "meshtastic", "!0000001d", lambda _t: None)
        app._start_web_worker_locked = real_launcher2
        park.set()
        # Two invariants in one interleaving, and the first is the one that decides
        # what the user sees: a job that has been dispossessed must not issue its
        # search at all. It is not enough for the bookkeeping to survive a late
        # wrapper, because the reply the wrapper sends lands after the apology the
        # user was already given, and the model endpoint has paid for a query that
        # was supposed to have been withdrawn.
        check("a job that lost its endpoint slot never reaches the search backend",
              drained_here and first is None and theft2 == []
              and stale_state is not None and stale_state["phase"] == "queued",
              f"first={first!r} ran={theft2} stale_phase={(stale_state or {}).get('phase')}")
        check("a stale job finishing late cannot release somebody else's slot",
              drained_here and first is None and stale_state is not None
              and live_state is not None and held_after is live_state
              and phase_after == "queued"
              and isinstance(third, str) and "already running" in third
              and theft2 == [],
              f"drained={drained_here} first={first!r} third={third!r} "
              f"held_is_live={held_after is live_state} phase={phase_after} theft={theft2}")
        # This section put a fabricated slot on the endpoint to drive the check, so
        # this is where it takes it back. A held slot outlives its section in the
        # only way that matters: the endpoint stays "busy" for every later check, and
        # a later arrival is refused for a reason this section invented.
        released2 = app._web_endpoint_busy.pop(stolen_key, None)
        check("the fabricated endpoint slot from the dispossession section is released",
              released2 is live_state, f"released={released2 is not None}")

        # The other half of the same window: a wrapper that is already in flight when
        # the bookkeeping for its endpoint is handed to somebody new must not take
        # that new slot away when it finishes. Reclaim is not the path that produces
        # this any more (a running slot is left alone, and the transition into
        # running happens under the pool lock), so the interleaving is built
        # directly: start a real wrapper on a job that blocks until the slot has been
        # swapped, then let it finish and look at who holds the endpoint.
        swap_key = "http://127.0.0.1:7"
        started = threading.Event()
        unblock = threading.Event()

        def blocking_job():
            started.set()
            unblock.wait(10)
            return "answer after the swap"

        drained_there = drain_web_pool()
        park3 = threading.Event()

        def parked_nonpolling_launcher(jobs_arg):
            # Alive so admission accepts the job, and never polling so the entry is
            # still on the queue when this check takes it by hand.
            t = threading.Thread(target=lambda: park3.wait(10), name="web-tools-worker")
            t.start()
            return t

        real_launcher3 = app._start_web_worker_locked
        app._start_web_worker_locked = parked_nonpolling_launcher
        app._web_worker = None
        app._web_endpoint_busy.pop(swap_key, None)
        try:
            with redirect_stdout(io.StringIO()):
                mine = app._submit_web_job(blocking_job, swap_key, "meshtastic", "!0000001e",
                                           lambda _t: None)
                running_wrapper = hand_dequeue("running-wrapper")
        finally:
            app._start_web_worker_locked = real_launcher3
            park3.set()
        worker_thread = None
        if running_wrapper is not None:
            worker_thread = threading.Thread(target=running_wrapper, name="stale-wrapper")
            worker_thread.start()
            started.wait(5)
        displaced_state = app._web_endpoint_busy.get(swap_key)
        new_owner = {"cancel": False, "phase": "queued", "worker": None}
        app._web_endpoint_busy[swap_key] = new_owner
        unblock.set()
        if worker_thread is not None:
            worker_thread.join(10)
        held_now = app._web_endpoint_busy.get(swap_key)
        app._web_endpoint_busy.pop(swap_key, None)
        check("a wrapper in flight does not free a slot that now belongs to a newer job",
              drained_there and mine is None and held_now is new_owner
              and worker_thread is not None and not worker_thread.is_alive(),
              f"first={mine!r} held_is_new_owner={held_now is new_owner} "
              f"displaced={displaced_state is not None}")
        check("a section that dequeues by hand leaves its queue accounting balanced",
              app._web_jobs.unfinished_tasks == 0 and app._web_jobs.qsize() == 0,
              f"unfinished={app._web_jobs.unfinished_tasks} qsize={app._web_jobs.qsize()}")

        # The run decision has to be taken inside the pool lock, and a timing test
        # cannot prove that: with the guard evaluated before the lock the suite stays
        # green, and a withdrawn search still costs the user a query. So the lock is
        # taken by this thread instead. A wrapper that reaches it parks in
        # lock.acquire(), which makes its position observable rather than guessed, and
        # the endpoint is handed to a different owner while it sits there. A wrapper
        # that decided on the way to the lock has already passed its guard and would go
        # ahead and search; one that decides after acquiring the lock sees the new
        # owner and never issues the query.
        waiting_key = "http://127.0.0.1:8"
        waiting_ran = []
        drained_again = drain_web_pool()
        park4 = threading.Event()

        def parked_nonpolling_launcher4(jobs_arg):
            # Alive so admission accepts the job, and never polling, so this section
            # is the one that takes the entry off the queue.
            t = threading.Thread(target=lambda: park4.wait(10), name="web-tools-worker")
            t.start()
            return t

        real_launcher4 = app._start_web_worker_locked
        app._start_web_worker_locked = parked_nonpolling_launcher4
        app._web_worker = None
        app._web_endpoint_busy.pop(waiting_key, None)
        try:
            with redirect_stdout(io.StringIO()):
                waiting_first = app._submit_web_job(
                    lambda: waiting_ran.append("waiting ran"), waiting_key,
                    "meshtastic", "!0000001f", lambda _t: None)
            waiting_wrapper = hand_dequeue("waiting-wrapper")
        finally:
            app._start_web_worker_locked = real_launcher4
            park4.set()

        other_owner = {"cancel": False, "phase": "queued", "worker": None}

        # The rule being tested is about where the decision sits relative to the
        # lock, so the fixture has to observe the lock itself rather than infer it.
        # A thread's innermost frame cannot tell "blocked acquiring the pool lock"
        # from "paused about to evaluate the guard outside it", and those two cases
        # are exactly the fix and the fault: an instrumented mutant that decides
        # before the lock presents the same frame as a correctly parked wrapper, and
        # a frame check passes on it. This stand-in records entry into acquire()
        # before forwarding to the real lock, so the ownership handover below happens
        # once the wrapper has provably reached the lock call and is stuck there.
        class ObservedLock:
            def __init__(self, real):
                self._real = real
                self.entered = threading.Event()

            def acquire(self, *args, **kwargs):
                self.entered.set()
                return self._real.acquire(*args, **kwargs)

            def release(self):
                return self._real.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *exc):
                self.release()

        waiting_thread = (threading.Thread(target=waiting_wrapper, name="waiting-wrapper")
                          if waiting_wrapper is not None else None)
        observed_lock = ObservedLock(app._web_pool_lock)
        real_pool_lock = app._web_pool_lock
        app._web_pool_lock = observed_lock
        waiting_parked = False
        try:
            real_pool_lock.acquire()
            try:
                if waiting_thread is not None:
                    waiting_thread.start()
                    waiting_parked = wait_for(lambda: observed_lock.entered.is_set(),
                                              timeout=3.0)
                app._web_endpoint_busy[waiting_key] = other_owner
            finally:
                real_pool_lock.release()
        finally:
            app._web_pool_lock = real_pool_lock
        if waiting_thread is not None:
            waiting_thread.join(10)
        held_other = app._web_endpoint_busy.get(waiting_key)
        app._web_endpoint_busy.pop(waiting_key, None)
        check("a wrapper that lost its endpoint while waiting for the pool lock never runs",
              drained_again and waiting_first is None and waiting_parked
              and waiting_ran == [] and held_other is other_owner
              and waiting_thread is not None and not waiting_thread.is_alive(),
              f"parked={waiting_parked} ran={waiting_ran} "
              f"held_is_other={held_other is other_owner}")

        # A running job whose worker is about to disappear still owns its slot. The
        # reclaim rule is for an entry nobody will ever reach, and the only signal
        # that separates "queued behind a dead worker" from "in flight" is the phase
        # the wrapper set: dropping that condition hands a search that is already
        # talking to the model its endpoint to a second request.
        running_ran = []
        dead_worker = threading.Thread(target=lambda: None, name="web-tools-worker")
        dead_worker.start()
        wait_for(lambda: not dead_worker.is_alive(), timeout=2.0)
        run_key = "http://127.0.0.1:6"
        app._web_endpoint_busy.pop(run_key, None)
        app._web_endpoint_busy[run_key] = {"cancel": False, "phase": "running",
                                           "worker": dead_worker}
        with redirect_stdout(io.StringIO()):
            displaced = app._submit_web_job(lambda: running_ran.append("displaced"), run_key,
                                            "meshtastic", "!0000001f", lambda _t: None)
        kept = app._web_endpoint_busy.get(run_key) or {}
        check("a running job keeps its endpoint slot even if its worker is gone",
              isinstance(displaced, str) and "already running" in displaced
              and kept.get("phase") == "running" and running_ran == [],
              f"second={displaced!r} kept={kept} ran={running_ran}")
        app._web_endpoint_busy.pop(run_key, None)

        # The other side of the same rule. A queued entry whose worker is gone will
        # never be run by anyone, so the next arrival takes the endpoint instead, and
        # taking it means withdrawing the old job as well as freeing the slot: the
        # entry it left on the queue can still be picked up by the replacement worker,
        # and the cancellation flag is what tells that worker the exchange is over.
        # The wrapper's ownership check refuses the same job in practice, so this flag
        # is a second lock on the door rather than the only one, and it is asserted
        # because a reclaim that freed a slot without withdrawing the job is a
        # different rule than the one this harness documents.
        drain_web_pool()
        # The replacement worker is parked on purpose. With a real consumer running,
        # it can take the reclaimed job and finish it before this thread looks, and
        # then the endpoint legitimately holds no queued entry any more: the check
        # would fail on correct code because of how fast the machine was, which is
        # the same as having no check.
        park5 = threading.Event()

        def parked_nonpolling_launcher5(jobs_arg):
            t = threading.Thread(target=lambda: park5.wait(10), name="web-tools-worker")
            t.start()
            return t

        real_launcher5 = app._start_web_worker_locked
        app._start_web_worker_locked = parked_nonpolling_launcher5
        app._web_worker = None
        gone_worker = threading.Thread(target=lambda: None, name="web-tools-worker")
        gone_worker.start()
        wait_for(lambda: not gone_worker.is_alive(), timeout=2.0)
        reclaim_key = "http://127.0.0.1:9"
        app._web_endpoint_busy.pop(reclaim_key, None)
        abandoned = {"cancel": False, "phase": "queued", "worker": gone_worker}
        app._web_endpoint_busy[reclaim_key] = abandoned
        try:
            with redirect_stdout(io.StringIO()):
                reclaimed = app._submit_web_job(lambda: None, reclaim_key, "meshtastic",
                                                "!00000020", lambda _t: None)
            now_held = app._web_endpoint_busy.get(reclaim_key) or {}
            check("a reclaim that frees a slot also withdraws the job that held it",
                  reclaimed is None and abandoned["cancel"] is True
                  and now_held is not abandoned and now_held.get("phase") == "queued",
                  f"first={reclaimed!r} cancelled={abandoned['cancel']} "
                  f"new_owner={now_held is not abandoned}")
        finally:
            app._start_web_worker_locked = real_launcher5
            park5.set()
        app._web_endpoint_busy.pop(reclaim_key, None)
        # The reclaimed job is the one entry this section put on the queue, and the
        # parked worker never went looking for it, so settle it here rather than
        # leaving it for a retirement to sweep up.
        orphan = hand_dequeue("reclaim-section")
        del orphan
        drain_web_pool()

        # A worker that is alive but retiring must not be counted as the consumer of
        # the new queue. It exits on its next poll, so a job accepted against it
        # would sit on a queue nobody reads while admission reports a live worker.
        drain_web_pool()
        app._web_worker = None
        park2 = threading.Event()
        stale_worker_thread = threading.Thread(target=lambda: park2.wait(10),
                                               name="web-tools-worker")
        stale_worker_thread.start()
        old_queue = app._web_jobs
        app._web_worker = stale_worker_thread          # alive, and consuming old_queue
        app._web_worker_queue = old_queue
        new_queue = retire_queue("stale-worker-swap")
        with redirect_stdout(io.StringIO()):
            chosen = app._start_web_worker_locked(new_queue)
        # Liveness is read before the pool is drained again: drain_web_pool() below
        # retires the worker this check just caused to be started, and asking it
        # afterwards would report a healthy replacement as dead.
        replaced = (chosen is not stale_worker_thread and app._web_worker_queue is new_queue
                    and app._web_worker is chosen and chosen is not None
                    and chosen.is_alive())
        park2.set()
        drain_web_pool()
        check("a retiring worker is not handed the queue it is leaving", replaced,
              f"same_thread={chosen is stale_worker_thread} "
              f"queue_is_new={app._web_worker_queue is new_queue}")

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
        ok_cmd = wait_for(lambda: len(answers()) >= 1)
        check("built-in AI slash command hands off to the worker",
              cmd_answer is app.WEB_TOOLS_ASYNC, repr(cmd_answer))
        check("the searched slash-command answer arrives off the receive thread",
              ok_cmd and threads_seen and all(n == "web-tools-worker" for n in threads_seen),
              str(threads_seen))
        check("the searched slash-command answer is delivered back in the DM",
              ok_cmd and answers()[0][0] == "meshtastic" and answers()[0][1] is True
              and answers()[0][3] == "!00000013", str(answers()[0]))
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

        # ---- 11. startup validation must survive a hand-edited config ----
        original_web_cfg = dict(app.WEB_TOOLS_CONFIG or {})
        # A quoted boolean in the allow_* switches is the exact mistake this
        # feature's validation exists for. The validator used to reference an
        # undefined name, which did not warn: it raised NameError at import and
        # the whole application refused to start.
        log = io.StringIO()
        crashed = None
        with redirect_stdout(log):
            try:
                app._validate_web_tools_settings({"allow_dms": "false",
                                                  "allow_channels": "true",
                                                  "max_queue": "5", "bogus": 1})
            except Exception as exc:  # noqa: BLE001
                crashed = exc
        out = log.getvalue()
        check("quoted booleans in allow_* warn at startup instead of crashing",
              crashed is None and "web_tools.allow_dms must be true or false; using true" in out
              and "web_tools.allow_channels must be true or false; using false" in out,
              f"crash={crashed!r} log={out.strip()[:200]!r}")
        check("a bad max_queue warns with the number actually used, and unknown keys are named",
              "web_tools.max_queue must be a whole number between 1 and 32; using 5" in out
              and "unknown web_tools setting 'bogus'" in out,
              f"log={out.strip()[:200]!r}")

        # Deduplication must not become an unbounded table or a per-message line.
        # Twelve distinct bad spellings of one scope flag exercise both halves: the
        # fallback applies every single time, and the log is capped regardless of
        # how inventive the config gets.
        spelling_warns = []
        spelling_results = []
        app._WEB_TOOLS_FLAG_WARNED.pop("allow_channels", None)
        original_channels = app.WEB_TOOLS_CONFIG.get("allow_channels")
        log12 = io.StringIO()
        with redirect_stdout(log12):
            for bad in ("false", "true", "no", "off", "0", "", 0, 1, [], {}, None, "FALSE"):
                app.WEB_TOOLS_CONFIG["allow_channels"] = bad
                spelling_results.append(app._web_tools_config_flag("allow_channels", False))
        spelling_warns = [line for line in log12.getvalue().splitlines()
                          if "allow_channels must be true or false" in line]
        check("every bad spelling of a scope flag still falls back to the documented default",
              all(result is False for result in spelling_results), f"{spelling_results}")
        # Compared to the published number, not to the production constant: a check
        # that reads the constant back from the code cannot notice the cap changing.
        check("many different bad spellings of one flag produce a bounded number of warnings",
              len(spelling_warns) == 8
              and len(app._WEB_TOOLS_FLAG_WARNED.get("allow_channels", ())) == 8,
              f"warnings={len(spelling_warns)} tracked={len(app._WEB_TOOLS_FLAG_WARNED.get('allow_channels', ()))}")
        app.WEB_TOOLS_CONFIG["allow_channels"] = original_channels
        app._WEB_TOOLS_FLAG_WARNED.pop("allow_channels", None)

        # Deduplication only holds if deciding and recording are one step. Two radio
        # threads reading the same bad spelling can both find an empty set and both
        # warn, which is the per-message spam the rule exists to stop, and a harness
        # cannot reliably schedule that race. So the boundary is observed instead:
        # the warn lock is wrapped in a stand-in that counts entries and notices if a
        # second caller ever gets inside while the first is still there. A production
        # change that drops the lock shows up here as zero entries rather than as an
        # occasional double line in a log nobody compares.
        warn_obs = {"entries": 0, "inside": 0, "overlaps": 0}

        class _RecordingWarnLock:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                warn_obs["entries"] += 1
                warn_obs["inside"] += 1
                if warn_obs["inside"] > 1:
                    warn_obs["overlaps"] += 1
                self._inner.acquire()
                return self

            def __exit__(self, *exc):
                warn_obs["inside"] -= 1
                self._inner.release()
                return False

        real_warn_lock = app._WEB_TOOLS_FLAG_WARN_LOCK
        app._WEB_TOOLS_FLAG_WARN_LOCK = _RecordingWarnLock(real_warn_lock)
        app.WEB_TOOLS_CONFIG["allow_dms"] = "false"
        app._WEB_TOOLS_FLAG_WARNED.pop("allow_dms", None)
        warn_log = io.StringIO()
        barrier = threading.Barrier(2)
        raced = []

        def read_flag():
            barrier.wait(timeout=5.0)
            with redirect_stdout(warn_log):
                raced.append(app._web_tools_config_flag("allow_dms", True))

        racers = [threading.Thread(target=read_flag) for _ in range(2)]
        for racer in racers:
            racer.start()
        for racer in racers:
            racer.join(timeout=5.0)
        warn_lines = [line for line in warn_log.getvalue().splitlines()
                      if "allow_dms must be true or false" in line]
        check("a scope-flag warning is decided and recorded inside the warn lock, so two "
              "messages with the same bad spelling produce one line",
              warn_obs["entries"] >= 2 and warn_obs["overlaps"] == 0
              and len(warn_lines) == 1 and all(result is True for result in raced),
              f"entries={warn_obs['entries']} overlaps={warn_obs['overlaps']} "
              f"lines={len(warn_lines)} values={raced}")
        app._WEB_TOOLS_FLAG_WARN_LOCK = real_warn_lock
        app.WEB_TOOLS_CONFIG["allow_dms"] = True
        app._WEB_TOOLS_FLAG_WARNED.pop("allow_dms", None)

        # The warning is only worth printing if it names the depth the queue will
        # really have, so both are asserted from the same value: a quoted "5" runs
        # at 5, a 0 runs at the floor, and an oversize value runs at the ceiling.
        depth_log = []
        depth_ok = True
        # A JSON number written as 1e309 parses to infinity, and int(inf) raises
        # OverflowError rather than ValueError; NaN raises ValueError. Both have to
        # land on the fallback, because this runs while config is being read.
        for written, expect in (("5", 5), (0, 1), (100, 32), ("nonsense", 3),
                                (float("inf"), 3), (float("nan"), 3)):
            buf = io.StringIO()
            raised = None
            try:
                with redirect_stdout(buf):
                    app._validate_web_tools_settings({"max_queue": written})
                app.WEB_TOOLS_CONFIG = {"max_queue": written}
                got = app._web_queue_maxsize()
            except Exception as exc:  # noqa: BLE001
                # A value that raises here is the crash this check exists to catch;
                # record it as a failed check rather than letting it end the run.
                raised, got = exc, None
            depth_log.append(f"{written!r}->warn:{'using %d.' % expect in buf.getvalue()},"
                             f"queue:{got}" + (f",raised:{raised!r}" if raised else ""))
            depth_ok = (depth_ok and got == expect and raised is None
                        and f"using {expect}." in buf.getvalue())
        app.WEB_TOOLS_CONFIG = dict(original_web_cfg)
        check("the max_queue warning and the queue depth agree", depth_ok, " ".join(depth_log))
        # The reason has to be right too, not just the clamp. A warning that calls
        # a zero depth "a queue that holds nothing" describes the opposite of what
        # the queue object does with 0, and an operator who believes it will
        # mis-read every other queue setting in the file.
        buf0 = io.StringIO()
        with redirect_stdout(buf0):
            app._validate_web_tools_settings({"max_queue": 0})
        out0 = buf0.getvalue()
        check("the written-zero warning says what a zero depth really means",
              "using 1." in out0 and "unbounded" in out0 and "hold no job" not in out0,
              out0.strip())
        # The explanation exists in three other places as well: the warning a user
        # sees is not the only text an operator reads, and the comments at the
        # validation and at the queue builder are where a future edit silently
        # reverts to the wrong reason. Read the file, so an edit to the prose is a
        # check failure rather than a plausible looking comment.
        module_src = open(app.__file__, encoding="utf-8").read()
        stale = [phrase for phrase in ("hold no job", "cannot hold a job",
                                      "silently disable") if phrase in module_src]
        check("the source comments about a written zero depth agree with the warning",
              not stale and module_src.count("unbounded") >= 3,
              f"stale={stale} unbounded_mentions={module_src.count('unbounded')}")
        # The ceiling is behaviour, not prose: an oversize depth must be clamped
        # where the queue is built, or a config typo turns into an unbounded
        # backlog of radio replies.
        bounds_log = []
        bounds_ok = True
        for written, expect in ((100, 32), (-5, 1), (0, 1), (33, 32), (7, 7),
                                (float("inf"), 3), (float("nan"), 3)):
            raised = None
            try:
                app.WEB_TOOLS_CONFIG = {"max_queue": written}
                got = app._web_queue_maxsize()
                built = queue_mod.Queue(maxsize=got).maxsize
            except Exception as exc:  # noqa: BLE001
                raised, got, built = exc, None, None
            bounds_log.append(f"{written}->{got}" + (f",raised:{raised!r}" if raised else ""))
            bounds_ok = bounds_ok and got == expect and built == expect and raised is None
        app.WEB_TOOLS_CONFIG = dict(original_web_cfg)
        check("the documented max_queue bounds are enforced where the queue is built",
              bounds_ok, " ".join(bounds_log))

        # Everything above calls the validator by hand, which cannot show that
        # startup runs it, and cannot show that a bad value is survivable: the
        # validation happens while config is being read, before anything is
        # listening, so an exception there is an application that never starts.
        # Boot the real module in its own process against a hand-broken config.
        boot_dir = tempfile.mkdtemp(prefix="meshapi-boot-")
        with open(os.path.join(boot_dir, "config.json"), "w", encoding="utf-8") as fh:
            # 1e309 is valid JSON and parses to infinity; int(inf) raises
            # OverflowError, which is neither TypeError nor ValueError.
            fh.write('{\n  "web_tools": {\n    "enabled": false,\n'
                     '    "allow_dms": "false",\n    "allow_channels": "true",\n'
                     '    "max_queue": 1e309,\n    "bogus": 1\n  }\n}\n')
        boot = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); m = __import__('mesh-api'); "
             "print('BOOTSTATUS', m.WEB_TOOLS_STATUS, 'DEPTH', m._web_queue_maxsize())" % ROOT],
            cwd=boot_dir, capture_output=True, text=True, timeout=180)
        boot_out = boot.stdout + boot.stderr
        check("a hand-broken web_tools config still boots, warning instead of crashing",
              boot.returncode == 0 and "Traceback" not in boot_out
              and "web_tools.allow_dms must be true or false; using true" in boot_out
              and "web_tools.allow_channels must be true or false; using false" in boot_out
              and "web_tools.max_queue must be a whole number between 1 and 32; using 3" in boot_out
              and "unknown web_tools setting 'bogus'" in boot_out
              and "DEPTH 3" in boot_out,
              f"rc={boot.returncode} out={(boot.stdout.strip().splitlines() or [''])[-1]!r} "
              f"err={boot.stderr.strip()[-200:]!r}")
        shutil.rmtree(boot_dir, ignore_errors=True)

        # A second boot, this time with the feature switched on and an unusable
        # deadline. The operator sees the startup warning, not the constructor
        # exception, so muting that print leaves every in-process test green while the
        # boot tells the operator nothing. The digits must not come back either: the
        # value is described by its size.
        boot2_dir = tempfile.mkdtemp(prefix="meshapi-boot-deadline-")
        huge = "1" + "0" * 400
        with open(os.path.join(boot2_dir, "config.json"), "w", encoding="utf-8") as fh:
            # Written with json.dumps so the number really is the 401-digit integer
            # the operator would type by hand; a hand-braced literal here risks a
            # malformed file, and a malformed config falls back to defaults, which
            # would quietly turn this boot check into a check of nothing.
            json.dump({"web_tools": {"enabled": True, "deadline_seconds": int(huge)}},
                      fh, indent=2)
        boot2 = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); m = __import__('mesh-api'); "
             "print('BOOT2', m.WEB_TOOLS_STATUS)" % ROOT],
            cwd=boot2_dir, capture_output=True, text=True, timeout=180)
        boot2_out = boot2.stdout + boot2.stderr
        check("an unusable deadline is refused at startup by real boot, named by size, "
              "without echoing its digits",
              boot2.returncode == 0 and "Traceback" not in boot2_out
              and "Ignoring web_tools config: web_tools.deadline_seconds must be finite "
                  "and positive (got an integer with 401 digits, too large to represent)"
              in boot2_out
              and huge not in boot2_out and "BOOT2 invalid config" in boot2_out,
              f"rc={boot2.returncode} warns={[l for l in boot2_out.splitlines() if 'Ignoring web_tools' in l][:1]} "
              f"last={(boot2.stdout.strip().splitlines() or [''])[-1]!r}")
        shutil.rmtree(boot2_dir, ignore_errors=True)

        # A third boot, this time with the config the repository ships. It has to be
        # silent about the web_tools block: a key the validator does not know prints
        # "unknown web_tools setting" on every start of every install, which is how a
        # registered switch and a typo become indistinguishable to the operator. The
        # radio settings are switched off for the boot so the check is about the
        # config text rather than about reaching hardware.
        boot3_dir = tempfile.mkdtemp(prefix="meshapi-boot-stock-")
        stock_cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
        stock_cfg["meshtastic_enabled"] = False
        stock_cfg.setdefault("meshcore", {})["enabled"] = False
        with open(os.path.join(boot3_dir, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(stock_cfg, fh, indent=2)
        boot3 = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); m = __import__('mesh-api'); "
             "print('BOOT3', m.WEB_TOOLS_STATUS)" % ROOT],
            cwd=boot3_dir, capture_output=True, text=True, timeout=180)
        boot3_out = boot3.stdout + boot3.stderr
        check("the shipped config boots with no web_tools complaint at all",
              boot3.returncode == 0 and "Traceback" not in boot3_out
              and "unknown web_tools setting" not in boot3_out
              and "web_tools." not in boot3_out.replace("BOOT3", "")
              and "BOOT3 disabled" in boot3_out,
              f"rc={boot3.returncode} warns={[l for l in boot3_out.splitlines() if 'web_tools' in l][:3]}")
        shutil.rmtree(boot3_dir, ignore_errors=True)

        # ---- 12. the worker pool keeps exactly one consumer ----
        # Retire the current worker by handing the pool a new queue: the loop
        # checks the queue it was given, so an obsolete worker exits instead of
        # parking forever on a queue nothing feeds. Without that rule the pool can
        # accumulate live consumers while the bookkeeping still says one.
        cwd_jobs, cwd_worker = app._web_jobs, app._web_worker
        swap_t = time.monotonic()
        retire_queue("obsolete-worker-swap")
        retired = wait_for(lambda: cwd_worker is None or not cwd_worker.is_alive(), timeout=3.0)
        took = time.monotonic() - swap_t
        check("an obsolete worker retires on its own",
              retired and took < 2.5, f"alive={cwd_worker is not None and cwd_worker.is_alive()} took={took:.2f}s")

        # Any worker left from an earlier section must be gone before we count:
        # a retired worker exits on its next poll, and counting during that window
        # would blame the pool for a thread that is already on its way out.
        retire_queue("count-baseline-swap")
        wait_for(lambda: not [t for t in threading.enumerate()
                              if t.name == "web-tools-worker" and t.is_alive()], timeout=3.0)

        # Twelve messages arriving at once must not each decide "no live worker".
        app._web_worker = None
        barrier = threading.Barrier(12)
        errors = []

        def grab_worker():
            try:
                barrier.wait(timeout=5)
                app._ensure_web_worker()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        spawn_threads = [threading.Thread(target=grab_worker) for _ in range(12)]
        for th in spawn_threads:
            th.start()
        for th in spawn_threads:
            th.join(timeout=5)
        live_workers = [t for t in threading.enumerate() if t.name == "web-tools-worker" and t.is_alive()]
        check("twelve concurrent admissions start exactly one worker",
              len(live_workers) == 1 and not errors,
              f"live={len(live_workers)} errors={[str(e) for e in errors][:3]} "
              f"names={sorted({t.name for t in threading.enumerate() if t.name.startswith('web-tools')})}")

        # ---- 13. refused starts must accumulate nothing on the live queue ----
        # With thread creation failing, jobs are refused and nothing is queued.
        # The old order consulted the queue depth first, so after max_queue
        # refusals every later request was told the feature was *busy* forever,
        # even once threads could start again, and the stale entries sat there.
        # All six attempts have to land on one queue: building a fresh queue between
        # attempts resets the very backlog this section is about, so the count that
        # matters here is the one this queue reports.
        drain_web_pool()
        threading.Thread.start = _refusing_start
        refused13 = []
        try:
            app._web_worker = None
            for i in range(6):
                log13 = io.StringIO()
                with redirect_stdout(log13):
                    refused13.append(app._submit_web_job(
                        lambda: None, f"http://127.0.0.1:9{10 + i}", "meshtastic",
                        f"!000000{10 + i}", lambda _t: None))
            queue13 = app._web_jobs
        finally:
            threading.Thread.start = real_start
        check("six failed starts on one queue all report unavailable and queue nothing",
              all(isinstance(a, str) and "unavailable" in a.lower()
                  and "already running" not in a for a in refused13)
              and queue13.qsize() == 0 and queue13.unfinished_tasks == 0
              and not any(s.get("phase") == "queued" for s in app._web_endpoint_busy.values()),
              f"answers={sorted(set(refused13))} qsize={queue13.qsize()} "
              f"unfinished={queue13.unfinished_tasks}")

        # ---- 13b. an inert backlog is reported as a backlog, then recovers ----
        # A worker that dies after starting is the case the reclaim rule exists for:
        # the accepted entries stay on the queue with nobody to read them and their
        # endpoint slots stay held. Refusing on queue depth alone would keep the
        # feature shut after the last of those workers went away, so a further
        # arrival still asks for a worker and is told "unavailable ... in a moment"
        # rather than "already running". Recovery then has to happen on this same
        # queue, which is what a section that rebuilt the queue each time could not
        # show: the withdrawn entries have to drain without ever reaching the search
        # backend, the queue's own accounting has to settle back to zero, and a later
        # request has to be accepted and answered.
        drain_web_pool()

        def dying_launcher(jobs_arg):
            # A thread named like the worker that exits without ever polling: the
            # post-start death, not a failed start. It is recorded as the pool's
            # worker exactly as the real helper would, so the reclaim rule sees a
            # dead recorded worker on a queued entry.
            th = threading.Thread(target=lambda: threading.Event().wait(0.3),
                                  name="web-tools-worker", daemon=True)
            th.start()
            app._web_worker = th
            app._web_worker_queue = jobs_arg
            return th

        inert_ran = []
        depth13 = app._web_queue_maxsize()
        accepted13 = []
        real_launcher13 = app._start_web_worker_locked
        app._start_web_worker_locked = dying_launcher
        try:
            for i in range(depth13):
                key13 = f"http://127.0.0.1:4{i}"
                log13b = io.StringIO()
                with redirect_stdout(log13b):
                    taken = app._submit_web_job(lambda: inert_ran.append(key13), key13,
                                                "meshtastic", f"!000000{40 + i}",
                                                lambda _t: None)
                if taken is None:
                    accepted13.append(key13)
                wait_for(lambda: app._web_worker is None or not app._web_worker.is_alive(),
                         timeout=2.0)
            full13 = app._web_jobs.qsize()
            log13b = io.StringIO()
            with redirect_stdout(log13b):
                overflow13 = app._submit_web_job(lambda: inert_ran.append("overflow"),
                                                 "http://127.0.0.1:49", "meshtastic",
                                                 "!00000049", lambda _t: None)
            # Each endpoint withdraws its own stale entry by arriving again, which is
            # what frees its slot; the arrival itself is still refused for depth.
            withdrawn13 = []
            for i, key13 in enumerate(accepted13):
                log13b = io.StringIO()
                with redirect_stdout(log13b):
                    withdrawn13.append(app._submit_web_job(
                        lambda: inert_ran.append("took over"), key13, "meshtastic",
                        f"!000000{40 + i}", lambda _t: None))
        finally:
            app._start_web_worker_locked = real_launcher13
        check("a queue filled by workers that died after starting reports the backlog",
              len(accepted13) == depth13 and full13 == depth13
              and isinstance(overflow13, str) and "unavailable" in overflow13.lower()
              and "already running" not in overflow13
              and all(isinstance(a, str) and "already running" not in a for a in withdrawn13)
              and inert_ran == []
              and not any(k in app._web_endpoint_busy for k in accepted13),
              f"accepted={len(accepted13)} qsize={full13} overflow={overflow13!r} "
              f"again={sorted(set(withdrawn13))} ran={inert_ran}")
        # Wait for the last worker started during the fill to exit. The spawn helper
        # reuses a live worker on the same queue, which is correct behaviour and
        # would otherwise hand back the very thread that is about to die.
        died13 = wait_for(lambda: app._web_worker is None
                          or not app._web_worker.is_alive(), timeout=3.0)
        # Recovery has to come from ordinary admission, not from this harness waking
        # the pool itself. The submission below is refused, because the queue is still
        # full, and the order inside that refusal is what decides whether the stranded
        # entries ever drain: asking for a consumer before looking at the depth leaves
        # this same queue recovering on its own, while checking the depth first prints
        # the same apology and leaves every entry sitting there with the feature shut.
        # Nothing in this section calls the spawn helper; it only observes what the
        # refused submission left behind.
        late13 = None
        log13b = io.StringIO()
        with redirect_stdout(log13b):
            late13 = app._submit_web_job(lambda: inert_ran.append("late"),
                                         "http://127.0.0.1:4a", "meshtastic",
                                         "!0000004a", lambda _t: None)
        # Whether this arrival is itself refused depends on how fast the consumer it
        # started clears the backlog, so the assertion is about what the submission
        # caused, not about which sentence came back: a consumer was asked for, this
        # same queue drained with no help from the harness, and none of the entries
        # that were left behind by the dead workers ever reached the search backend.
        launched13 = wait_for(lambda: app._web_worker is not None
                              and app._web_worker.is_alive(), timeout=3.0)
        drained13 = wait_for(lambda: app._web_jobs.qsize() == 0
                             and app._web_jobs.unfinished_tasks == 0, timeout=10.0)
        stranded_ran = [name for name in inert_ran if name != "late"]
        check("a full-queue submission asks for a consumer that drains the backlog itself",
              died13 and launched13 and drained13 and stranded_ran == []
              and (late13 is None or ("unavailable" in late13.lower()
                                      and "already running" not in late13))
              and app._web_jobs.qsize() == 0 and app._web_jobs.unfinished_tasks == 0
              and "http://127.0.0.1:4a" not in app._web_endpoint_busy,
              f"died={died13} answer={late13!r} launched={launched13} "
              f"drained={drained13} qsize={app._web_jobs.qsize()} "
              f"unfinished={app._web_jobs.unfinished_tasks} ran={inert_ran}")
        replied13 = []
        with redirect_stdout(io.StringIO()):
            again13 = app._submit_web_job(lambda: "denver is about a mile high",
                                          "http://127.0.0.1:49", "meshtastic",
                                          "!00000049", lambda text: replied13.append(text))
        answered13 = wait_for(lambda: bool(replied13), timeout=5.0)
        # The answer and the accounting are separate facts and are read separately.
        # A worker is entitled to publish its reply before it releases its endpoint
        # slot and settles its queue entry, so sampling the counts in the same
        # instant the reply lands reads a settlement that is still in progress; a
        # forced pause at exactly that point turned correct code into a failed check.
        # Waiting for the queue to quiet down is what makes the assertion about the
        # state rather than about scheduling.
        settled13 = wait_for(lambda: app._web_jobs.qsize() == 0
                             and app._web_jobs.unfinished_tasks == 0, timeout=5.0)
        check("a request after the recovery is accepted and answered on that same queue",
              again13 is None and answered13 and settled13
              and replied13 == ["denver is about a mile high"]
              and "http://127.0.0.1:49" not in app._web_endpoint_busy,
              f"first={again13!r} replies={replied13} settled={settled13} "
              f"qsize={app._web_jobs.qsize()} unfinished={app._web_jobs.unfinished_tasks}")

        # Every retirement above has to find the pool idle. If a section leaves an
        # entry on the queue or an endpoint slot marked queued, replacing the queue
        # hides it: the entry is never run and never accounted, and the slot stays
        # busy. The helper sweeps such leftovers so the run can finish, and this is
        # where the sweep is reported instead of trusted.
        check("no section lost a job while dequeuing by hand",
              not hand_dequeue_failures, f"missing={hand_dequeue_failures}")

        # (reason, entries swept, unfinished count, stranded slots, settled in time)
        dirty = [row for row in retirement_log if row[1] or row[3] or not row[4]]
        check("no pool retirement had to sweep up an entry or a held slot",
              bool(retirement_log) and not dirty,
              f"retirements={len(retirement_log)} dirty={dirty}")

        total = len(attempted)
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
