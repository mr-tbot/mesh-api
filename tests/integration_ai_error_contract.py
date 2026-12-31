"""Error-contract check for the shared OpenAI-compatible sender.

The web_search work refactored the request/response handling of every generic
provider into shared helpers. That is only safe if a provider that answers badly
still behaves exactly as it did before: the return value, and the one diagnostic
line that gets printed, are what MCP, Telegram, MeshCore and the channel agents
already depend on.

Each shape below is pushed through the real sender against a loopback endpoint,
and both the returned value and the printed line are compared with the contract
that upstream c771eb8 established. The last case is a redirect, where the two
paths are deliberately different: the plain sender keeps the requests default,
while a tool round must not walk the same API key to another host.

    python tests/integration_ai_error_contract.py
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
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
        "meshtastic_enabled": False,
        "meshcore": {"enabled": False},
        "webui": {"host": "127.0.0.1", "auth": {"enabled": False}},
    }
    with open(os.path.join(rundir, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def ok_json(message):
    return 200, "application/json", {"choices": [{"message": message, "finish_reason": "stop"}]}


# (label, reply, expected return, expected substring of the printed line)
CASES = [
    ("plain answer",
     ok_json({"role": "assistant", "content": "hello"}), "hello", None),
    ("content key missing",
     ok_json({"role": "assistant"}), "[No response]", None),
    ("content explicitly null",
     ok_json({"role": "assistant", "content": None}), "", None),
    ("empty choices list",
     (200, "application/json", {"choices": []}), None, "request failed"),
    ("choices entry with no message",
     ok_json({}), "[No response]", None),
    # The wording of this line is pinned deliberately. The base sender reached it
    # through r.json(), so a decoded-JSON message is what an operator has always
    # seen; a refactor must not quietly turn it into a message about a later None.
    ("200 with a non-JSON body",
     (200, "text/plain", "not json at all"), None,
     "request failed: Expecting value:"),
    ("200 with a JSON array body",
     (200, "application/json", ["surprise"]), None, "request failed"),
    # The error line must carry the body as raw text, not a re-parsed structure:
    # operators read these lines, and a reformatted body hides what the provider
    # actually said.
    ("400 with a JSON error body",
     (400, "application/json", {"error": {"message": "bad"}}), None,
     'error: 400 => {"error": {"message": "bad"}}'),
    ("503 with an HTML body",
     (503, "text/html", "<html>unavailable</html>"), None,
     "error: 503 => <html>unavailable</html>"),
    ("429 with an empty body",
     (429, "application/json", ""), None, "error: 429 => "),
]


def main():
    rundir = tempfile.mkdtemp(prefix="meshapi-errcontract-")
    write_config(rundir)
    server = HTTPServer(("127.0.0.1", PORT), ScriptedAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cwd = os.getcwd()
    sys.path.insert(0, ROOT)
    os.chdir(rundir)
    try:
        app = __import__("mesh-api")
        failures = []
        for label, reply, expected, expect_line in CASES:
            replies.append(reply)
            buf = io.StringIO()
            try:
                with redirect_stdout(buf):
                    got = app.send_to_openai_compatible("question")
            except BaseException as exc:  # noqa: BLE001
                got = f"RAISED {type(exc).__name__}"
            printed = buf.getvalue()
            problems = []
            if got != expected:
                problems.append(f"returned {got!r}, expected {expected!r}")
            if expect_line is not None and expect_line not in printed:
                problems.append(f"printed {printed.strip()!r}, expected a line containing {expect_line!r}")
            if expect_line is None and "request failed" in printed:
                problems.append(f"unexpected failure line: {printed.strip()!r}")
            status = "PASS" if not problems else "FAIL"
            print(f"{status}  {label}" + ("" if not problems else " -- " + "; ".join(problems)))
            if problems:
                failures.append(label)

        # Redirect: the plain sender keeps the pre-existing behaviour of following
        # it, and the tool loop refuses to.
        replies.extend([
            (302, "text/plain", "moved"),
            ok_json({"role": "assistant", "content": "landed"}),
        ])
        seen_requests.clear()
        with redirect_stdout(io.StringIO()):
            followed = app.send_to_openai_compatible("question")
        plain_followed = followed == "landed" and seen_requests == ["/v1/chat/completions", "/moved"]
        print(("PASS" if plain_followed else "FAIL")
              + f"  plain sender still follows redirects ({seen_requests})")
        if not plain_followed:
            failures.append("redirect followed by plain sender")

        src = open(os.path.join(ROOT, "mesh-api.py"), encoding="utf-8").read()
        tool_refuses = "allow_redirects=False" in src
        print(("PASS" if tool_refuses else "FAIL")
              + "  tool loop sends allow_redirects=False")
        if not tool_refuses:
            failures.append("tool loop redirect refusal")

        # No provider may lose its API-key guard, which sits ahead of the request.
        app.OPENAI_COMPAT_API_KEY = ""
        buf = io.StringIO()
        with redirect_stdout(buf):
            no_key = app.send_to_openai_compatible("question")
        key_ok = no_key is None and "No OpenAI-Compatible API key" in buf.getvalue()
        print(("PASS" if key_ok else "FAIL") + "  missing API key returns None with its own warning")
        if not key_ok:
            failures.append("API key guard")

        print(f"\n{len(CASES) + 3 - len(failures)}/{len(CASES) + 3} checks passed")
        return 1 if failures else 0
    finally:
        os.chdir(cwd)
        server.shutdown()
        sys.path.remove(ROOT)
        shutil.rmtree(rundir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
