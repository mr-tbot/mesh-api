# MESH-API Configuration Reference

Core MESH-API settings live in [config.json](config.json) and control the
connection, AI provider, messaging, and emergency-alert behavior. For the
project overview see [README.md](README.md); for per-extension settings see
[EXTENSIONS.md](EXTENSIONS.md).

> **Integration-specific settings** (Discord, Home Assistant, Slack, Telegram,
> etc.) are configured **per-extension** in `extensions/<name>/config.json`, not
> here. Manage them from the WebUI **🧩 Extensions** manager or by editing the
> files directly. See [INTEGRATIONS.md](INTEGRATIONS.md) for the common ones.

> **Tip:** You usually don't need to hand-edit `config.json`. The dashboard's
> **⚙️ Config** editor provides a friendly form for every core setting, plus a
> Raw JSON tab and the re-runnable **🧙 Setup Wizard**. See the
> [Web UI section of the README](README.md#web-ui--dashboard).

---

## Default `config.json`

```json
{
  "debug": false,                          // Enable verbose debug logging
  "use_mesh_interface": false,             // Set true to use the Meshtastic mesh interface
  "use_wifi": false,                       // Set true to connect to your node via WiFi instead of serial
  "wifi_host": "MESHTASTIC NODE IP HERE",  // IP address of your Meshtastic device (WiFi mode)
  "wifi_port": 4403,                       // TCP port for WiFi connection (default 4403)

  "use_bluetooth": false,                   // Set true to connect to your node via Bluetooth Low Energy (BLE)
  "ble_address": "",                        // BLE MAC address or UUID of your node (leave empty for auto-scan)

  "extensions_path": "./extensions",       // Path to the extensions directory

  "ai_respond_on_longfast": false,         // Do NOT auto-respond on LongFast (channel 0) — enable only with mesh/community consent
  "respond_to_mqtt_messages": false,       // If true, the bot responds to messages that arrived via MQTT (off by default to prevent multi-replies)

  "nodes_online_window_sec": 7200,         // Time window (seconds) for /nodes-XY online count

  "serial_port": "/dev/ttyUSB0",           // Serial port if using USB (e.g., /dev/ttyUSB0 on Linux, COMx on Windows)
  "serial_baud": 460800,                   // Baud rate for serial connections (lower for long USB runs)

  "ai_command": "",                        // Randomized per-install AI command suffix (e.g., "/ai-9z") — generated on first run to prevent collisions
  "ai_provider": "lmstudio, openai, ollama, claude, gemini, grok, openrouter, groq, deepseek, mistral, or openai_compatible",
  "system_prompt": "You are a helpful assistant responding to mesh network chats. Respond in as few words as possible while still answering fully.",

  // --- LM Studio ---
  "lmstudio_url": "http://localhost:1234/v1/chat/completions",
  "lmstudio_chat_model": "MODEL IDENTIFIER HERE",
  "lmstudio_embedding_model": "TEXT EMBEDDING MODEL IDENTIFIER HERE",
  "lmstudio_timeout": 60,

  // --- OpenAI ---
  "openai_api_key": "",
  "openai_model": "gpt-4.1-mini",
  "openai_timeout": 60,

  // --- Ollama ---
  "ollama_url": "http://localhost:11434/api/generate",
  "ollama_model": "llama3",
  "ollama_timeout": 60,
  "ollama_max_parallel": 1,               // Max concurrent Ollama requests (useful on low-power hardware)
  "ollama_options": {},                    // Optional generation overrides (e.g., {"num_ctx": 2048, "temperature": 0.2})
  "ollama_keep_alive": "10m",             // Keep model loaded for this duration; "0" to unload immediately

  // --- Claude ---
  "claude_api_key": "",
  "claude_model": "claude-sonnet-4-20250514",
  "claude_timeout": 60,

  // --- Gemini ---
  "gemini_api_key": "",
  "gemini_model": "gemini-2.0-flash",
  "gemini_timeout": 60,

  // --- Grok ---
  "grok_api_key": "",
  "grok_model": "grok-3",
  "grok_timeout": 60,

  // --- OpenRouter ---
  "openrouter_api_key": "",
  "openrouter_model": "openai/gpt-4.1-mini",
  "openrouter_timeout": 60,

  // --- Groq ---
  "groq_api_key": "",
  "groq_model": "llama-3.3-70b-versatile",
  "groq_timeout": 60,

  // --- DeepSeek ---
  "deepseek_api_key": "",
  "deepseek_model": "deepseek-chat",
  "deepseek_timeout": 60,

  // --- Mistral ---
  "mistral_api_key": "",
  "mistral_model": "mistral-small-latest",
  "mistral_timeout": 60,

  // --- OpenAI-Compatible (any provider with an OpenAI-compatible API) ---
  "openai_compatible_api_key": "",
  "openai_compatible_url": "",
  "openai_compatible_model": "",
  "openai_compatible_timeout": 60,

  // --- Channel names ---
  "channel_names": {
    "0": "LongFast",
    "1": "Channel 1",
    "2": "Channel 2",
    "3": "Channel 3",
    "4": "Channel 4",
    "5": "Channel 5",
    "6": "Channel 6",
    "7": "Channel 7",
    "8": "Channel 8",
    "9": "Channel 9"
  },

  "reply_in_channels": true,              // Allow AI to reply in broadcast channels
  "reply_in_directs": true,               // Allow AI to reply in direct messages

  "chunk_size": 200,                      // Maximum size for message chunks (bytes)
  "max_ai_chunks": 5,                     // Maximum number of chunks per AI response
  "chunk_delay": 10,                      // Delay (seconds) between chunks to reduce congestion

  "local_location_string": "@ YOUR LOCATION HERE",  // Location label for your node
  "ai_node_name": "Mesh-API-Alpha",       // Display name for your AI node

  "force_node_num": null,                 // Override the node number (null = auto-detect)
  "max_message_log": 0,                   // Max messages to log (0 = unlimited)

  // --- Emergency Alerts: Twilio SMS ---
  "enable_twilio": false,
  "enable_smtp": false,
  "alert_phone_number": "+15555555555",
  "twilio_sid": "TWILIO_SID",
  "twilio_auth_token": "TWILIO_AUTH_TOKEN",
  "twilio_from_number": "+14444444444",
  "twilio_inbound_target": "channel",      // "channel" or "node" for inbound SMS routing
  "twilio_inbound_channel_index": 1,
  "twilio_inbound_node": "!FFFFFFFF",

  // --- Emergency Alerts: SMTP Email ---
  "smtp_host": "SMTP HOST HERE",
  "smtp_port": 465,                       // 465 for SSL, 587 for TLS
  "smtp_user": "SMTP USER HERE",
  "smtp_pass": "SMTP PASS HERE",
  "alert_email_to": "ALERT EMAIL HERE"
}
```

> **Note:** Discord, Home Assistant, Slack, Telegram, and all other
> integration-specific settings have been moved to the
> [Extensions System](EXTENSIONS.md). Each extension has its own `config.json`
> under `extensions/<name>/`. You can manage them via the WebUI Extensions
> Manager or by editing the files directly.

### Multi-radio blocks (v0.7.0+)

In addition to the core keys above, the v0.7.x multi-radio architecture adds
these top-level blocks (all configurable from the **⚙️ Config** editor and the
**🧙 Setup Wizard**):

- `meshtastic_enabled` — set `false` to run a **MeshCore-only / standalone** node.
- `default_send_network` — `auto` (whichever radios are connected) / `meshtastic` / `meshcore` / `both`.
- `meshcore` — the MeshCore radio (connection type `serial`/`tcp`/`ble`, port/host/address, adverts, channel bridging).
  - **BLE keys:** `ble_address` (blank = scan for a `MeshCore-*` device) and `ble_pin` (the 6-digit pairing passkey, if your node requires one). On Linux, MESH-API auto-registers a BlueZ pairing agent (via `bt-agent` from the `bluez-tools` package) that supplies `ble_pin` during pairing — install `bluez-tools` (`sudo apt install bluez-tools`) for automatic BLE pairing, and make sure the Bluetooth adapter is powered/unblocked. If the link keeps dropping right after connecting, it's usually **weak signal** — the connection banner shows the node's RSSI. Both keys are editable in the **⚙️ Config** editor and the **Setup Wizard**.
- `webui` — dashboard and API access control: `host` (bind address), `auth` (optional login, API token, `protect_api`, `exempt_paths`), `redact_secrets`. See **WebUI access control** below.
- `mcp` — the [MCP server](README.md#mcp-server-model-context-protocol) (disabled by default, bearer-token auth).
- `firmware` — firmware/software update-checker settings.
- `web_tools` — opt-in `web_search` tool calling for OpenAI-compatible endpoints (off by default). See **Web search tool calling** below.

See the [CHANGELOG](CHANGELOG.md) entry for **v0.7.0 Beta** for details on each block.

---

## Web search tool calling

`web_tools` lets the model ask for a web search instead of answering only from what
it already knows. It is **off by default**, and nothing in the AI path changes until
you turn it on.

The search package is listed in `requirements.txt`, so a container install and a
`pip install -r requirements.txt` source install both have it already. It costs about
33 MB installed, almost all of it the `lxml` and `primp` binaries.

Turn the feature on from the **Web Search** section of the settings page, or in
`config.json`:

```json
"web_tools": {
  "enabled": true,
  "backend": "duckduckgo",
  "endpoints": []
}
```

The settings page carries four switches for this feature: **Allow web search**,
**Answer from the web in direct messages**, **Answer from the web in channels**, and
the progress note described below. Everything in the limits table stays on the raw
JSON tab. Changes on the settings page take effect after a restart.

**What it covers.** Only routes that use the OpenAI-compatible chat/completions API:
the `grok`, `openrouter`, `groq`, `deepseek`, `mistral` and `openai_compatible`
providers, plus **any** named endpoint in `ai_endpoints` that you list by name in
`web_tools.endpoints` (a named endpoint's `type` only selects a default URL; all of
them are driven through the same request builder, so all of them can carry a tool
call). Listing any name in `web_tools.endpoints` means *only* those endpoints: the
globally selected provider then keeps its plain request.

LM Studio, the built-in `openai` route, Ollama, Claude, Gemini, Home Assistant and
extension providers (Hermes, OpenClaw) have their own senders and payloads and are not
touched. An endpoint you do not list keeps getting the plain one-shot request it always
got.

**Who gets it.** Direct messages only, unless you set `allow_channels` to `true`.
Meshtastic channel 0 stays excluded even then, matching `ai_respond_on_longfast`;
MeshCore's channel 0 follows the ordinary channel rule, as everywhere else in the
router. `allow_dms` (default `true`) is the other side of that switch. Both must be
written as real JSON booleans: `"false"` is not `false`, and a value that is not a
boolean falls back to the documented default with a warning at startup rather than
silently widening who can trigger a search.

**While it is searching.** A searched turn costs a model call, a search and a second
model call, and from the radio side that wait looks exactly like a dropped message. So
the bot sends one short line, `One moment, looking that up.`, to the message that asked,
at the moment the first search starts. Once per request, not once per round; never for an
answer the model gives from memory; never to a caller that has no message to answer. Set
`progress_notice` to `false` to drop it. The wording is a constant rather than a config
string: it is radio traffic sharing a 200-byte packet with the AI marker, and making it
configurable invites a per-install tuning debate nobody asked for. It is deliberately not
model output, so "working" and "answered" stay distinguishable.

Calls with no message context — the MCP `mesh_ai_query` tool, Telegram convenience
commands, the WebUI, and any extension that calls the AI helper directly — never get
tools, because there is no identity to hold a search against. Context is passed with
the request rather than remembered per thread, so a context-free call can never
inherit the routing, or the search permission, of the message that happened to be
handled before it on the same thread.

**Limits, and what they do and do not bound:**

| Key | Default | Meaning |
| --- | --- | --- |
| `max_tool_calls` | 2 | Search calls allowed across one request, not per round. |
| `max_tool_rounds` | 2 | Follow-up model calls after a search. At most 3 model POSTs total. |
| `max_results` | 5 | Search hits returned to the model. |
| `max_snippet_chars` | 360 | Per-hit snippet length. |
| `max_result_chars` | 3200 | Total search text added to one request. |
| `deadline_seconds` | 30 | Timeout budget for one executed request turn (its model call plus any search that call triggers), counted from when that turn starts rather than from when the request was queued. A turn that runs several model calls in sequence gets the budget measured from the start of the turn, so the calls share it. Each model POST gets the smaller of the endpoint timeout and the budget left as its connect/read timeout, and the search library gets the budget left. No new model POST or search starts once the budget has been used up. It is not a wall-clock cap on the answer: a provider that keeps trickling a response is still read to the end and its answer is still used, so the reply can land after the budget is gone and nothing bounds how far after. |
| `per_sender_per_minute` | 2 | Admissions per radio sender per minute. |
| `global_per_minute` | 12 | Admissions across the installation per minute. |
| `max_queue` | 3 | Jobs allowed to wait (1 to 32; at least one, plus the one in flight). A written `0` is accepted and treated as 1 with a warning, because `0` means *unbounded* to the queue object, which is the opposite of what writing 0 looks like. |
| `backend` | `duckduckgo` | One named engine. `auto`/`all` are rejected: they would fan out to several engines at once. |
| `region` | `us-en` | Search region passed to the engine. |

Search answers are **not** retained: nothing is written to disk, and the search text
is not replayed into later turns. Provider token usage is reported per POST for logging
only, not billed or capped — a searched request resends the conversation, so its input
count is not the cost of the search itself.

The per-sender and global limits are token buckets, not sliding windows: after an idle
minute a sender can spend its whole allowance at once (`per_sender_per_minute`
searches back to back), and one endpoint still only runs one search at a time.

What the deadline does **not** do: it never cancels a model call or a search that is
already in flight, and it is not a delivery deadline. A transport timeout is a
connect/read timeout, not a total wall clock, so a provider that dribbles a response
every few seconds is still completed and its answer is still sent, measurably after the
budget expired. What it bounds is the timeout given to each operation and whether any
further operation in that round is started at all.

**What is still exposed.** Turn search on only where you accept these:

- A searched page can contain text written to steer the model. Search results are
  passed to the model as data, the tool budget is enforced in code rather than by
  asking the model to behave, and the model gets no fetch, send or shell tool — but
  a malicious page can still make the answer wrong or trick the model into
  requesting a search that leaks part of the conversation to a search engine.
- Searches leave your host: the query and your public egress address go to the search
  engine, and the question and search text go to whichever model provider you use.
- Every search is a request to an outside service. The rate limits above are the only
  cost ceiling; there is no per-day spend cap.
- Web-enabled requests from the radio are answered on a single bounded worker thread,
  including the built-in AI command, so the radio receive path stays responsive: a
  search costs two model calls plus a lookup, and answering that inline would stall
  every inbound message behind it, a following `/emergency` included. It means the
  answer can arrive seconds after the question, and out of order with a later message
  from the same person. Only one search runs per model endpoint at a time and the
  backlog is capped by `max_queue`; when the backlog is full you get an apology
  instead of a silent drop, and it says the feature is unavailable rather than busy when
  nothing is actually running, so a failed start cannot wedge it shut. Calls with no message context stay inline one-shot
  requests on the caller's own thread.
- The answer is addressed to the message that asked for it. If the Meshtastic radio
  reconnects while a search is running, the queued answer is dropped with a log line
  instead of being pushed through the replacement connection, and the question stands
  unanswered until you ask again.
- A searched answer is put through the same output sanitizer and length limit as every
  other AI reply.
- Tool rounds never follow a redirect: a model endpoint that answers with one gets a
  non-200 that is handled as no completion, instead of a second request somewhere else.
  A redirect can change the destination of a tool round, including to a different host,
  and what survives the move is up to the client: measured against `requests` 2.34.2, a
  same-origin 301/302/303 re-sends as GET with the `Authorization` header kept and the
  request body dropped, a same-origin 307/308 re-sends as POST with both kept, and once
  the host or port changes the header is dropped while a 307/308 still re-sends the
  body. Either way, the completion the loop would parse comes from a destination the
  operator did not configure, and a search round is already handling text from outside
  pages. Refusing the redirect keeps the destination fixed rather than depending on
  which of those rules applies. (The plain senders keep the `requests` default; this
  applies only to tool rounds.)

Web fetch (`web_fetch`) is deliberately **not** part of this. Fetching a model-chosen
URL from a machine that also holds your configuration and talks to your radios needs
an egress boundary (address validation, redirect revalidation, byte and time caps)
that search does not, and the extraction library's dependency chain currently declares
a GPL-incompatible license. Treat that as a separate feature with its own design.

---

## Other Important Settings

- **Logging & Archives:**
  - Script logs are stored in `script.log` and message logs in `messages.log`.
  - An archive is maintained in `messages_archive.json` to keep recent messages.

- **Device Connection:**
  - Configure the connection method for your Meshtastic device by setting either the `"serial_port"` or enabling `"use_wifi"` along with `"wifi_host"` and `"wifi_port"`.
  - For Bluetooth Low Energy (BLE) connections, set `"use_bluetooth": true` and optionally provide `"ble_address"` with the device MAC address or UUID. Leave `"ble_address"` empty for auto-scan. Requires the `bleak` Python package.
  - Alternatively, enable `"use_mesh_interface"` if applicable.
  - Connection priority: WiFi TCP > Bluetooth BLE > MeshInterface > USB Serial.
  - Baud Rate is optionally set if you need — this is for longer USB runs (roof nodes connected via USB) and bad USB connections.

- **Message Routing & Commands:**
  - Custom commands can be added in `commands_config.json` (or built visually in the **⚙️ Config** editor).
  - The WebUI Dashboard (accessible at [http://localhost:5000/dashboard](http://localhost:5000/dashboard)) displays messages and node status.

- **AI Provider Settings:**
  - Adjust `"ai_provider"` and related API settings (timeouts, models, etc.) for any of the 12 supported providers: LM Studio, OpenAI, Ollama, Claude, Gemini, Grok, OpenRouter, Groq, DeepSeek, Mistral, or any OpenAI-compatible endpoint. See [INTEGRATIONS.md](INTEGRATIONS.md#llm-api-integration).

- **Extensions:**
  - Integration-specific settings (Discord, Home Assistant, Slack, Telegram, etc.) are configured per-extension in `extensions/<name>/config.json`. Use the WebUI Extensions Manager to enable, disable, and configure extensions without editing files directly.

- **Security:**
  - If using the Home Assistant extension with PIN protection, follow the specified format (`PIN=XXXX your message`) to ensure messages are accepted.
  - If you expose the WebUI beyond localhost, protect access to the dashboard since configuration files may contain secrets (API keys, tokens). Use the `webui` block (below).

### WebUI access control

The dashboard and its HTTP API can read and rewrite `config.json`, send to the mesh,
restart MESH-API and (if allowed) flash firmware. By default it listens on every network
interface with **no login**, and MESH-API prints a warning at startup when that is the case.

You can set everything below in the dashboard: **⚙️ Config → 🔐 WebUI Access**.

```jsonc
"webui": {
  "host": "0.0.0.0",            // 127.0.0.1 = reachable from this machine only
  "auth": {
    "enabled": true,            // turn the login on
    "username": "admin",
    "password": "",             // blank = generate one on the next start, save it here, print it to the log
    "api_token": "",            // optional, for scripts: "Authorization: Bearer <token>" or "X-API-Key: <token>"
    "protect_api": true,        // false = leave the API endpoints open, protect only the dashboard and admin endpoints
    "exempt_paths": ["/mcp", "/twilio_webhook", "/discord_webhook",
                     "/n8n/webhook", "/webhook/mesh", "/whatsapp/webhook"]
  },
  "redact_secrets": true        // mask API keys/tokens/passwords in config sent to the browser
}
```

#### What the login blocks

**Turning the login on blocks the HTTP API as well as the dashboard.** Anything that calls
MESH-API over HTTP (a script that posts to `/send`, a monitor that reads `/messages` or
`/nodes`) stops working until you give it the API token, or until you set `protect_api` to `false`.

| | Login off (default) | Login on, `protect_api: true` (default) | Login on, `protect_api: false` |
|---|---|---|---|
| Dashboard, config editor, extensions, logs, restart, firmware and every other route | open | login | login |
| API endpoints: `/send`, `/messages`, `/nodes`, `/connection_status`, `/commands_info` | open | login or API token | **open** |
| `exempt_paths`: `/mcp` and the webhooks | open | open | open |

- **Scripts with the login on.** Set `api_token` and send it with each request:

  ```bash
  curl -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
       -d '{"message": "hello mesh", "channel_index": 1}' http://localhost:5000/send
  curl -H "X-API-Key: YOUR_TOKEN" http://localhost:5000/messages
  ```

  The username and password work too (`curl -u admin:password ...`).
- **`protect_api: false`** keeps MESH-API usable as an open API on a network you trust: the
  five endpoints in the table answer without a login, while the dashboard, your config and
  keys, the logs, restart and firmware stay behind it. Be aware of what that leaves open:
  anyone who can reach the port can read mesh messages and transmit on the mesh.
- **`exempt_paths` are never covered by the login**, because outside services call them and
  cannot log in. Each entry also covers the paths below it. What protects them instead:
  - `/mcp` has its own bearer token (`mcp.auth_token`).
  - `/n8n/webhook` and `/webhook/mesh` check `receive_secret` when you set one in the extension.
  - `/discord_webhook` only accepts messages while Discord receive is enabled.
  - `/twilio_webhook` only answers while **Enable Twilio** is on. It does not verify that the
    caller is Twilio, so if you do not use inbound SMS, remove it from the list.

  Remove the entries you do not use. An empty list exempts nothing. If you change an
  extension's webhook path, or add an extension with its own inbound route, add the path here.

#### Passwords and logins

- **Set your own password before you turn the login on.** If `password` is blank when the
  login is enabled, MESH-API generates one at the next start, saves it to `config.json`
  (`webui.auth.password`) and prints it once to the log
  (`docker compose logs mesh-api | grep "WebUI login"`). The dashboard's log viewer is behind
  the login by then, so read it from the host.
- `password` can be plain text or a Werkzeug hash, e.g.
  `python -c "from werkzeug.security import generate_password_hash as g; print(g('your-password'))"`.
- Your browser asks for the username and password once and remembers them for the session.
- **Failed logins are limited:** after 10 wrong passwords or tokens from one address within
  5 minutes, further attempts from that address are refused (HTTP 429) until the 5 minutes pass.
- **Use HTTPS beyond a trusted network.** The login is HTTP Basic, which sends the password
  with every request. On plain HTTP anyone on the path can read it. If the dashboard is
  reachable from the internet, put it behind an HTTPS reverse proxy, a tunnel or a VPN.

#### Secret redaction

- Values of keys such as `*_api_key`, `*token`, `*_password`, `*_pass`, `*_sid`, `*_pin` and
  `*webhook_url` are sent to the browser as `••••••••`. Saving a form with the mask unchanged
  keeps the stored value; typing a new value replaces it; clearing the field clears it.
- This is on by default, with or without the login.
- If you rename a block in **Raw JSON** that contains a masked value (for example an entry
  under `ai_endpoints`), re-enter its secret: the mask can only be matched to the old name.
- The **Backup** download still contains the real values, so keep the login on if the
  dashboard is reachable by others.

#### Notes

- Changes to the `webui` block take effect after a restart.
- **Docker:** inside a container, leave `host` at `0.0.0.0` and limit exposure with the port
  mapping instead, e.g. `"127.0.0.1:5000:5000"` in `docker-compose.yml`. A health check that
  requests `/dashboard` with `curl -f` fails once the login is on (it gets a 401); drop the `-f`
  or pass the credentials.

- **Testing:**
  - You can test SMS sending with your suffixed `/sms-XY` command or trigger an emergency alert to confirm that Twilio and email integrations are functioning.
