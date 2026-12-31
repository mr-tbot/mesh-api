"""End-to-end check of web_search tool calling through the real MESH-API routing path.

This drives mesh-api.py the way the radio pipeline does — feed parse_incoming_text a
DM, inspect the HTTP bodies the app actually POSTs to an OpenAI-compatible endpoint —
and checks what reaches the radio user. The search backend is injected, so the run
makes no outbound search request.

    python tests/integration_web_tools.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8098

sent = []          # replies the app tried to put on the radio
bodies = []        # request bodies the app POSTed to the model
paths = []         # every URL path the endpoint saw, in order
redirects_sent = []  # every 302 this endpoint actually issued, with its path
redirect_mode = {"on": False}   # when set, the tool round answers 302
# When set, the endpoint answers in text on the first POST. This is the "ordinary
# chat" shape: a question the model answers from memory, which must not produce a
# research progress note.
plain_mode = {"on": False}


class ScriptedAI(BaseHTTPRequestHandler):
    """First request answers with a tool call, the follow-up answers in text."""

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        bodies.append(body)
        paths.append(self.path)
        if redirect_mode["on"] and _tool_result_seen(body):
            # The redirect case: the round that carries the tool result is
            # answered with a 302 instead of a completion. Whether the client
            # re-issues the request is the thing being checked, so the target
            # is served too, with an answer text no honest path can produce.
            redirects_sent.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/moved")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        turn = len(bodies)
        if plain_mode["on"]:
            message = {"role": "assistant", "content": "Answered without searching."}
            payload = {
                "choices": [{"message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 6,
                          "total_tokens": 46},
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if turn == 1 or (turn > 1 and not _tool_result_seen(body)):
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "arguments": json.dumps({"query": "denver elevation"}),
                    },
                }],
            }
        else:
            message = {"role": "assistant", "content": "Denver is about 5,280 feet up."}
        payload = {
            "choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 90 * turn, "completion_tokens": 12,
                      "total_tokens": 90 * turn + 12},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        """The redirect target. Reached only if the client followed the 302."""
        paths.append(self.path)
        payload = {"choices": [{"message": {
            "role": "assistant", "content": "REDIRECT-TARGET-ANSWER"},
            "finish_reason": "stop"}], "usage": {}}
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def _tool_result_seen(body):
    return any(m.get("role") == "tool" for m in body.get("messages", []))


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
        # A channel with an assigned agent is the case where a channel request
        # really reaches the model; without it the router never posts at all and a
        # "no tools on channels" check would pass on an empty request list.
        "reply_in_channels": True,
        "channel_agents": {"1": {"agent": "ai", "enabled": True}},
        "web_tools": {
            "enabled": True,
            "backend": "duckduckgo",
            "per_sender_per_minute": 2,
            "global_per_minute": 12,
            "deadline_seconds": 10,
        },
    }
    with open(os.path.join(rundir, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def _answers(app):
    """Sent lines that are a turn's answer.

    The search progress note is not one. It goes out before the answer, so a wait
    that counts every sent line returns while a searched turn is still in flight, and
    a check that then looks for an absent follow-up request passes for the wrong
    reason: with the note added, section 7 read its own notice as the reply and went
    quiet, which let a followed-redirect fault walk away green. Counting answers keeps
    the waits honest now that a searched turn produces two lines.
    """
    note = getattr(app, "WEB_TOOLS_PROGRESS_TEXT", "")
    return [s for s in sent if note not in s]


def wait_for_replies(app, count, timeout=10.0):
    """Web answers arrive from the worker thread; wait for them, briefly."""
    deadline = time.monotonic() + timeout
    while len(_answers(app)) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return len(_answers(app)) >= count


def wait_for(pred, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def wait_for_idle(app, timeout=10.0):
    """Wait until no endpoint slot is held, so a previous section's worker is done."""
    deadline = time.monotonic() + timeout
    while app._web_endpoint_busy and time.monotonic() < deadline:
        time.sleep(0.05)
    return not app._web_endpoint_busy


def main():
    # A throwaway working directory, so a rerun can never inherit the previous
    # run's config, log or archive, and nothing is written inside the checkout.
    rundir = tempfile.mkdtemp(prefix="meshapi-web-")
    write_config(rundir)

    server = HTTPServer(("127.0.0.1", PORT), ScriptedAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cwd = os.getcwd()
    os.chdir(rundir)
    sys.path.insert(0, ROOT)
    app = __import__("mesh-api")

    checks = []

    def check(name, ok, detail=""):
        checks.append((name, ok, detail))
        print(("PASS  " if ok else "FAIL  ") + name + (f"   {detail}" if detail else ""))

    # Record what the app sends and skip the anti-collision delay in-process.
    app.send_direct_chunks = lambda iface, text, dest, **kw: sent.append(text)
    app.send_broadcast_chunks = lambda iface, text, ch, **kw: sent.append(text)
    app.log_message = lambda *a, **kw: None
    real_sleep = time.sleep
    app.time.sleep = lambda s: real_sleep(0)

    def reset():
        del bodies[:]
        del sent[:]
        del paths[:]
        del redirects_sent[:]

    # 0. A stock install must not have this turned on.
    stock = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    check("stock config.json keeps web_tools off",
          not stock.get("web_tools", {}).get("enabled"))
    check("web tools came up ready with the test config",
          app.WEB_TOOLS_STATUS == "ready", app.WEB_TOOLS_STATUS)

    # Inject a fake search backend: no outbound search during the test.
    searches = []

    def fake_search(query, *, timeout, **kwargs):
        searches.append(query)
        return [{"title": "Elevation of Denver", "href": "https://example.invalid/denver",
                 "body": "Denver, Colorado is about 1,609 m (5,280 ft) above sea level."}]

    app.web_tools._search = fake_search

    # 1. A DM gets the tool loop, and the answer reaches the radio.
    reset()
    handed_off = app.parse_incoming_text("how high is Denver?", "!11223344", True, 0,
                                        network="meshtastic")
    check("DM answer was handed to the worker, not sent inline",
          handed_off is app.WEB_TOOLS_ASYNC, repr(handed_off))
    # The searched turn produces two sends, the note and then the answer, and
    # wait_for_replies counts answers rather than sends. Waiting for two sends here
    # would make the note and the answer stand in for each other everywhere else in
    # this file, and that is what let the redirect pin in section 7 go quiet when the
    # note was added.
    check("worker replied on the radio path", wait_for_replies(app, 1), f"sent={sent}")
    check("search ran through the injected backend", searches == ["denver elevation"],
          str(searches))
    check("two model requests: the call, then the answer", len(bodies) == 2, str(len(bodies)))
    first, second = bodies[0], bodies[1]
    check("first request advertised the tool",
          [t["function"]["name"] for t in first.get("tools", [])] == ["web_search"],
          str(first.get("tools")))
    check("first request kept the normal body fields",
          first.get("model") == "test-model" and first.get("max_tokens") == app.MAX_RESPONSE_LENGTH
          and first.get("parallel_tool_calls") is False,
          json.dumps({k: first.get(k) for k in ("model", "max_tokens", "parallel_tool_calls")}))
    roles = [m["role"] for m in second["messages"]]
    check("second request replayed the assistant call and the tool result",
          roles == ["system", "user", "assistant", "tool"], str(roles))
    tool_msg = second["messages"][3]
    check("tool result carries the call id and bounded text",
          tool_msg.get("tool_call_id") == "call_1" and "1,609 m" in tool_msg.get("content", ""),
          json.dumps(tool_msg)[:200])
    check("search text was not replayed as instructions",
          all(m["role"] != "system" for m in second["messages"][2:]), str(roles))
    check("radio reply is the searched answer",
          len(sent) >= 2 and "5,280 feet" in sent[-1], str(sent))
    check("a searching DM gets exactly one progress note, ahead of the answer",
          len(sent) == 2 and "looking that up" in sent[0] and "5,280 feet" in sent[1],
          str(sent))
    check("the progress note carries the AI marker like any other bot output",
          len(sent) >= 1 and sent[0].startswith(app.AI_PREFIX_TAG), repr(sent[:1]))

    # 2. A sender over web_tools.per_sender_per_minute (2 here) is refused.
    reset()
    replies = []
    for i in range(3):
        replies.append(app.parse_incoming_text(f"search {i}", "!11223344", True, 0,
                                               network="meshtastic"))
    deadline = time.monotonic() + 8
    # Two admitted searches, each a progress note plus an answer.
    while len(sent) < 4 and time.monotonic() < deadline:
        real_sleep(0.05)
    texts = " | ".join([r for r in replies if isinstance(r, str)] + sent)
    check("requests beyond the limit are refused", "busy" in texts.lower()
          or "already running" in texts.lower(),
          f"inline={[r for r in replies if isinstance(r, str)]!r} worker={sent!r}")
    check("refused requests did not start extra searches", len(searches) <= 2,
          f"searches={len(searches)} posts={len(bodies)}")

    # 3. A channel message gets no tools by default.
    reset()
    app.parse_incoming_text("how high is Denver?", "!11223344", False, 1, network="meshtastic")
    real_sleep(0.4)
    check("channel request advertises no tools", bool(bodies) and "tools" not in bodies[0],
          json.dumps(bodies[0])[:160] if bodies else "no request made")
    check("no queued channel answer appeared", not wait_for_replies(app, 1, timeout=1.0),
          str(sent))

    # 4. A caller with no message context (the MCP/Telegram shape) never gets
    #    tools, even right after a DM that did, and even when it asks for them.
    reset()
    app.parse_incoming_text("how high is Denver?", "!11223344", True, 0, network="meshtastic")
    # Drain the DM turn properly before the context-free call: the note is not the
    # answer, and the pool being idle is the real signal that the turn is over.
    wait_for_replies(app, 1)
    wait_for_idle(app, timeout=10.0)
    reset()
    out = app.get_ai_response("what is the elevation of Denver?", allow_tools=True,
                              sender_id="!11223344", network="meshtastic")
    check("sender-less get_ai_response advertises no tools",
          bool(bodies) and "tools" not in bodies[0],
          json.dumps(bodies[0])[:160] if bodies else "no request made")
    check("sender-less get_ai_response answers its own caller, not the radio",
          isinstance(out, str) and not sent, f"answer={out!r} sent={sent}")

    # 5. A DM with web_tools disabled is byte-for-byte the old one-shot request.
    reset()
    app.WEB_TOOLS_CONFIG["enabled"] = False
    app._setup_web_tools()
    check("web tools go back to disabled", app.WEB_TOOLS_STATUS == "disabled"
          and app.web_tools is None, app.WEB_TOOLS_STATUS)
    reply = app.parse_incoming_text("plain question", "!11223344", True, 0, network="meshtastic")
    check("disabled config answers inline", isinstance(reply, str), repr(reply))
    check("disabled config sends the unchanged body",
          len(bodies) == 1 and "tools" not in bodies[0]
          and [m["role"] for m in bodies[0]["messages"]] == ["system", "user"],
          json.dumps(bodies[0])[:200])
    app.WEB_TOOLS_CONFIG["enabled"] = True
    app._setup_web_tools()
    app.web_tools._search = fake_search

    # 6. One in-flight job per endpoint: a second search while one runs is refused.
    reset()
    release = threading.Event()

    def slow_search(query, *, timeout, **kwargs):
        release.wait(5)
        return [{"title": "t", "href": "https://example.invalid", "body": "b"}]

    app.web_tools._search = slow_search
    first = app.parse_incoming_text("first slow search", "!0000000a", True, 0,
                                    network="meshtastic")
    deadline = time.monotonic() + 3
    while not app._web_endpoint_busy and time.monotonic() < deadline:
        real_sleep(0.02)
    second = app.parse_incoming_text("second slow search", "!0000000b", True, 0,
                                     network="meshtastic")
    check("second concurrent search refused as busy",
          first is app.WEB_TOOLS_ASYNC and "already running" in (second or ""),
          repr(second))
    release.set()

    # 7. The tool round does not follow a redirect. A redirect can move the request
    #    to another host, and what survives the move is the client's choice: for
    #    requests 2.34.2 a same-origin 301/302/303 re-sends as GET with the
    #    Authorization header kept and the body dropped, a same-origin 307/308 keeps
    #    both, and once the host or port changes the header is dropped while a
    #    307/308 still re-sends the body. The plain sender does follow redirects, and
    #    that is pinned in tests/integration_ai_error_contract.py; the difference
    #    here is deliberate, because a search round is already carrying text from
    #    outside pages and the completion it parses should come from the endpoint the
    #    operator configured or nowhere. A fresh sender id is used because the rate
    #    limiter has already spent this conversation's budget.
    # The waits are on the scenario, not on the radio: a previous section leaves a
    # worker finishing a slow search, and that worker's reply would satisfy a wait on
    # sent messages immediately, which reads the endpoint while the second model POST
    # is still in flight. So wait for the pool to be idle, then for the endpoint to
    # have seen both rounds.
    idle = wait_for_idle(app, timeout=10.0)
    reset()
    redirect_mode["on"] = True
    app.parse_incoming_text("redirect this search", "!0000000d", True, 0,
                            network="meshtastic")
    two_rounds = wait_for(lambda: len(paths) >= 2, timeout=8.0)
    got_reply = wait_for_replies(app, 1, timeout=4.0)
    redirect_mode["on"] = False
    # The stimulus has to be proven, not assumed. A check that only looks for the
    # absence of a follow-up request passes just as well when the fixture stopped
    # issuing the redirect at all, which is how a pin like this quietly dies.
    check("the redirect fixture really answered the tool round with a 302",
          bool(redirects_sent) and "/moved" not in redirects_sent,
          f"redirects_sent={redirects_sent} paths={paths}")
    check("a redirected tool round does not re-issue the request to the redirect target",
          idle and two_rounds and len(paths) >= 2 and "/moved" not in paths,
          f"idle={idle} two_rounds={two_rounds} paths={paths} posts={len(bodies)} "
          f"reply={got_reply} sent={sent}")
    check("a redirected tool round cannot answer with text from the redirect target",
          all("REDIRECT-TARGET" not in s for s in sent), f"sent={sent}")

    # 8. The progress note. It exists because a searched turn is silent for the
    #    length of a model call, a search and a second model call, and silence is
    #    also what a dropped message looks like. The three things worth pinning are
    #    that ordinary chat stays silent, that the switch works, and that the note
    #    never goes out through an interface that was replaced mid-turn.
    wait_for_idle(app, timeout=10.0)
    reset()
    plain_mode["on"] = True
    app.parse_incoming_text("what is your name?", "!0000000e", True, 0, network="meshtastic")
    got_plain = wait_for_replies(app, 1, timeout=6.0)
    plain_mode["on"] = False
    check("an answer the model gives from memory sends no progress note",
          got_plain and len(sent) == 1 and "looking that up" not in sent[0], str(sent))

    # The searched turn has to end with its answer, not with the note. This is the
    # ordering the waits in this file now depend on: the note is the first line of a
    # searched turn and never the last.
    reset()
    app.parse_incoming_text("how high is Denver?", "!00000011", True, 0, network="meshtastic")
    settled = wait_for_idle(app, timeout=10.0)
    check("a searched turn ends with its answer rather than with the progress note",
          settled and len(sent) == 2 and "looking that up" in sent[0]
          and "looking that up" not in sent[-1], str(sent))
    # The waits in this file are only honest if the helper really separates the two
    # lines, so the helper is checked rather than trusted. A fixture that counts the
    # note as an answer is a fixture that stops noticing faults: that is exactly how
    # the redirect pin in section 7 went quiet when the note was added.
    check("the harness does not read the progress note as the turn's answer",
          len(_answers(app)) == 1 and len(sent) == 2, f"answers={_answers(app)} sent={sent}")

    reset()
    app.WEB_TOOLS_CONFIG["progress_notice"] = False
    app.parse_incoming_text("how high is Denver?", "!0000000f", True, 0, network="meshtastic")
    answered_off = wait_for_replies(app, 1, timeout=6.0)
    app.WEB_TOOLS_CONFIG["progress_notice"] = True
    check("progress_notice false drops the note and keeps the searched answer",
          answered_off and all("looking that up" not in s for s in sent), str(sent))

    # The stale-interface case is driven directly: timing a radio reconnect to land
    # between the search and the note is not reproducible, and the guard is a
    # property of the captured context rather than of the turn.
    reset()
    stale = app._MessageCtx(network="meshtastic", sender_id="!00000010", is_direct=True,
                            channel_idx=0, reply_to_ts=1, reply_target=None,
                            send_gen=app.mesh_interface_send_gen - 1)
    app._send_search_notice(stale)
    check("a progress note is not sent through an interface that was replaced",
          not sent, str(sent))
    live = app._MessageCtx(network="meshtastic", sender_id="!00000010", is_direct=True,
                           channel_idx=0, reply_to_ts=1, reply_target=None,
                           send_gen=app.mesh_interface_send_gen)
    app._send_search_notice(live)
    check("a progress note on a live interface reaches the asking DM",
          len(sent) == 1 and sent[0].startswith(app.AI_PREFIX_TAG)
          and "looking that up" in sent[0], str(sent))
    check("no note is built for a caller that has no message to answer",
          app._search_progress_callback(None) is None)
    # A quoted boolean means off to the operator who wrote it, and the documented
    # default is on, so the reading rule here has to match the one used for the
    # scope flags rather than bool("false").
    app.WEB_TOOLS_CONFIG["progress_notice"] = "false"
    check("a quoted progress_notice falls back to the documented default",
          app._search_progress_callback(live) is not None)
    app.WEB_TOOLS_CONFIG["progress_notice"] = False
    check("a real false progress_notice builds no callback",
          app._search_progress_callback(live) is None)
    app.WEB_TOOLS_CONFIG["progress_notice"] = True

    # 9. The settings page. There is no browser in this suite, so these are source
    #    pins on the page the app serves: the fields exist, they are wired in both
    #    directions, and the form cannot quietly narrow the feature or delete the
    #    tuning keys it does not show. They are pinned against the code's own
    #    defaults so the two cannot drift apart.
    src = open(os.path.join(ROOT, "mesh-api.py"), encoding="utf-8").read()
    for cid, default_on in (("cfg_web_tools_enabled", False), ("cfg_web_tools_allow_dms", True),
                            ("cfg_web_tools_allow_channels", False),
                            ("cfg_web_tools_progress_notice", True)):
        wire = f"wt.{cid.split('cfg_web_tools_')[1]}"
        check(f"settings page carries {cid}",
              f'<input type="checkbox" id="{cid}">' in src
              and f"setCfgVal('{cid}'" in src and f"cfgVal('{cid}')" in src,
              wire)
    check("the form shows each switch at the default the code uses",
          "wt.enabled === true" in src and "wt.allow_dms !== false" in src
          and "wt.allow_channels === true" in src
          and "wt.progress_notice !== false" in src
          and app._WEB_TOOLS_BOOL_DEFAULTS["allow_dms"] is True
          and app._WEB_TOOLS_BOOL_DEFAULTS["allow_channels"] is False
          and app._WEB_TOOLS_BOOL_DEFAULTS["progress_notice"] is True)
    check("saving the form keeps web_tools keys it has no field for",
          "cfg.web_tools = Object.assign({}, (_loadedConfig && _loadedConfig.web_tools) || {}"
          in src)
    check("the shipped config carries progress_notice as a real boolean",
          isinstance(stock.get("web_tools", {}).get("progress_notice"), bool),
          repr(stock.get("web_tools", {}).get("progress_notice")))
    req_lines = [line.strip() for line in
                 open(os.path.join(ROOT, "requirements.txt"), encoding="utf-8").read().splitlines()]
    check("requirements installs ddgs instead of leaving it to the operator",
          any(line.startswith("ddgs>=") for line in req_lines if not line.startswith("#")))

    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} integration checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    server.shutdown()
    os.chdir(cwd)
    sys.path.remove(ROOT)
    shutil.rmtree(rundir, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
