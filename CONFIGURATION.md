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
- `memory` — optional per-sender conversation memory for generic AI providers (off by default). See **Conversation memory** below.
- `firmware` — firmware/software update-checker settings.

See the [CHANGELOG](CHANGELOG.md) entry for **v0.7.0 Beta** for details on each block.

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

### Conversation memory

By default every AI call is one-shot: the request holds your system instruction and the
message that just arrived, so a follow-up question loses the context of the one it follows.
The optional `memory` block changes that for **direct messages**, keeping each sender's
recent exchanges and replaying them into the next request. It is **off by default** and
needs a restart.

Turn it on with **Remember recent conversations** in the 💬 Conversation Memory section of
the settings page, or by hand in `config.json`. That section carries two switches: direct
messages, and channel conversations separately. Everything else in the table below stays on
the raw JSON tab. Both switches must be real JSON booleans: `"false"` is not `false`, and a
value that is not a boolean falls back to the documented default with a warning at startup
rather than switching memory on for an operator who meant to turn it off.

```jsonc
"memory": {
  "enabled": false,
  "retention_days": 7,
  "max_context_tokens": 1200,
  "max_turns_per_sender": 20,
  "max_conversations": 50,
  "include_channels": false,
  "content_bytes_per_turn": 2000,
  "content_bytes_per_conversation": 16000,
  "output_reserve_tokens": 300,
  "framing_overhead_tokens": 60,
  "store_path": "data/conversation_memory.json",
  "max_store_bytes": 512000,
  "gen_guard_seconds": 300,
  "gen_protect_seconds": 120,
  "gen_guard_bytes": 16384
}
```

Every value is clamped to the range in the table, and a value that is not a number at all
falls back to the default rather than stopping the bot.

| Key | Default | Range | Meaning |
| --- | --- | --- | --- |
| `enabled` | `false` | — | Master switch. `false` keeps the existing one-shot behaviour exactly, and `/forget` is not a command at all. |
| `retention_days` | `7` | 1–365 | A **conversation idle** expiry on a UTC rolling window: if the newest stored turn is older than this, the conversation is dropped. Checked before a conversation is replayed, at startup, during idle sweeps, and on load. It is not a window over the age of individual messages. |
| `max_context_tokens` | `1200` | 100–32000 | Estimated budget for the **outgoing request**: system prompt + retained turns + the message being sent + `output_reserve_tokens` + `framing_overhead_tokens`. Oldest exchanges are dropped first. This is not a cap on the size of the store, and the estimate is characters ÷ 4, so a tokenizer-heavy model can still use more than estimated. |
| `max_turns_per_sender` | `20` | 2–200 | Hard cap on exchanges kept per conversation, so many short turns cannot accumulate either. |
| `max_conversations` | `50` | 1–10000 | How many scopes (sender + scope + network combinations) are tracked at all; the least recently used are evicted, using an exact counter rather than second-resolution timestamps. This is what bounds the store on a public install. |
| `include_channels` | `false` | — | Also remember channel conversations, keyed per network and channel index. Direct messages are remembered regardless. Channel senders whose id is derived from a display name are still not accepted (see **Scope**). |
| `content_bytes_per_turn` | `2000` | 20–20000 | UTF-8 byte cap per stored message. Longer text is truncated on a character boundary. |
| `content_bytes_per_conversation` | `16000` | 500–200000 | UTF-8 byte cap per conversation. Trimming removes whole exchanges, oldest first, and drops the newest exchange outright if that exchange alone exceeds the cap. |
| `output_reserve_tokens` | `300` | 0–4000 | Tokens held back from `max_context_tokens` for the answer. It only reserves room in the estimate; the `max_tokens` the request asks for is set separately by the provider settings. |
| `framing_overhead_tokens` | `60` | 0–2000 | Flat allowance for message-role framing in the same estimate. It does not grow with the number of replayed messages. |
| `store_path` | `data/conversation_memory.json` | — | Where the store is written, relative to the working directory. Must be inside a directory that survives a container rebuild. |
| `max_store_bytes` | `512000` | 1024–8000000 | Refuses to load a store file larger than this, and trims then refuses to write a snapshot larger than this, so the process can never write a file its next start would reject. |
| `gen_guard_seconds` | `300` | 5–3600 | How long a `/forget` keeps its marker at all. After this the marker is dropped as useless, because nothing can still be in flight from that conversation. It is not the guarantee window; see `gen_protect_seconds`. |
| `gen_protect_seconds` | `120` | 1–3600 | How long that marker is **load-bearing**: inside this window the memory cap will not evict it, so a reply that arrives late after `/forget` is still refused. Set it above your provider timeout (the bot warns at startup if a configured timeout is longer). If it is not below `gen_guard_seconds` it is clamped down to one second less, and the clamp is reported at startup rather than applied silently. |
| `gen_guard_bytes` | `16384` | 256–16777216 | Byte budget for those markers, roughly 170 of them at default id length. This is what bounds what a stream of `/forget` from senders who never had a conversation can occupy in memory. Markers are counted as an estimate (a flat 64 bytes plus 2 per character of the conversation key), so the resident footprint runs about 1.3 times the budget; a table sitting at twice the budget is nearer 45 KB than 32 KB. |

**Scope.** A conversation is keyed by network, principal and scope, never by sender alone,
and the accepted shapes are narrow:

- Meshtastic: `!` plus exactly eight hex digits (the node-db user id). Any other string is a
  display name and gets no memory, including the library's `Unknown` value.
- MeshCore: `!mc-` plus exactly eight hex characters, which is the pubkey-prefix form the
  radio builds for a contact, and **only in a direct message**. A channel sender on MeshCore
  is usually parsed out of the message text (`Name: message`) and has no key, so it is
  **never** remembered, even with `include_channels: true`. A channel name that happens to
  look like eight hex characters is refused as well: on a shared-key channel the radio cannot
  tell you who sent it, and an id it read out of the message body is not an identity.
- Telegram usernames, the MCP `MCP` pseudo-sender, WebUI sends, and anything with no sender
  are not principals, so those calls stay one-shot.
- There is no way for a caller to name a conversation scope directly. `get_ai_response()`
  keeps its existing signature and stays stateless unless it is handling an inbound radio
  message on the current thread.

Two honest limits. MeshCore's radio truncates a contact's pubkey to eight hex characters for
its node id, so two contacts whose keys share that prefix would share one conversation: the
store cannot separate what the radio has already merged, and the behaviour is pinned by a test
and disclosed here rather than quietly trusted. And a scope is not partitioned by backend: if a
channel agent pins a different provider from the global one, the same conversation scope can be
replayed to either provider.

**Bounded by design.** Conversations are capped by `max_conversations`, each conversation by
turns and bytes, the whole file by `max_store_bytes`, and the per-request context by
`max_context_tokens`. `/forget` also leaves a short-lived marker so a provider answer that was
already on its way is still refused after the delete. Those markers are bounded, because on an
open install radio sender ids are spoofable and a stream of `/forget` from strangers must not
become an unbounded table in the process: each one is dropped after `gen_guard_seconds`, and the
whole table works to a byte budget of `gen_guard_bytes`. Inside `gen_protect_seconds` a marker is
the one currently refusing a reply, so the cap evicts it last, behind everything already expired
or out of protection, and only a table that has reached twice `gen_guard_bytes` starts releasing
protected markers, oldest first. A marker for a conversation that still exists is never swept at
all, and a marker for a conversation whose provider call is open right now is never released at any
price. That last exemption is counted rather than aged, and the count cannot be inflated by anyone
but the bot itself, because `/forget` does not open a provider call. It matters because the
conversation with a call open is the *oldest* marker in the table, which is the first one an
age-ordered cap would take when a flood arrives after the `/forget` rather than before it.

A private direct message is never replayed into a channel reply, even with
`include_channels: true`: the scopes are separate keys. Anything that calls the AI without
message context (an extension, the MCP `mesh_ai_query` tool) gets no memory; a named endpoint
pinned by a channel agent is **not** in that group, because the channel agent is answering an
inbound message, so with `include_channels: true` its channel conversation is replayed and
stored like any other channel conversation, and with it off nothing is.

**Providers covered.** Only routes whose request is assembled by the shared OpenAI-compatible
builder: the `ai_provider` values `openai_compatible`, `openrouter`, `groq`, `deepseek`,
`mistral` and `grok`, **and every named endpoint**, because `send_to_named_endpoint()` drives
all of them through that same builder regardless of the endpoint's `type` (the type only picks a
default URL). Selecting `ai_provider: "openai"` does **not** get memory: that route uses its own
sender and payload, including its reasoning-model controls, and this change leaves it alone. The
built-in `lmstudio`, `ollama`, `claude` and `gemini` senders are also one-shot. `home_assistant` is
excluded on purpose, because that integration already keeps per-sender continuity through
Home Assistant's own `conversation_id` (GitHub [#61](https://github.com/mr-tbot/mesh-api/issues/61),
[#67](https://github.com/mr-tbot/mesh-api/pull/67)) and storing it twice risks mixing
people's context. If `memory.enabled` is on and your provider is not covered, startup and the
log say so once rather than doing nothing quietly.

**Token counting.** Retention uses a conservative character estimate, because a request must
be budgeted before it is sent. When the provider returns `usage`, it is recorded per
conversation as telemetry and used to keep an eye on what the feature is actually costing.
That reported total is **not** the retention budget: on a history-bearing request it includes
the context being replayed and any hidden reasoning, so it overstates the cost of the
exchange being stored.

**Docker.** The documented `docker-compose.yml` bind-mounts individual files, not `/app`, so
a store written anywhere else in the image is lost when the container is rebuilt or upgraded.
The compose file ships `./mesh-api/data:/app/data`; create that directory on the host first.
It is mounted whether or not memory is enabled, so an enabled install cannot silently lose
its store: with memory off the directory simply stays empty. If you prefer not to mount it,
comment the line out and remember to add it back before turning `enabled` on.
Startup prints a warning when the store directory is missing or unwritable, and another when
the store sits on the container filesystem. Native installs just need a writable directory;
memory keeps working in-process either way, it simply does not survive the restart.

**Privacy.** Retained text is replayed into every later request, which means it is sent
again to whichever model you configured, including a hosted provider. On a community install
that is worth saying out loud in your channel rules. Turn and byte caps keep the store
bounded, and retained conversations are kept out of `messages_archive.json`, the diagnostic
log dump and the backup archive. Mesh users can clear their own history with `/forget`, which is accepted **in a direct
message only** — on a shared channel the sender id is not an authenticated identity, and a
channel reply would confirm to everyone watching whether someone's history existed. The
acknowledgement deliberately reports no counts. It is honest about the limits: radio logs,
the message archive, Home Assistant's own conversation state and anything your model provider
kept are separate and are not erased. The store file itself is not part of the normal backup
archive, but the same messages are already in the logged archive, which **is** backed up.
Turning `enabled` off stops memory from being used; it does not delete the file, and it makes
`/forget` not a command, so a custom `/forget` of your own keeps working.

No WebUI fields yet: edit the block under **⚙️ Config** as JSON.

- **Testing:**
  - You can test SMS sending with your suffixed `/sms-XY` command or trigger an emergency alert to confirm that Twilio and email integrations are functioning.
