"""Error-contract check for the shared OpenAI-compatible senders.

Every generic provider in this application reaches the model through one helper,
_send_to_openai_compatible(). The web_search work refactored that helper's request
and response handling, which is only safe if a provider that answers badly still
behaves exactly as it did before. Two things are depended on by MCP, Telegram,
MeshCore, the channel agents and the radio path: the value returned to the caller,
and the one diagnostic line printed for the operator.

Seven provider identities are driven here rather than one. Five of them (Grok,
OpenRouter, Groq, DeepSeek, Mistral) hard-code their host inside their own wrapper,
so they are driven through the shared helper with their real label and a loopback
base URL; OpenAI-Compatible and one named endpoint from config are driven through
their public entry points, so the configuration plumbing is on the path for at
least two of them. Every request is a real HTTP request to a loopback server, and
nothing in this file reaches the internet.

The expected lines are compared exactly, not as substrings, and they were taken by
running the same shapes against upstream c771eb8 rather than by reading this branch.

One line is deliberately not identical to upstream: a 200 response whose body is the
JSON document null. Upstream decoded it and then reached .get() on None, so the
operator saw "'NoneType' object has no attribute 'get'", which describes the sender
rather than the response. That wording changes on purpose here, and the case below
pins the new text so the line cannot drift back into claiming the body failed to
decode. The value returned to the caller is None either way, which is the part
callers can see.

    python tests/integration_ai_error_contract.py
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8099

replies = []        # what the loopback endpoint answers next
seen_requests = []  # path plus whether the client followed in


class ScriptedAI(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        seen_requests.append(self.path)
        status, content_type, payload = replies.pop(0)
        body = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if status in (301, 302, 307, 308):
            self.send_header("Location", "/moved")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.do_POST()

    def log_message(self, *args):
        pass


def write_config(rundir):
    cfg = {
        "ai_provider": "openai_compatible",
        "openai_compatible_url": f"http://127.0.0.1:{PORT}/v1",
        "openai_compatible_api_key": "test-key-not-a-secret",
        "openai_compatible_model": "test-model",
        "openai_compatible_timeout": 5,
        "ai_endpoints": {
            "loopback": {
                "type": "openai_compatible",
                "url": f"http://127.0.0.1:{PORT}/v1",
                "api_key": "test-key-not-a-secret",
                "model": "named-model",
                "timeout": 5,
            },
        },
        "meshtastic_enabled": False,
        "meshcore": {"enabled": False},
        "webui": {"host": "127.0.0.1", "auth": {"enabled": False}},
    }
    with open(os.path.join(rundir, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def ok_json(message):
    return 200, "application/json", {"choices": [{"message": message, "finish_reason": "stop"}]}


WARN = "\u26a0\ufe0f"

# (case label, reply, expected return value, expected warning lines as a suffix
#  after "<provider label> ")
#
# The suffixes below are what upstream c771eb8 printed for these shapes, captured
# by running the shapes against that commit. They are compared line for line
# against every warning line the sender produced, so a change in the words around
# the reason is a failure. The reason is the point: it is what an operator reads
# when a provider misbehaves, and a message that describes the sender instead of
# the response sends them to the wrong thing.
CASES = [
    ("plain answer",
     ok_json({"role": "assistant", "content": "hello"}), "hello", []),
    ("content key missing",
     ok_json({"role": "assistant"}), "[No response]", []),
    ("content explicitly null",
     ok_json({"role": "assistant", "content": None}), "", []),
    ("choices entry with no message",
     ok_json({}), "[No response]", []),
    ("no choices key at all",
     (200, "application/json", {"id": "x"}), "[No response]", []),
    # An empty choices list is an IndexError in both paths, because the sender
    # indexes choices[0] the same way it always did.
    ("empty choices list",
     (200, "application/json", {"choices": []}), None,
     ["request failed: list index out of range"]),
    # The wording of these two lines is pinned deliberately. The base sender reached
    # them through r.json(), so the decoder's own message is what an operator has
    # always seen; a refactor must not quietly turn them into a message about a
    # later None.
    ("200 with a non-JSON body",
     (200, "text/plain", "not json at all"), None,
     ["request failed: Expecting value: line 1 column 1 (char 0)"]),
    ("200 with an empty body",
     (200, "application/json", ""), None,
     ["request failed: Expecting value: line 1 column 1 (char 0)"]),
    # A body that is valid JSON but not an object: upstream reached .get() on the
    # decoded value and reported that. Same here.
    ("200 with a JSON array body",
     (200, "application/json", ["surprise"]), None,
     ["request failed: 'list' object has no attribute 'get'"]),
    ("200 with a JSON string body",
     (200, "application/json", '"hello"'), None,
     ["request failed: 'str' object has no attribute 'get'"]),
    # The one deliberate difference from upstream, spelled out in this file's
    # docstring: JSON null decoded, so the line cannot say it failed to decode.
    ("200 with a JSON null body",
     (200, "application/json", "null"), None,
     ["request failed: response body is JSON null, not a chat completion"]),
    # The error line must carry the body as raw text, not a re-parsed structure:
    # operators read these lines, and a reformatted body hides what the provider
    # actually said.
    ("400 with a JSON error body",
     (400, "application/json", {"error": {"message": "bad"}}), None,
     ['error: 400 => {"error": {"message": "bad"}}']),
    ("503 with an HTML body",
     (503, "text/html", "<html>unavailable</html>"), None,
     ["error: 503 => <html>unavailable</html>"]),
    ("429 with an empty body",
     (429, "application/json", ""), None, ["error: 429 => "]),
]

# Provider identities that go through the shared helper. The five with a hard-coded
# host are driven through the helper with their real label and a loopback host; the
# last two are public entry points whose URL, key and model come from config.
PROVIDERS = [
    ("Grok", lambda app, prompt: app._send_to_openai_compatible(
        prompt, "Grok", "test-key-not-a-secret", f"http://127.0.0.1:{PORT}/v1",
        "grok-model", 5)),
    ("OpenRouter", lambda app, prompt: app._send_to_openai_compatible(
        prompt, "OpenRouter", "test-key-not-a-secret", f"http://127.0.0.1:{PORT}/v1",
        "openrouter-model", 5)),
    ("Groq", lambda app, prompt: app._send_to_openai_compatible(
        prompt, "Groq", "test-key-not-a-secret", f"http://127.0.0.1:{PORT}/v1",
        "groq-model", 5)),
    ("DeepSeek", lambda app, prompt: app._send_to_openai_compatible(
        prompt, "DeepSeek", "test-key-not-a-secret", f"http://127.0.0.1:{PORT}/v1",
        "deepseek-model", 5)),
    ("Mistral", lambda app, prompt: app._send_to_openai_compatible(
        prompt, "Mistral", "test-key-not-a-secret", f"http://127.0.0.1:{PORT}/v1",
        "mistral-model", 5)),
    ("OpenAI-Compatible", lambda app, prompt: app.send_to_openai_compatible(prompt)),
    ("endpoint:loopback", lambda app, prompt: app.send_to_named_endpoint("loopback", prompt)),
]


def warning_lines(text):
    """Only the operator-facing warning lines, exactly as they were printed."""
    return [ln for ln in text.splitlines() if ln.startswith(WARN)]


def main():
    rundir = tempfile.mkdtemp(prefix="meshapi-errcontract-")
    write_config(rundir)
    server = HTTPServer(("127.0.0.1", PORT), ScriptedAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cwd = os.getcwd()
    sys.path.insert(0, ROOT)
    os.chdir(rundir)
    attempted = []
    failures = []

    def check(label, ok, detail=""):
        # Counted, not written down: a denominator typed by hand is how a skipped
        # check turns into a passing run.
        attempted.append(label)
        print(("PASS  " if ok else "FAIL  ") + label + ("" if ok else "   " + detail))
        if not ok:
            failures.append(label)

    try:
        app = __import__("mesh-api")

        for provider, call in PROVIDERS:
            for label, reply, expected, suffixes in CASES:
                replies.append(reply)
                buf = io.StringIO()
                try:
                    with redirect_stdout(buf):
                        got = call(app, "question")
                except BaseException as exc:  # noqa: BLE001
                    got = f"RAISED {type(exc).__name__}"
                printed = warning_lines(buf.getvalue())
                want = [f"{WARN} {provider} {suffix}" for suffix in suffixes]
                problems = []
                if got != expected:
                    problems.append(f"returned {got!r}, expected {expected!r}")
                if printed != want:
                    problems.append(f"printed {printed}, expected {want}")
                check(f"{provider}: {label}", not problems, "; ".join(problems))

        # Redirect: the plain sender keeps the pre-existing behaviour of following
        # it, and the tool loop refuses to.
        replies.extend([
            (302, "text/plain", "moved"),
            ok_json({"role": "assistant", "content": "landed"}),
        ])
        seen_requests.clear()
        with redirect_stdout(io.StringIO()):
            followed = app.send_to_openai_compatible("question")
        check("plain sender still follows redirects",
              followed == "landed" and seen_requests == ["/v1/chat/completions", "/moved"],
              f"returned {followed!r} paths={seen_requests}")

        src = open(os.path.join(ROOT, "mesh-api.py"), encoding="utf-8").read()
        check("tool loop sends allow_redirects=False", "allow_redirects=False" in src)

        # No provider may lose its API-key guard, which sits ahead of the request,
        # and the guard has to name the provider it refused.
        for provider, key_attr in (("OpenAI-Compatible", "OPENAI_COMPAT_API_KEY"),
                                   ("Grok", "GROK_API_KEY"),
                                   ("OpenRouter", "OPENROUTER_API_KEY"),
                                   ("Groq", "GROQ_API_KEY"),
                                   ("DeepSeek", "DEEPSEEK_API_KEY"),
                                   ("Mistral", "MISTRAL_API_KEY")):
            real_key = getattr(app, key_attr)
            setattr(app, key_attr, "")
            buf = io.StringIO()
            with redirect_stdout(buf):
                no_key = app._send_to_openai_compatible(
                    "question", provider, "", f"http://127.0.0.1:{PORT}/v1", "m", 5)
            setattr(app, key_attr, real_key)
            want = [f"{WARN} No {provider} API key provided."]
            check(f"{provider}: a missing API key returns None with its own warning",
                  no_key is None and warning_lines(buf.getvalue()) == want,
                  f"returned {no_key!r} printed={warning_lines(buf.getvalue())}")

        # The web_tools deadline has to reach the socket, not only the gaps between
        # calls. A search turn works out the budget left for each POST and hands it
        # to the sender; a sender that ignores that number lets one round hold a
        # connection open for the whole provider timeout after the operator's
        # deadline has already passed.
        seen_timeouts = []
        real_post = app._ai_post

        def timing_post(url, headers, payload, timeout, label, allow_redirects=True):
            seen_timeouts.append(float(timeout))
            return 200, app._AIResponse(
                {"choices": [{"message": {"content": "a mile high"}}]}, "")

        app._ai_post = timing_post
        app.web_tools = app.WebTools(
            app.WebToolsConfig(enabled=True, deadline_seconds=0.05),
            search=lambda *a, **k: [], clock=time.monotonic)
        with redirect_stdout(io.StringIO()):
            bounded = app._complete_with_web_tools(
                "how high is denver", (f"http://127.0.0.1:{PORT}/v1", "key", "m", 5.0),
                "Deadline", 5.0, True, "meshtastic", "!00000001")
        app._ai_post = real_post
        app.web_tools = None
        check("a short web_tools deadline reaches the timeout of the POST it sends",
              bounded == "a mile high" and len(seen_timeouts) == 1 and seen_timeouts[0] <= 0.05,
              f"answer={bounded!r} timeouts={seen_timeouts}")

        # One config value that cannot be represented must not stop the application
        # from starting: a Python integer is unbounded, so a hand-edited
        # deadline_seconds of 10**400 is legal JSON and an unusable number at the
        # same time.
        try:
            app.WebToolsConfig(enabled=True, deadline_seconds=int("1" + "0" * 400))
            outcome = "accepted"
        except ValueError as exc:
            outcome = f"ValueError: {exc}"
        except Exception as exc:  # noqa: BLE001
            outcome = f"{type(exc).__name__}: {exc}"
        # The message has to be actionable: it names the setting and says how big
        # the number is, without echoing four hundred digits into every log that
        # carries the warning.
        check("an unrepresentable deadline is refused as a config error, not a crash",
              outcome.startswith("ValueError")
              and "web_tools.deadline_seconds must be finite and positive" in outcome
              and "an integer with 401 digits, too large to represent" in outcome
              and "1000000" not in outcome,
              outcome[:200])

        print(f"\n{len(attempted) - len(failures)}/{len(attempted)} checks passed")
        return 1 if failures else 0
    finally:
        os.chdir(cwd)
        server.shutdown()
        sys.path.remove(ROOT)
        shutil.rmtree(rundir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
