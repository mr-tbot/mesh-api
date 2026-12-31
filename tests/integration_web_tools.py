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


def wait_for_replies(app, count, timeout=10.0):
    """Web answers arrive from the worker thread; wait for them, briefly."""
    deadline = time.monotonic() + timeout
    while len(sent) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return len(sent) >= count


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
    handed_off = app.parse_incoming_text("how high is Denver?", "!dfffd31d", True, 0,
                                        network="meshtastic")
    check("DM answer was handed to the worker, not sent inline",
          handed_off is app.WEB_TOOLS_ASYNC, repr(handed_off))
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
          sent and "5,280 feet" in sent[0], str(sent))

    # 2. A sender over web_tools.per_sender_per_minute (2 here) is refused.
    reset()
    replies = []
    for i in range(3):
        replies.append(app.parse_incoming_text(f"search {i}", "!dfffd31d", True, 0,
                                               network="meshtastic"))
    deadline = time.monotonic() + 8
    while len(sent) < 3 and time.monotonic() < deadline:
        real_sleep(0.05)
    texts = " | ".join([r for r in replies if isinstance(r, str)] + sent)
    check("requests beyond the limit are refused", "busy" in texts.lower()
          or "already running" in texts.lower(),
          f"inline={[r for r in replies if isinstance(r, str)]!r} worker={sent!r}")
    check("refused requests did not start extra searches", len(searches) <= 2,
          f"searches={len(searches)} posts={len(bodies)}")

    # 3. A channel message gets no tools by default.
    reset()
    app.parse_incoming_text("how high is Denver?", "!dfffd31d", False, 1, network="meshtastic")
    real_sleep(0.4)
    check("channel request advertises no tools", bool(bodies) and "tools" not in bodies[0],
          json.dumps(bodies[0])[:160] if bodies else "no request made")
    check("no queued channel answer appeared", not wait_for_replies(app, 1, timeout=1.0),
          str(sent))

    # 4. A caller with no message context (the MCP/Telegram shape) never gets
    #    tools, even right after a DM that did, and even when it asks for them.
    reset()
    app.parse_incoming_text("how high is Denver?", "!dfffd31d", True, 0, network="meshtastic")
    wait_for_replies(app, 1)
    reset()
    out = app.get_ai_response("what is the elevation of Denver?", allow_tools=True,
                              sender_id="!dfffd31d", network="meshtastic")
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
    reply = app.parse_incoming_text("plain question", "!dfffd31d", True, 0, network="meshtastic")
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
