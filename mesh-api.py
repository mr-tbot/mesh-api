import meshtastic
import meshtastic.serial_interface
from meshtastic import BROADCAST_ADDR
from pubsub import pub
import json
import requests
import time
from datetime import datetime, timedelta, timezone  # Added timezone import
import time
import threading
import queue
import os
import smtplib
from email.mime.text import MIMEText
import logging
import traceback
from flask import Flask, request, jsonify, redirect, url_for, stream_with_context, Response, send_file
import sys
import socket  # for socket error checking
import re
import hmac
import io
import zipfile
import subprocess
import platform
import tempfile
import shutil
import errno
import collections
import filecmp
import inspect
from dataclasses import dataclass
from twilio.rest import Client  # for Twilio SMS support
from unidecode import unidecode   # Added unidecode import for Ollama text normalization
from google.protobuf.message import DecodeError
from version import MESH_API_VERSION
import re
# Make sure DEBUG_ENABLED exists before any logger/filter classes use it
# -----------------------------
# Global Debug & Noise Patterns
# -----------------------------
# Debug flag loaded later from config.json
DEBUG_ENABLED = False
# Unique AI marker used to identify AI-originated messages (NOT configurable by design)
# Keep this at 3 characters max to minimize payload overhead.
AI_PREFIX_TAG = "m@i- "
# Track nodes that appear to be AI (sent messages starting with AI_PREFIX_TAG)
AI_NODE_IDS = set()
# Suppress these protobuf messages unless DEBUG_ENABLED=True
NOISE_PATTERNS = (
    "Error while parsing FromRadio",
    "Error parsing message with type 'meshtastic.protobuf.FromRadio'",
    "Traceback",
    "meshtastic/stream_interface.py",
    "meshtastic/mesh_interface.py",
)

class _ProtoNoiseFilter(logging.Filter):
    NOISY = (
        "Error while parsing FromRadio",
        "Error parsing message with type 'meshtastic.protobuf.FromRadio'",
    )

    def filter(self, rec: logging.LogRecord) -> bool:
        noisy = any(s in rec.getMessage() for s in self.NOISY)
        return DEBUG_ENABLED or not noisy        # show only in debug mode

root_log       = logging.getLogger()          # the root logger
meshtastic_log = logging.getLogger("meshtastic")

for lg in (root_log, meshtastic_log):
    lg.addFilter(_ProtoNoiseFilter())

def dprint(*args, **kwargs):
    if DEBUG_ENABLED:
        print(*args, **kwargs)

def info_print(*args, **kwargs):
  if not DEBUG_ENABLED:
    print(*args, **kwargs)
# -----------------------------
# Verbose Logging Setup
# -----------------------------
SCRIPT_LOG_FILE = "script.log"
script_logs = []  # In-memory log entries (most recent 200)
server_start_time = datetime.now(timezone.utc)  # Now using UTC time
restart_count = 0

def add_script_log(message):
    # drop protobuf noise if debug is off
    NOISE_PATTERNS = (
        "Error while parsing FromRadio",
        "Error parsing message with type 'meshtastic.protobuf.FromRadio'",
        "Traceback",
        "meshtastic/stream_interface.py",
        "meshtastic/mesh_interface.py",
    )
    if not DEBUG_ENABLED and any(p in message for p in NOISE_PATTERNS):
        return

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    log_entry = f"{timestamp} - {message}"
    script_logs.append(log_entry)
    if len(script_logs) > 200:
        script_logs.pop(0)
    try:
        # Truncate file if larger than 100 MB (keep last 100 lines)
        if os.path.exists(SCRIPT_LOG_FILE):
            filesize = os.path.getsize(SCRIPT_LOG_FILE)
            if filesize > 100 * 1024 * 1024:
                # Read tolerantly: an existing log may contain non-UTF-8 bytes,
                # and a strict decode here would raise on every write, which the
                # stdout/stderr redirector would re-log — an infinite cascade
                # ending in RecursionError. errors="replace" prevents that.
                with open(SCRIPT_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
                last_lines = lines[-100:] if len(lines) >= 100 else lines
                with open(SCRIPT_LOG_FILE, "w", encoding="utf-8", errors="replace") as f:
                    f.writelines(last_lines)
        with open(SCRIPT_LOG_FILE, "a", encoding="utf-8", errors="replace") as f:
            # append a real newline
            f.write(log_entry + "\n")
    except Exception as e:
        # Use the real stderr directly (not print) so a logging failure can
        # never recurse back into add_script_log via the StreamToLogger.
        try:
            sys.__stderr__.write(f"⚠️ Could not write to {SCRIPT_LOG_FILE}: {e}\n")
        except Exception:
            pass
# Redirect stdout and stderr to our log while still printing to terminal.
class StreamToLogger(object):
    def __init__(self, logger_func):
        self.logger_func = logger_func
        self.terminal = sys.__stdout__
        # reuse noise patterns from the Proto filter
        self.noise_patterns = _ProtoNoiseFilter.NOISY if ' _ProtoNoiseFilter' in globals() else []

    def write(self, buf):
        # still print everything to the terminal...
        try:
            self.terminal.write(buf)
        except UnicodeEncodeError:
            # Windows consoles default to cp1252, which can't encode the emoji /
            # box-drawing chars in the banner and messages. Degrade gracefully
            # instead of crashing the whole process on startup.
            enc = getattr(self.terminal, "encoding", None) or "utf-8"
            self.terminal.write(buf.encode(enc, errors="replace").decode(enc, errors="replace"))
        text = buf.strip()
        if not text:
            return
        # only log to script_logs if not noisy, or if debug is on
        if DEBUG_ENABLED or not any(p in text for p in self.noise_patterns):
            self.logger_func(text)

    def flush(self):
        self.terminal.flush()

sys.stdout = StreamToLogger(add_script_log)
sys.stderr = StreamToLogger(add_script_log)
# -----------------------------
# Global Connection & Reset Status
# -----------------------------
connection_status = "Disconnected"
last_error_message = ""
reset_event = threading.Event()  # Global event to signal a fatal error and trigger reconnect

# Persistent HTTP session for AI providers (connection pooling)
http_session = requests.Session()
http_session.headers.update({"Content-Type": "application/json"})

# -----------------------------
# Meshtastic and Flask Setup
# -----------------------------
try:
    from meshtastic.tcp_interface import TCPInterface
except ImportError:
    TCPInterface = None

try:
    from meshtastic.ble_interface import BLEInterface
    BLE_INTERFACE_AVAILABLE = True
except ImportError:
    BLEInterface = None
    BLE_INTERFACE_AVAILABLE = False

try:
    from meshtastic.mesh_interface import MeshInterface
    MESH_INTERFACE_AVAILABLE = True
except ImportError:
    MESH_INTERFACE_AVAILABLE = False

try:
    from web_tools import WebTools, WebToolsConfig
    WEB_TOOLS_AVAILABLE = True
except ImportError:  # shipped as a root module; a missing file must not stop the bot
    WebTools = None
    WebToolsConfig = None
    WEB_TOOLS_AVAILABLE = False

log = logging.getLogger('werkzeug')
log.disabled = True

BANNER = (
    "\033[38;5;214m"
    f"""
███╗   ███╗███████╗███████╗██╗  ██╗       █████╗ ██████╗ ██╗
████╗ ████║██╔════╝██╔════╝██║  ██║      ██╔══██╗██╔══██╗██║
██╔████╔██║█████╗  ███████╗███████║█████╗███████║██████╔╝██║
██║╚██╔╝██║██╔══╝  ╚════██║██╔══██║╚════╝██╔══██║██╔═══╝ ██║
██║ ╚═╝ ██║███████╗███████║██║  ██║      ██║  ██║██║     ██║
╚═╝     ╚═╝╚══════╝╚══════╝╚═╝  ╚═╝      ╚═╝  ╚═╝╚═╝     ╚═╝
                                                            

MESH-API v{MESH_API_VERSION} Beta by: MR_TBOT (https://mr-tbot.com)
https://mesh-api.dev - (https://github.com/mr-tbot/mesh-api/)
    \033[32m 
Messaging Dashboard Access: http://localhost:5000/dashboard \033[38;5;214m
"""
    "\033[0m"
    "\033[31m"
    """
DISCLAIMER: This is beta software - NOT ASSOCIATED with the official Meshtastic (https://meshtastic.org/) project.
It should not be relied upon for mission critical tasks or emergencies.
Modification of this code for nefarious purposes is strictly frowned upon. Please use responsibly.

(Use at your own risk. For feedback or issues, visit https://mesh-api.dev or the links above.)
"""
    "\033[0m"
)
print(BANNER)
add_script_log("Script started.")

# -----------------------------
# Load Config Files
# -----------------------------
CONFIG_FILE = "config.json"
COMMANDS_CONFIG_FILE = "commands_config.json"
MOTD_FILE = "motd.json"
LOG_FILE = "messages.log"
ARCHIVE_FILE = "messages_archive.json"

print("Loading config files...")

def safe_load_json(path, default_value):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"⚠️ {path} not found. Using defaults.")
    except Exception as e:
        print(f"⚠️ Could not load {path}: {e}")
    return default_value


_BUSY_ERRNOS = {
  errno.EACCES,
  errno.EBUSY,
  errno.EPERM,
  16,   # POSIX EBUSY on some platforms
  26,   # DOS sharing violation equivalents
  32,   # Windows ERROR_SHARING_VIOLATION
}


def _replace_with_retries(src_path: str, dest_path: str, attempts: int = 10, base_delay: float = 0.15):
  """Atomically replace dest_path with src_path, retrying if the destination is busy.

  Windows can momentarily lock files (antivirus, indexing, other processes). We retry a
  few times with incremental backoff before surfacing the original exception. As a last
  resort we fall back to copying the file contents in-place (non-atomic but better than
  failing outright).
  """
  last_exc: OSError | None = None
  for attempt in range(attempts):
    try:
      os.replace(src_path, dest_path)
      return
    except OSError as exc:
      last_exc = exc
      err_no = getattr(exc, "errno", None)
      if err_no not in _BUSY_ERRNOS:
        break
      time.sleep(base_delay * (attempt + 1))

  if last_exc is not None:
    err_no = getattr(last_exc, "errno", None)
    if err_no in _BUSY_ERRNOS:
      try:
        with open(src_path, "rb") as src, open(dest_path, "wb") as dest:
          shutil.copyfileobj(src, dest)
        os.remove(src_path)
        return
      except Exception as fallback_exc:
        last_exc = fallback_exc if isinstance(fallback_exc, OSError) else last_exc
    raise last_exc

  raise RuntimeError("_replace_with_retries reached an impossible state")


def _atomic_write_json(path: str, obj: dict):
  """Write JSON to `path` using a temporary file + atomic replace with retries."""
  dir_name = os.path.dirname(path) or "."
  prefix = os.path.basename(path) + "."
  fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=dir_name)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
      json.dump(obj, tmp_file, ensure_ascii=False, indent=2)
    _replace_with_retries(tmp_path, path)
  except Exception:
    try:
      os.remove(tmp_path)
    except OSError:
      pass
    raise


def _strip_null_config(obj):
  """Recursively drop dict keys whose value is JSON ``null``.

  The WebUI config form serializes any cleared numeric field as ``null`` (empty
  ``<input type=number>`` → JSON null). Persisting that turns a previously ABSENT
  key into an explicit ``null``, so ``config.get(key, default)`` returns ``None``
  and the coded default is bypassed — which crashes startup coercions such as
  ``int(config.get("home_assistant_channel_index", -1))`` (GitHub #60). Nulls are
  never a meaningful value anywhere in this config (absence == default), so it is
  always safe to drop them and let the default apply. Lists/scalars pass through.
  """
  if isinstance(obj, dict):
    return {k: _strip_null_config(v) for k, v in obj.items() if v is not None}
  if isinstance(obj, list):
    return [_strip_null_config(v) for v in obj]
  return obj


def _atomic_write_text(path: str, text: str):
  """Write plain text to `path` atomically with retry-aware replacement."""
  dir_name = os.path.dirname(path) or "."
  prefix = os.path.basename(path) + "."
  fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=dir_name)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
      tmp_file.write(text)
    _replace_with_retries(tmp_path, path)
  except Exception:
    try:
      os.remove(tmp_path)
    except OSError:
      pass
    raise

config = _strip_null_config(safe_load_json(CONFIG_FILE, {}))
commands_config = safe_load_json(COMMANDS_CONFIG_FILE, {"commands": []})
try:
    with open(MOTD_FILE, "r", encoding="utf-8") as f:
        motd_content = f.read()
except FileNotFoundError:
    print(f"⚠️ {MOTD_FILE} not found.")
    motd_content = "No MOTD available."


# Config Editor endpoints are defined after app initialization below



# -----------------------------
# AI Provider & Other Config Vars
# -----------------------------
DEBUG_ENABLED = bool(config.get("debug", False))
AI_PROVIDER = config.get("ai_provider", "lmstudio").lower()
SYSTEM_PROMPT = config.get("system_prompt", "You are a helpful assistant responding to mesh network chats.")
LMSTUDIO_URL = config.get("lmstudio_url", "http://localhost:1234/v1/chat/completions")
LMSTUDIO_TIMEOUT = config.get("lmstudio_timeout", 60)
LMSTUDIO_CHAT_MODEL = config.get(
    "lmstudio_chat_model",
    "llama-3.2-1b-instruct-uncensored",
)
LMSTUDIO_EMBEDDING_MODEL = config.get(
    "lmstudio_embedding_model",
    "text-embedding-nomic-embed-text-v1.5",	
)	
OPENAI_API_KEY = config.get("openai_api_key", "")
OPENAI_MODEL = config.get("openai_model", "gpt-3.5-turbo")
OPENAI_TIMEOUT = config.get("openai_timeout", 30)
OLLAMA_URL = config.get("ollama_url", "http://localhost:11434/api/generate")
OLLAMA_MODEL = config.get("ollama_model", "llama2")
OLLAMA_TIMEOUT = config.get("ollama_timeout", 60)
# Optional advanced Ollama settings to improve stability/quality
OLLAMA_OPTIONS = config.get("ollama_options", {})  # e.g., {"temperature": 0.7}
OLLAMA_KEEP_ALIVE = config.get("ollama_keep_alive", "10m")  # keep model loaded
CLAUDE_API_KEY = config.get("claude_api_key", "")
CLAUDE_MODEL = config.get("claude_model", "claude-sonnet-4-20250514")
CLAUDE_TIMEOUT = config.get("claude_timeout", 60)
GEMINI_API_KEY = config.get("gemini_api_key", "")
GEMINI_MODEL = config.get("gemini_model", "gemini-2.0-flash")
GEMINI_TIMEOUT = config.get("gemini_timeout", 60)
GROK_API_KEY = config.get("grok_api_key", "")
GROK_MODEL = config.get("grok_model", "grok-3")
GROK_TIMEOUT = config.get("grok_timeout", 60)
OPENROUTER_API_KEY = config.get("openrouter_api_key", "")
OPENROUTER_MODEL = config.get("openrouter_model", "openai/gpt-4.1-mini")
OPENROUTER_TIMEOUT = config.get("openrouter_timeout", 60)
GROQ_API_KEY = config.get("groq_api_key", "")
GROQ_MODEL = config.get("groq_model", "llama-3.3-70b-versatile")
GROQ_TIMEOUT = config.get("groq_timeout", 60)
DEEPSEEK_API_KEY = config.get("deepseek_api_key", "")
DEEPSEEK_MODEL = config.get("deepseek_model", "deepseek-chat")
DEEPSEEK_TIMEOUT = config.get("deepseek_timeout", 60)
MISTRAL_API_KEY = config.get("mistral_api_key", "")
MISTRAL_MODEL = config.get("mistral_model", "mistral-small-latest")
MISTRAL_TIMEOUT = config.get("mistral_timeout", 60)
# NOTE: Hermes (Nous Research) is now provided by the bundled `hermes` extension
# (extensions/hermes), not the core. It registers itself as the "hermes" AI
# provider via the extension AI-provider mechanism.
OPENAI_COMPAT_API_KEY = config.get("openai_compatible_api_key", "")
OPENAI_COMPAT_URL = config.get("openai_compatible_url", "")
OPENAI_COMPAT_MODEL = config.get("openai_compatible_model", "")
OPENAI_COMPAT_TIMEOUT = config.get("openai_compatible_timeout", 60)
HOME_ASSISTANT_URL = config.get("home_assistant_url", "")
HOME_ASSISTANT_TOKEN = config.get("home_assistant_token", "")
HOME_ASSISTANT_TIMEOUT = config.get("home_assistant_timeout", 30)
HOME_ASSISTANT_ENABLE_PIN = bool(config.get("home_assistant_enable_pin", False))
HOME_ASSISTANT_SECURE_PIN = str(config.get("home_assistant_secure_pin", "1234"))
HOME_ASSISTANT_ENABLED = bool(config.get("home_assistant_enabled", False))
HOME_ASSISTANT_CHANNEL_INDEX = int(config.get("home_assistant_channel_index", -1))
# issue #61: optional HA conversation agent + language for the legacy core path
# (the bundled extension has its own agent_id/language config).
HOME_ASSISTANT_AGENT_ID = str(config.get("home_assistant_agent_id", "") or "").strip()
HOME_ASSISTANT_LANGUAGE = str(config.get("home_assistant_language", "") or "").strip()

# v0.7.0: Channel Agents — assign a channel to a specific AI provider or
# extension agent (OpenClaw, Hermes, Home Assistant, etc.), generalizing the
# Home Assistant per-channel routing. Plain-text (non-command) traffic on an
# assigned channel is routed to that agent. Shape (channel index -> spec):
#   { "6": {"agent": "ai", "provider": "hermes"},
#     "7": {"agent": "extension", "slug": "openclaw"},
#     "8": {"agent": "ai", "provider": "home_assistant", "require_pin": true} }
CHANNEL_AGENTS = config.get("channel_agents", {}) or {}
# Canonical list of *core* AI providers selectable as a channel agent (mirrors the
# dispatch map in get_ai_response). Extension-supplied providers (e.g. the bundled
# `hermes` extension) are added dynamically — see available_ai_providers().
KNOWN_AI_PROVIDERS = (
    "lmstudio", "openai", "ollama", "claude", "gemini", "grok", "openrouter",
    "groq", "deepseek", "mistral", "openai_compatible", "home_assistant",
)


def available_ai_providers():
    """Core providers plus any loaded extension that registers itself as an AI
    provider (via ``ai_provider_name``), e.g. the bundled Hermes extension."""
    provs = list(KNOWN_AI_PROVIDERS)
    if extension_loader:
        for ext in getattr(extension_loader, "loaded", {}).values():
            name = getattr(ext, "ai_provider_name", None)
            if name and name not in provs:
                provs.append(name)
    return provs


# v0.7.3.1: Named AI endpoints. Lets you define multiple distinct AI targets
# (each with its own name, type, URL, key, and model) and point different
# channels at different ones via Channel Agents — e.g. two OpenAI-compatible
# endpoints going to two different agents. Shape:
#   { "<name>": {"type": "openai_compatible", "api_key": "...", "url": "...",
#                "model": "...", "timeout": 60} }
AI_ENDPOINTS = config.get("ai_endpoints", {}) or {}
# Default base URLs per type for the OpenAI-compatible family (used when an
# endpoint leaves "url" blank). All of these speak the OpenAI chat/completions
# API shape, so a single helper drives them.
AI_ENDPOINT_TYPE_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "openai_compatible": "",
    "hermes": "https://inference-api.nousresearch.com/v1/chat/completions",
    "grok": "https://api.x.ai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
    "mistral": "https://api.mistral.ai/v1/chat/completions",
    "lmstudio": "http://localhost:1234/v1/chat/completions",
}
# v0.7.3.6: token-free heartbeat for named AI endpoints. A lightweight background
# thread periodically pings each endpoint's /models route (a cheap, tokenless GET)
# so the WebUI can show a live connection status per endpoint without spending any
# AI tokens. Cache is { name: {ok, state, status, latency_ms, detail, ts} }.
AI_ENDPOINT_HEARTBEAT_SEC = int(config.get("ai_endpoint_heartbeat_sec", 60) or 60)
AI_ENDPOINT_HEALTH = {}
AI_ENDPOINT_HEALTH_LOCK = threading.Lock()
MAX_CHUNK_SIZE = config.get("chunk_size", 200)
MAX_CHUNKS = int(config.get("max_ai_chunks", 5))
CHUNK_DELAY = config.get("chunk_delay", 10)
MAX_RESPONSE_LENGTH = MAX_CHUNK_SIZE * MAX_CHUNKS
LOCAL_LOCATION_STRING = config.get("local_location_string", "Unknown Location")
AI_NODE_NAME = config.get("ai_node_name", "AI-Bot")
FORCE_NODE_NUM = config.get("force_node_num", None)

ENABLE_DISCORD = config.get("enable_discord", False)
DISCORD_WEBHOOK_URL = config.get("discord_webhook_url", None)
DISCORD_SEND_EMERGENCY = config.get("discord_send_emergency", False)
DISCORD_SEND_AI = config.get("discord_send_ai", False)
DISCORD_SEND_ALL = config.get("discord_send_all", False)
DISCORD_RESPONSE_CHANNEL_INDEX = config.get("discord_response_channel_index", None)
DISCORD_RECEIVE_ENABLED = config.get("discord_receive_enabled", True)
# New variable for inbound routing
DISCORD_INBOUND_CHANNEL_INDEX = config.get("discord_inbound_channel_index", None)
if DISCORD_INBOUND_CHANNEL_INDEX is not None:
    DISCORD_INBOUND_CHANNEL_INDEX = int(DISCORD_INBOUND_CHANNEL_INDEX)
# For polling Discord messages (optional)
DISCORD_BOT_TOKEN = config.get("discord_bot_token", None)
DISCORD_CHANNEL_ID = config.get("discord_channel_id", None)

ENABLE_TWILIO = config.get("enable_twilio", False)
ENABLE_SMTP = config.get("enable_smtp", False)
ALERT_PHONE_NUMBER = config.get("alert_phone_number", None)
TWILIO_SID = config.get("twilio_sid", None)
TWILIO_AUTH_TOKEN = config.get("twilio_auth_token", None)
TWILIO_FROM_NUMBER = config.get("twilio_from_number", None)
SMTP_HOST = config.get("smtp_host", None)
SMTP_PORT = config.get("smtp_port", 587)
SMTP_USER = config.get("smtp_user", None)
SMTP_PASS = config.get("smtp_pass", None)
ALERT_EMAIL_TO = config.get("alert_email_to", None)

SERIAL_PORT = config.get("serial_port", "")
SERIAL_BAUD = int(config.get("serial_baud", 921600))  # ← NEW ● default 921600
USE_WIFI = bool(config.get("use_wifi", False))
WIFI_HOST = config.get("wifi_host", None)
WIFI_PORT = int(config.get("wifi_port", 4403))
USE_BLUETOOTH = bool(config.get("use_bluetooth", False))
BLE_ADDRESS = config.get("ble_address", "")
USE_MESH_INTERFACE = bool(config.get("use_mesh_interface", False))

# -----------------------------
# v0.7.0 — Multi-radio (Meshtastic + MeshCore) configuration
# -----------------------------
# Meshtastic can now be turned off entirely so MESH-API can run as a
# standalone MeshCore node (no Meshtastic device required).
MESHTASTIC_ENABLED = bool(config.get("meshtastic_enabled", True))
MESHCORE_CONFIG = config.get("meshcore", {}) or {}
MESHCORE_ENABLED = bool(MESHCORE_CONFIG.get("enabled", False))
# Which network the web UI sends to by default: "meshtastic", "meshcore",
# "both", or "auto" (whichever single radio is active; both if both are).
DEFAULT_SEND_NETWORK = str(config.get("default_send_network", "auto")).lower()
# Bound the Meshtastic (re)connect so a wedged TCP/Wi-Fi link can't hang forever (issue #58).
MESHTASTIC_CONNECT_TIMEOUT = int(config.get("meshtastic_connect_timeout_sec", 30))
# v0.7.0: MCP (Model Context Protocol) server — exposes core + extensions as tools.
MCP_CONFIG = config.get("mcp", {}) or {}
MCP_ENABLED = bool(MCP_CONFIG.get("enabled", False))
# v0.7.0: firmware & software update manager.
FIRMWARE_CONFIG = config.get("firmware", {}) or {}
# Web tools (opt-in): let the model call a web_search tool through the
# OpenAI-compatible tool-calling protocol. Off by default; nothing in the AI
# path changes until an operator turns this on. See web_tools.py and
# CONFIGURATION.md for the limits and what they do (and do not) protect.
WEB_TOOLS_CONFIG = config.get("web_tools", {}) if isinstance(config, dict) else {}
if not isinstance(WEB_TOOLS_CONFIG, dict):
    WEB_TOOLS_CONFIG = {}
# Which built-in providers can use tools: only the ones that go through the
# OpenAI-compatible chat/completions helper. Named endpoints are listed by name
# in web_tools.endpoints instead.
_WEB_TOOLS_PROVIDER_FAMILIES = (
    "grok", "openrouter", "groq", "deepseek", "mistral", "openai_compatible",
)
_WEB_TOOLS_PROVIDER_ROUTES = {
    "grok": lambda: ("https://api.x.ai/v1/chat/completions", GROK_API_KEY, GROK_MODEL, GROK_TIMEOUT),
    "openrouter": lambda: ("https://openrouter.ai/api/v1/chat/completions", OPENROUTER_API_KEY,
                           OPENROUTER_MODEL, OPENROUTER_TIMEOUT),
    "groq": lambda: ("https://api.groq.com/openai/v1/chat/completions", GROQ_API_KEY, GROQ_MODEL,
                     GROQ_TIMEOUT),
    "deepseek": lambda: ("https://api.deepseek.com/v1/chat/completions", DEEPSEEK_API_KEY,
                         DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT),
    "mistral": lambda: ("https://api.mistral.ai/v1/chat/completions", MISTRAL_API_KEY,
                        MISTRAL_MODEL, MISTRAL_TIMEOUT),
}
# Keys the web_tools block understands beyond WebToolsConfig itself. Anything
# else is a typo worth reporting rather than silently ignoring.
_WEB_TOOLS_EXTRA_KEYS = ("enabled", "endpoints", "allow_dms", "allow_channels",
                       "progress_notice", "max_queue")
# Switches that must be a real JSON boolean. bool("false") is True in Python, so a
# quoted "false" from a hand-edited config would otherwise enable a feature the
# operator meant to turn off, which is exactly the kind of surprise that makes a
# radio bot do something nobody agreed to.
_WEB_TOOLS_BOOL_KEYS = ("enabled", "allow_dms", "allow_channels", "progress_notice")
_WEB_TOOLS_BOOL_DEFAULTS = {"enabled": False, "allow_dms": True, "allow_channels": False,
                          "progress_notice": True}
# Bounds the operator cannot push past, whatever config.json says.
# max_queue: the documented range is 1..32. Values outside it are clamped rather
# than rejected. A written 0 is clamped up to 1 because Queue(maxsize=0) is an
# unbounded queue, which is the opposite of what a depth of 0 looks like, so the
# bound the operator meant to set would simply not exist.
_WEB_TOOLS_LIMITS = {"max_queue": (1, 32)}
_WEB_TOOLS_LIMIT_DEFAULTS = {"max_queue": 3}


def _effective_int_setting(cfg, key):
    """The number this key will actually produce, computed the way it is read.

    Validation and reading must share one coercion. When they drift, a startup
    warning names a number the running bot is not using, and an operator who
    reads it and moves on has been told something false on purpose.
    """
    low, high = _WEB_TOOLS_LIMITS[key]
    fallback = _WEB_TOOLS_LIMIT_DEFAULTS.get(key, low)
    try:
        # A JSON number written as 1e309 parses to infinity, and int(inf) raises
        # OverflowError, which is neither TypeError nor ValueError. This runs while
        # config is being read, before anything is listening: a validation helper
        # that raises takes the whole application down over a typo, which is worse
        # for the operator than the typo itself. NaN lands in ValueError, and a
        # non-numeric string does too, so the three failure shapes stay together.
        value = int(cfg.get(key, fallback))
    except (TypeError, ValueError, OverflowError):
        return fallback
    return max(low, min(value, high))


def _validate_web_tools_settings(cfg: dict):
    """Warn about unknown, mis-typed or out-of-range keys in the settings block."""
    known = set(WebToolsConfig.__dataclass_fields__) if WEB_TOOLS_AVAILABLE else set()
    for key, value in cfg.items():
        if key.startswith("_") or key in known:
            continue
        if key not in _WEB_TOOLS_EXTRA_KEYS:
            print(f"⚠️ Ignoring unknown web_tools setting '{key}'.")
            continue
        if key in _WEB_TOOLS_BOOL_KEYS and not isinstance(value, bool):
            # A JSON string is not a boolean, and bool("false") is True: report a
            # mis-typed switch at startup instead of silently switching the
            # feature on for an operator who meant it off. "enabled" is reported
            # where it is read, by _setup_web_tools, so it is skipped here to
            # avoid printing the same warning twice on one boot.
            if key != "enabled":
                print(f"⚠️ web_tools.{key} must be true or false; using "
                      f"{str(_WEB_TOOLS_BOOL_DEFAULTS.get(key, False)).lower()}.")
            continue
        bounds = _WEB_TOOLS_LIMITS.get(key)
        if bounds is not None:
            low, high = bounds
            if (not isinstance(value, int) or isinstance(value, bool)
                    or value < low or value > high):
                # Name the number the bot will really run with, which for a
                # written 0 is the floor rather than the default, and for an
                # out-of-range size is the nearest bound.
                effective = _effective_int_setting(cfg, key)
                # Say what the written value would actually do. To the queue
                # object 0 is not "no capacity", it is no limit at all, which is
                # the opposite of what writing 0 asks for; a warning that
                # describes it as a queue that holds nothing teaches the operator
                # the wrong thing about their own config.
                extra = (" A depth of 0 means an unbounded queue, which is the "
                         "opposite of what it looks like, so the floor is used "
                         "instead." if key == "max_queue" and value == 0 else "")
                print(f"⚠️ web_tools.{key} must be a whole number between {low} and "
                      f"{high}; using {effective}.{extra}")


# Safeguards and network behavior toggles
# - ai_respond_on_longfast: if False (default), the bot will NOT reply on channel 0 (LongFast)
# - respond_to_mqtt_messages: if False (default), the bot will ignore messages received via MQTT
AI_RESPOND_ON_LONGFAST = bool(config.get("ai_respond_on_longfast", False))
RESPOND_TO_MQTT_MESSAGES = bool(config.get("respond_to_mqtt_messages", False))

# Randomized, per-install AI command alias. Generated on first run to reduce collisions
def _ensure_ai_command_alias():
  alias = config.get("ai_command")
  # Enforce a randomized alias; do not allow bare "/ai" as a default
  if isinstance(alias, str) and alias.startswith("/") and len(alias) <= 12:
    # Disallow bare "/ai" and "/ai-"
    if alias.lower() not in ("/ai", "/ai-"):
      return alias
  import random, string
  # Build a short alias like /ai-x7 or /ai5k
  suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=2))
  alias = f"/ai-{suffix}"
  config["ai_command"] = alias
  try:
    # Atomic write (temp file + replace) so a crash mid-write can't corrupt config.json.
    _atomic_write_json(CONFIG_FILE, config)
    print(f"Generated randomized AI command alias: {alias} (saved to {CONFIG_FILE})")
  except Exception as e:
    print(f"⚠️ Could not persist ai_command alias to {CONFIG_FILE}: {e}")
  return alias

AI_COMMAND_ALIAS = _ensure_ai_command_alias()

# Derive unique suffix from the alias
# Support both old style ("/ai9z") and new dashed style ("/ai-9z") for parsing
_m = re.match(r"^(?:/ai-([a-z0-9]+)|/ai([a-z0-9]+))$", AI_COMMAND_ALIAS or "", re.IGNORECASE)
AI_SUFFIX = (_m.group(1) or _m.group(2)) if _m else ""

# Canonical, dashed AI alias for display (always shows as /ai-xx)
AI_ALIAS_CANONICAL = f"/ai-{AI_SUFFIX}" if AI_SUFFIX else AI_COMMAND_ALIAS

# Only dashed suffixed commands are allowed (no bare defaults)
AI_COMMANDS = [
  f"/ai-{AI_SUFFIX}",
  f"/bot-{AI_SUFFIX}",
  f"/query-{AI_SUFFIX}",
  f"/data-{AI_SUFFIX}",
]

# SMS also requires the unique dashed suffix
SMS_COMMAND = f"/sms-{AI_SUFFIX}"

# Other built-ins that must also use the unique dashed suffix
ABOUT_COMMAND = f"/about-{AI_SUFFIX}"
WHEREAMI_COMMAND = f"/whereami-{AI_SUFFIX}"
TEST_COMMAND = None  # /test remains unsuffixed by request
HELP_COMMAND = f"/help-{AI_SUFFIX}"
MOTD_COMMAND = f"/motd-{AI_SUFFIX}"

app = Flask(__name__)

# -----------------------------
# WebUI access control (optional)
# -----------------------------
# The dashboard and its JSON API can read and rewrite config.json (including API
# keys), send to the mesh, restart the service and flash firmware. Out of the box it
# listens on every interface with no login, so anyone who can reach port 5000 can do
# all of that. The optional `webui` config block adds:
#   - `host`: the address Flask binds to ("127.0.0.1" keeps it local to this machine)
#   - `auth`: HTTP Basic login for every route, plus an optional API token for scripts
#   - `auth.protect_api`: false leaves the integration endpoints (WEBUI_OPEN_API_PATHS)
#     open, so the login covers the dashboard and admin endpoints only
#   - `redact_secrets`: mask API keys/tokens/passwords in config sent to the browser
# Webhook routes called by outside services, and /mcp (which has its own bearer
# token), are exempt from the login; add custom webhook paths to `exempt_paths`.
WEBUI_CONFIG = config.get("webui", {}) or {}
WEBUI_HOST = str(WEBUI_CONFIG.get("host") or "0.0.0.0").strip()
_WEBUI_AUTH_CONFIG = WEBUI_CONFIG.get("auth", {}) or {}
WEBUI_AUTH_ENABLED = bool(_WEBUI_AUTH_CONFIG.get("enabled", False))
WEBUI_AUTH_USERNAME = str(_WEBUI_AUTH_CONFIG.get("username") or "admin")
WEBUI_AUTH_PASSWORD = str(_WEBUI_AUTH_CONFIG.get("password") or "")
WEBUI_API_TOKEN = str(_WEBUI_AUTH_CONFIG.get("api_token") or "")
WEBUI_DEFAULT_EXEMPT_PATHS = [
  "/mcp",
  "/twilio_webhook",
  "/discord_webhook",
  "/n8n/webhook",
  "/webhook/mesh",
  "/whatsapp/webhook",
]
# A missing key means the defaults; an empty list means "exempt nothing".
_webui_exempt = _WEBUI_AUTH_CONFIG.get("exempt_paths")
if isinstance(_webui_exempt, str):
  _webui_exempt = [p.strip() for p in _webui_exempt.split(",")]
WEBUI_AUTH_EXEMPT_PATHS = [
  str(p) for p in (WEBUI_DEFAULT_EXEMPT_PATHS if _webui_exempt is None else _webui_exempt)
  if str(p).startswith("/")
]
# MESH-API is an API bridge: scripts and integrations call these endpoints. With
# `protect_api` true (the default) they need the login or the API token like every
# other route. With it false they stay open and the login covers the dashboard and
# the admin endpoints (config, extensions, logs, restart, firmware) only.
WEBUI_AUTH_PROTECT_API = bool(_WEBUI_AUTH_CONFIG.get("protect_api", True))
WEBUI_OPEN_API_PATHS = ("/send", "/messages", "/nodes", "/connection_status", "/commands_info")
WEBUI_REDACT_SECRETS = bool(WEBUI_CONFIG.get("redact_secrets", True))

if WEBUI_AUTH_ENABLED and not WEBUI_AUTH_PASSWORD:
  # Mirror the MCP token behaviour: generate a password once, save it, print it.
  import secrets as _secrets
  WEBUI_AUTH_PASSWORD = _secrets.token_urlsafe(18)
  try:
    _cfg_on_disk = safe_load_json(CONFIG_FILE, {})
    _cfg_on_disk.setdefault("webui", {}).setdefault("auth", {})["password"] = WEBUI_AUTH_PASSWORD
    _atomic_write_json(CONFIG_FILE, _cfg_on_disk)
    print(f"🔐 WebUI login enabled with no password set; generated one and saved it to "
          f"{CONFIG_FILE}. Username: {WEBUI_AUTH_USERNAME}  Password: {WEBUI_AUTH_PASSWORD}")
  except Exception as e:
    print(f"🔐 WebUI login enabled with no password set; generated one for this run "
          f"(could not save it: {e}). Username: {WEBUI_AUTH_USERNAME}  Password: {WEBUI_AUTH_PASSWORD}")


def _webui_password_ok(given: str) -> bool:
  """Check a password against the configured one (plain text or a Werkzeug hash)."""
  stored = WEBUI_AUTH_PASSWORD
  if not stored or not given:
    return False
  if stored.startswith(("pbkdf2:", "scrypt:")):
    try:
      from werkzeug.security import check_password_hash
      return check_password_hash(stored, given)
    except Exception:
      return False
  return hmac.compare_digest(stored.encode("utf-8"), given.encode("utf-8"))


def _webui_request_authorized() -> bool:
  """True when the request carries valid Basic credentials or the API token."""
  auth = request.authorization
  if auth is not None and (getattr(auth, "type", "basic") or "basic").lower() == "basic":
    user_ok = hmac.compare_digest((auth.username or "").encode("utf-8"),
                                  WEBUI_AUTH_USERNAME.encode("utf-8"))
    pass_ok = _webui_password_ok(auth.password or "")
    if user_ok and pass_ok:
      return True
  if WEBUI_API_TOKEN:
    token = request.headers.get("X-API-Key", "")
    header = request.headers.get("Authorization", "")
    if not token and header[:7].lower() == "bearer ":
      token = header[7:].strip()
    if token and hmac.compare_digest(token.encode("utf-8"), WEBUI_API_TOKEN.encode("utf-8")):
      return True
  return False


def _webui_path_exempt(path: str) -> bool:
  for p in WEBUI_AUTH_EXEMPT_PATHS:
    base = p.rstrip("/") or "/"
    if path == base or path.startswith(base + "/"):
      return True
  return False


# Failed-login throttle: after WEBUI_FAIL_LIMIT wrong credentials from one address
# within WEBUI_FAIL_WINDOW_SEC, further attempts from it are refused until the
# window passes. Only requests that present credentials count, so the browser's
# first, credential-less requests never trip it.
# ponytail: per-address, in memory. Behind a reverse proxy every client shares the
# proxy's address; key on a trusted forwarded header if that becomes a problem.
WEBUI_FAIL_LIMIT = 10
WEBUI_FAIL_WINDOW_SEC = 300
_webui_failures = {}
_webui_failures_lock = threading.Lock()


def _webui_recent_failures(addr, note=False):
  """Failed logins from *addr* inside the window; with note=True, record one more."""
  now = time.time()
  with _webui_failures_lock:
    recent = [t for t in _webui_failures.get(addr, ()) if now - t < WEBUI_FAIL_WINDOW_SEC]
    if note:
      recent.append(now)
    if recent:
      _webui_failures[addr] = recent
    else:
      _webui_failures.pop(addr, None)
    if len(_webui_failures) > 5000:  # never let a spray of addresses grow this without bound
      _webui_failures.clear()
    return len(recent)


@app.before_request
def _webui_require_auth():
  path = request.path or "/"
  if not WEBUI_AUTH_ENABLED or _webui_path_exempt(path):
    return None
  if not WEBUI_AUTH_PROTECT_API and path in WEBUI_OPEN_API_PATHS:
    return None
  addr = request.remote_addr or "?"
  presented = bool(request.headers.get("Authorization") or request.headers.get("X-API-Key"))
  if presented and _webui_recent_failures(addr) >= WEBUI_FAIL_LIMIT:
    return Response("Too many failed logins from this address. Try again in a few minutes.\n", 429,
                    {"Retry-After": str(WEBUI_FAIL_WINDOW_SEC)})
  if _webui_request_authorized():
    return None
  if presented and _webui_recent_failures(addr, note=True) == WEBUI_FAIL_LIMIT:
    print(f"⚠️ WebUI: {WEBUI_FAIL_LIMIT} failed logins from {addr}; refusing further attempts "
          f"from it for {WEBUI_FAIL_WINDOW_SEC // 60} minutes.")
  return Response("Authentication required\n", 401,
                  {"WWW-Authenticate": 'Basic realm="MESH-API", charset="UTF-8"'})


# Config keys whose values are secrets. Matched on the key name's last part, so
# `openai_api_key`, `bot_token`, `smtp_pass`, `twilio_sid`, `secure_pin` and `webhook_url` all match
# while `max_tokens` or `enable_pin` (a boolean) are left alone.
_SECRET_KEY_RE = re.compile(r"(?:^|_)(?:api_key|key|token|secret|password|passwd|pass|sid|pin|webhook_url)$",
                            re.IGNORECASE)
SECRET_MASK = "••••••••"


def _is_secret_key(key) -> bool:
  return isinstance(key, str) and bool(_SECRET_KEY_RE.search(key))


def redact_secrets(obj):
  """Return a copy of a config object with non-empty secret string values masked."""
  if isinstance(obj, dict):
    return {k: (SECRET_MASK if _is_secret_key(k) and isinstance(v, str) and v else redact_secrets(v))
            for k, v in obj.items()}
  if isinstance(obj, list):
    return [redact_secrets(v) for v in obj]
  return obj


def restore_secrets(new, old):
  """Put back secret values the browser sent as SECRET_MASK (i.e. left unchanged)."""
  if isinstance(new, dict):
    old_d = old if isinstance(old, dict) else {}
    out = {}
    for k, v in new.items():
      if _is_secret_key(k) and v == SECRET_MASK:
        out[k] = old_d.get(k, "")
      else:
        out[k] = restore_secrets(v, old_d.get(k))
    return out
  if isinstance(new, list):
    old_l = old if isinstance(old, list) else []
    return [restore_secrets(v, old_l[i] if i < len(old_l) else None) for i, v in enumerate(new)]
  return new


messages = []
interface = None
# Bumped every time the Meshtastic interface object is replaced (a reconnect).
# A reply that was queued before the reconnect carries the generation it was
# asked on; sending it through the new object would answer a message nobody sent
# any more, so the delivery step refuses on a mismatch.
mesh_interface_send_gen = 0
# v0.7.2.2: real-time mesh traffic monitor. Each event is (epoch_seconds, network,
# direction) where direction is "rx" or "tx". Bounded ring buffer (~last hour at a
# busy mesh's packet rate). v0.7.2.3: rx now counts *all* received packets, not just
# text messages.
traffic_events = collections.deque(maxlen=60000)


def record_traffic(network="meshtastic", direction="rx"):
    """Record a single mesh radio traffic event for the WebUI traffic monitor."""
    try:
        traffic_events.append((time.time(), network, direction))
    except Exception:
        pass


# v0.7.2.4: track which nodes are heard via MQTT vs direct RF. node_id -> {"mqtt": bool,
# "ts": epoch}. A node is flagged MQTT if its most recent packet arrived with the MQTT
# flag set. Used to badge nodes in the list and on the map.
mqtt_nodes = {}


def record_node_mqtt(node_id, via_mqtt):
    """Record whether a node's latest packet arrived via MQTT (vs direct RF)."""
    if not node_id:
        return
    try:
        mqtt_nodes[str(node_id)] = {"mqtt": bool(via_mqtt), "ts": time.time()}
    except Exception:
        pass

# v0.7.0: core-owned MeshCore radio manager (set up in main()).
meshcore_manager = None
# v0.7.0: MCP server (set up in main()).
mcp_server = None
# v0.7.0: firmware update manager (set up in main()).
firmware_updater = None
# Staged-startup guard: when both radios share a USB bus we start MeshCore only
# after Meshtastic has connected, to avoid handshake-breaking bus contention.
_meshcore_started = threading.Event()
# Recent bridged-message fingerprints to break cross-network echo loops.
_bridge_recent = []
STARTUP_INFO_PRINTED = False  # guard to avoid duplicate startup prints

lastDMNode = None
lastChannelIndex = None

# -----------------------------
# Extension System Initialisation
# -----------------------------
EXTENSIONS_PATH = config.get("extensions_path", "./extensions")
extension_loader = None  # initialised in main() after helpers are defined

# -----------------------------
# Location Lookup Function
# -----------------------------
def get_node_location(node_id):
    if interface and hasattr(interface, "nodes") and node_id in interface.nodes:
        pos = interface.nodes[node_id].get("position", {})
        lat = pos.get("latitude")
        lon = pos.get("longitude")
        tstamp = pos.get("time")
        return lat, lon, tstamp
    return None, None, None

# -----------------------------
# Config Editor Endpoints (after app creation)
# -----------------------------
@app.route("/config_editor/load", methods=["GET"])
def config_editor_load():
  try:
    cfg = safe_load_json(CONFIG_FILE, {})
    cmds = safe_load_json(COMMANDS_CONFIG_FILE, {"commands": []})
    try:
      with open(MOTD_FILE, "r", encoding="utf-8") as f:
        motd = f.read()
    except FileNotFoundError:
      motd = ""
    if WEBUI_REDACT_SECRETS:
      cfg = redact_secrets(cfg)
    return jsonify({"config": cfg, "commands_config": cmds, "motd": motd})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

@app.route("/config_editor/save", methods=["POST"])
def config_editor_save():
  try:
    data = request.get_json(force=True) or {}
    cfg = data.get("config", {})
    cmds = data.get("commands_config", {})
    motd = data.get("motd", "")
    if not isinstance(cfg, dict):
      return jsonify({"message": "config must be a JSON object"}), 400
    if not isinstance(cmds, dict):
      return jsonify({"message": "commands_config must be a JSON object"}), 400
    # Drop any null values before persisting so a cleared numeric field in the
    # config form can never brick the next startup coercion (GitHub #60).
    cfg = _strip_null_config(cfg)
    # Secrets the browser received masked come back as SECRET_MASK: keep the stored value.
    cfg = restore_secrets(cfg, safe_load_json(CONFIG_FILE, {}))
    _atomic_write_json(CONFIG_FILE, cfg)
    _atomic_write_json(COMMANDS_CONFIG_FILE, cmds)
    _atomic_write_text(MOTD_FILE, motd)
    return jsonify({"status": "ok"})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

# --- Config backup: return a ZIP of config and logs that matter ---
@app.route("/config_editor/backup", methods=["GET"])
def config_editor_backup():
  try:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
      # Add core config files if present
      for p in (CONFIG_FILE, COMMANDS_CONFIG_FILE, MOTD_FILE):
        if os.path.exists(p):
          zf.write(p, arcname=f"config/{os.path.basename(p)}")
      # Add last logs if present
      if os.path.exists(LOG_FILE):
        zf.write(LOG_FILE, arcname=f"logs/{os.path.basename(LOG_FILE)}")
      if os.path.exists(SCRIPT_LOG_FILE):
        zf.write(SCRIPT_LOG_FILE, arcname=f"logs/{os.path.basename(SCRIPT_LOG_FILE)}")
      if os.path.exists(ARCHIVE_FILE):
        zf.write(ARCHIVE_FILE, arcname=f"logs/{os.path.basename(ARCHIVE_FILE)}")
    mem.seek(0)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return send_file(mem, as_attachment=True, download_name=f"mesh-api-backup-{ts}.zip", mimetype="application/zip")
  except Exception as e:
    return jsonify({"message": str(e)}), 500

# --- Extension Management API Endpoints ---
@app.route("/extensions/status", methods=["GET"])
def extensions_status():
  """Return status of all extensions (loaded and available)."""
  if not extension_loader:
    return jsonify({"loaded": {}, "available": {}})
  loaded_info = {}
  for slug, ext in extension_loader.loaded.items():
    loaded_info[slug] = {
      "name": ext.name,
      "version": ext.version,
      "enabled": True,
      "commands": list(ext.commands.keys()),
    }
  return jsonify({"loaded": loaded_info, "available": extension_loader.available})

@app.route("/extensions/config/<slug>", methods=["GET"])
def extensions_config_get(slug):
  """Return the config.json for a specific extension."""
  # Validate slug to prevent path traversal (e.g. slug=".." would read the
  # main config.json and leak every API key/secret). Mirrors the PUT/POST guard.
  if "/" in slug or "\\" in slug or ".." in slug:
    return jsonify({"message": "Invalid extension name"}), 400
  ext_path = os.path.join(os.path.abspath(EXTENSIONS_PATH), slug, "config.json")
  if not os.path.isfile(ext_path):
    return jsonify({"message": f"Extension '{slug}' config not found"}), 404
  try:
    with open(ext_path, "r", encoding="utf-8") as f:
      ext_config = json.load(f)
    if WEBUI_REDACT_SECRETS:
      ext_config = redact_secrets(ext_config)
    return jsonify(ext_config)
  except Exception as e:
    return jsonify({"message": str(e)}), 500

@app.route("/extensions/config/<slug>", methods=["PUT", "POST"])
def extensions_config_save(slug):
  """Save updated config.json for a specific extension."""
  # Validate slug to prevent path traversal
  if "/" in slug or "\\" in slug or ".." in slug:
    return jsonify({"message": "Invalid extension name"}), 400
  ext_path = os.path.join(os.path.abspath(EXTENSIONS_PATH), slug, "config.json")
  if not os.path.isfile(ext_path):
    return jsonify({"message": f"Extension '{slug}' config not found"}), 404
  try:
    data = request.get_json(force=True)
    if not isinstance(data, dict):
      return jsonify({"message": "Config must be a JSON object"}), 400
    # Strip nulls so a cleared numeric field in the extension config form can't
    # brick an extension whose accessor does int(config.get(...)) — the same
    # class of bug as GitHub #60 in the main config editor.
    data = _strip_null_config(data)
    data = restore_secrets(data, safe_load_json(ext_path, {}))
    _atomic_write_json(ext_path, data)
    add_script_log(f"[WebUI] Extension '{slug}' config saved.")
    return jsonify({"status": "ok"})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

@app.route("/extensions/toggle/<slug>", methods=["POST"])
def extensions_toggle(slug):
  """Toggle an extension's enabled state and return new state."""
  if "/" in slug or "\\" in slug or ".." in slug:
    return jsonify({"message": "Invalid extension name"}), 400
  ext_path = os.path.join(os.path.abspath(EXTENSIONS_PATH), slug, "config.json")
  if not os.path.isfile(ext_path):
    return jsonify({"message": f"Extension '{slug}' config not found"}), 404
  try:
    with open(ext_path, "r", encoding="utf-8") as f:
      ext_config = json.load(f)
    ext_config["enabled"] = not ext_config.get("enabled", False)
    _atomic_write_json(ext_path, ext_config)
    new_state = ext_config["enabled"]
    # Keep the loader's in-memory state in sync so /extensions/status (and the
    # WebUI) reflect the new enabled flag immediately, without a restart.
    if extension_loader and slug in extension_loader.available:
      extension_loader.available[slug]["enabled"] = new_state
    # v0.7.3.1: actually load/unload the extension live so the change takes
    # effect immediately — previously disabling a *running* extension only
    # flipped the on-disk flag, leaving it active (and the status dot green)
    # until a manual reload/restart, so the button appeared to do nothing.
    applied_live = False
    if extension_loader:
      try:
        if new_state and slug not in extension_loader.loaded:
          ext_dir = os.path.join(os.path.abspath(EXTENSIONS_PATH), slug)
          extension_loader._load_extension(slug, ext_dir)
          applied_live = slug in extension_loader.loaded
        elif (not new_state) and slug in extension_loader.loaded:
          inst = extension_loader.loaded.pop(slug)
          try:
            inst.on_unload()
          except Exception as ue:
            dprint(f"on_unload error for {slug}: {ue}")
          for cmd in list(extension_loader.command_registry.keys()):
            if extension_loader.command_registry.get(cmd) is inst:
              del extension_loader.command_registry[cmd]
          applied_live = slug not in extension_loader.loaded
      except Exception as le:
        dprint(f"live toggle load/unload error for {slug}: {le}")
    note = "Applied live." if applied_live else "Reload or restart to apply."
    add_script_log(f"[WebUI] Extension '{slug}' {'enabled' if new_state else 'disabled'}.")
    return jsonify({"status": "ok", "enabled": new_state, "loaded": bool(extension_loader and slug in extension_loader.loaded), "applied_live": applied_live, "note": note})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

@app.route("/extensions/reload", methods=["POST"])
def extensions_reload():
  """Hot-reload all extensions."""
  if not extension_loader:
    return jsonify({"message": "Extension system not available"}), 503
  try:
    extension_loader.reload()
    add_script_log("[WebUI] Extensions hot-reloaded.")
    return jsonify({"status": "ok"})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

# --- Soft restart: signal reconnect and reload config ---
@app.route("/restart", methods=["POST"])
def restart_service():
  try:
    data = request.get_json(silent=True) or {}
    mode = (data.get("mode") or "soft").lower()
    if mode == "hard":
      add_script_log("Hard restart requested via WebUI.")
      # Spawn a fresh process and exit current one
      python = sys.executable
      args = [python, os.path.abspath(__file__)]
      creationflags = 0
      # On Windows, detach new console to avoid blocking
      if platform.system() == 'Windows':
        creationflags = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)
      subprocess.Popen(args, close_fds=True, creationflags=creationflags)
      # Delay exit slightly to allow HTTP response to flush
      threading.Timer(0.5, lambda: os._exit(0)).start()
      return jsonify({"status": "hard-restarting"})
    else:
      # Soft restart: signal interface loop to reconnect
      reset_event.set()
      add_script_log("Soft restart requested via WebUI.")
      return jsonify({"status": "soft-restarting"})
  except Exception as e:
    return jsonify({"message": str(e)}), 500

def load_archive():
    global messages
    if os.path.exists(ARCHIVE_FILE):
        try:
            with open(ARCHIVE_FILE, "r", encoding="utf-8") as f:
                arr = json.load(f)
            if isinstance(arr, list):
                messages = arr
                print(f"Loaded {len(messages)} messages from archive.")
        except Exception as e:
            print(f"⚠️ Could not load archive {ARCHIVE_FILE}: {e}")
    else:
        print("No archive found; starting fresh.")

def save_archive():
    try:
        with open(ARCHIVE_FILE, "w", encoding="utf-8") as f:
            json.dump(messages, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save archive to {ARCHIVE_FILE}: {e}")

def parse_node_id(node_str_or_int):
    if isinstance(node_str_or_int, int):
        return node_str_or_int
    if isinstance(node_str_or_int, str):
        if node_str_or_int == '^all':
            return BROADCAST_ADDR
        if node_str_or_int.lower() in ['!ffffffff', '!ffffffffl']:
            return BROADCAST_ADDR
        if node_str_or_int.startswith('!'):
            hex_part = node_str_or_int[1:]
            try:
                return int(hex_part, 16)
            except ValueError:
                dprint(f"parse_node_id: Unable to parse hex from {node_str_or_int}")
                return None
        try:
            return int(node_str_or_int)
        except ValueError:
            dprint(f"parse_node_id: {node_str_or_int} not recognized as int or hex.")
            return None
    return None

def get_node_fullname(node_id):
    """Return the full (long) name if available, otherwise the short name."""
    if interface and hasattr(interface, "nodes") and node_id in interface.nodes:
        user_dict = interface.nodes[node_id].get("user", {})
        return user_dict.get("longName", user_dict.get("shortName", f"Node_{node_id}"))
    return f"Node_{node_id}"

def get_node_shortname(node_id):
    if interface and hasattr(interface, "nodes") and node_id in interface.nodes:
        user_dict = interface.nodes[node_id].get("user", {})
        return user_dict.get("shortName", f"Node_{node_id}")
    return f"Node_{node_id}"

def log_message(node_id, text, is_emergency=False, reply_to=None, direct=False, channel_idx=None,
                network="meshtastic", display_name=None):
    if node_id == "WebUI":
        display_id = "WebUI"
    elif display_name:
        display_id = f"{display_name} ({node_id})"
    else:
        display_id = f"{get_node_shortname(node_id)} ({node_id})"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    entry = {
        "timestamp": timestamp,
        "node": display_id,
        "node_id": None if node_id == "WebUI" else node_id,
        "message": text,
        "emergency": is_emergency,
        "reply_to": reply_to,
        "direct": direct,
        "channel_idx": channel_idx,
        "network": network,
    }
    messages.append(entry)
    if len(messages) > 100:
        messages.pop(0)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as logf:
            logf.write(f"{timestamp} | {display_id} | EMERGENCY={is_emergency} | {text}\n")
    except Exception as e:
        print(f"⚠️ Could not write to {LOG_FILE}: {e}")
    save_archive()
    return entry

def split_message(text):
    if not text:
        return []
    chunks = []
    remaining = text
    for _ in range(MAX_CHUNKS):
        if not remaining:
            break
        if len(remaining) <= MAX_CHUNK_SIZE:
            chunks.append(remaining)
            break
        # Try to split at a word boundary
        slice_end = MAX_CHUNK_SIZE
        space_idx = remaining.rfind(' ', 0, slice_end)
        if space_idx > slice_end // 2:
            slice_end = space_idx
        chunks.append(remaining[:slice_end].rstrip())
        remaining = remaining[slice_end:].lstrip()
    return chunks

def add_ai_prefix(text: str) -> str:
  """Prefix AI marker if not already present."""
  t = (text or "").lstrip()
  if t.startswith(AI_PREFIX_TAG):
    return text
  # Tag already includes trailing hyphen and space
  return f"{AI_PREFIX_TAG}{text}" if text else text

def sanitize_model_output(text: str) -> str:
  """Remove any 'thinking' style tags/blocks and normalize output for mesh.

  Strips XML-like think tags, fenced blocks labeled as thinking/analysis/etc.,
  bracketed/parenthesized meta notes, YAML/JSON-style reasoning fields, and
  common heading lines like "Thought:". Also normalizes to printable ASCII
  and collapses whitespace.
  """
  if not text:
    return ""
  s = str(text)
  try:
    # XML-like think blocks
    s = re.sub(r"<(?:think|thought|chain[ _\s-]*of[ _\s-]*thought)[^>]*>.*?</(?:think|thought|chain[ _\s-]*of[ _\s-]*thought)>", "", s, flags=re.IGNORECASE | re.DOTALL)
    # Fenced blocks labeled as thinking/meta
    s = re.sub(r"```[ \t]*(?:thinking|analysis|reasoning|plan|thoughts?|cot|chain[ _\s-]*of[ _\s-]*thought|inner(?:\s|-)?monologue|reflection|critique)\b[\s\S]*?```", "", s, flags=re.IGNORECASE)
    # Inline meta markers
    s = re.sub(r"\[(?:\s*(?:think|thinking|thoughts?|reasoning|analysis|plan|critique|reflection)[^\]]*)\]", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\((?:\s*(?:think|thinking|thoughts?|reasoning|analysis|plan|critique|reflection)[^\)]*)\)", "", s, flags=re.IGNORECASE)
    # Fullwidth bracket meta
    s = re.sub(r"【[^】]*】", "", s)
    # Heading lines like "Thought:", "Reasoning:", etc.
    s = re.sub(r"(?mi)^\s*(?:Thoughts?|Thinking|Reasoning|Analysis|Reflection|Critique|Self-critique|Chain\s*of\s*Thought|COT|Inner\s*Monologue|Plan|System|Tool|Action|Observation)\s*:\s*.*$\n?", "", s)
    # YAML-like sections (reasoning: | then indented lines)
    s = re.sub(r"(?mis)^\s*(?:reasoning|analysis|thoughts?|plan|critique|inner[ _-]?monologue|chain[ _-]?of[ _-]?thought|cot)\s*:\s*(?:\|\s*)?(?:\n(?:\s{2,}.+))*", "", s)
    # [BEGIN REASONING] ... [END REASONING]
    s = re.sub(r"\[\s*BEGIN[^\]]*(?:REASONING|THINKING|ANALYSIS)[^\]]*\][\s\S]*?\[\s*END[^\]]*\]", "", s, flags=re.IGNORECASE)
    # JSON-like meta fields
    s = re.sub(r"\"(?:reasoning|analysis|thoughts?|plan|critique|inner[_\s-]?monologue)\"\s*:\s*\"(?:\\\"|[^\"])*\"\s*,?", "", s, flags=re.IGNORECASE)
    # Normalize and collapse
    s = unidecode(s)
    s = ''.join(ch for ch in s if ch.isprintable())
    s = ' '.join(s.split())
    return s
  except Exception:
    return s

def send_broadcast_chunks(interface, text, channelIndex):
    dprint(f"send_broadcast_chunks: text='{text}', channelIndex={channelIndex}")
    info_print(f"[Info] Sending broadcast on channel {channelIndex} → '{text}'")
    if interface is None:
        print("❌ Cannot send broadcast: interface is None.")
        return
    if not text:
        return
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        try:
            interface.sendText(chunk, destinationId=BROADCAST_ADDR, channelIndex=channelIndex, wantAck=True)
            time.sleep(CHUNK_DELAY)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError) as e:
            print(f"❌ Connection error sending broadcast chunk: {e}")
            reset_event.set()
            break
        except Exception as e:
            print(f"❌ Error sending broadcast chunk: {e}")
            error_code = getattr(e, 'errno', None) or getattr(e, 'winerror', None)
            if error_code in (10053, 10054, 10060):
                reset_event.set()
            break
        else:
            info_print(f"[Info] Successfully sent chunk {i+1}/{len(chunks)} on ch={channelIndex}.")
            record_traffic("meshtastic", "tx")

def send_direct_chunks(interface, text, destinationId):
    dprint(f"send_direct_chunks: text='{text}', destId={destinationId}")
    info_print(f"[Info] Sending direct message to node {destinationId} => '{text}'")
    if interface is None:
        print("❌ Cannot send direct message: interface is None.")
        return
    if not text:
        return
    ephemeral_ok = hasattr(interface, "sendDirectText")
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        try:
            if ephemeral_ok:
                interface.sendDirectText(destinationId, chunk, wantAck=True)
            else:
                interface.sendText(chunk, destinationId=destinationId, wantAck=True)
            time.sleep(CHUNK_DELAY)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError) as e:
            print(f"❌ Connection error sending direct chunk: {e}")
            reset_event.set()
            break
        except Exception as e:
            print(f"❌ Error sending direct chunk: {e}")
            error_code = getattr(e, 'errno', None) or getattr(e, 'winerror', None)
            if error_code in (10053, 10054, 10060):
                reset_event.set()
            break
        else:
            info_print(f"[Info] Direct chunk {i+1}/{len(chunks)} to {destinationId} sent.")
            record_traffic("meshtastic", "tx")

def send_to_lmstudio(user_message: str):
    """Chat/completion request to LM Studio with explicit model name."""
    dprint(f"send_to_lmstudio: user_message='{user_message}'")
    info_print("[Info] Routing user message to LMStudio…")
    payload = {
        "model": LMSTUDIO_CHAT_MODEL,  # **mandatory when multiple models loaded**
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": user_message},
        ],
        "max_tokens": MAX_RESPONSE_LENGTH,
    }
    try:
        response = requests.post(LMSTUDIO_URL, json=payload, timeout=LMSTUDIO_TIMEOUT)
        if response.status_code == 200:
            j = response.json()
            dprint(f"LMStudio raw ⇒ {j}")
            ai_resp = (
                j.get("choices", [{}])[0]
                  .get("message", {})
                  .get("content", "🤖 [No response]")
            )
            ai_resp = sanitize_model_output(ai_resp)
            return ai_resp[:MAX_RESPONSE_LENGTH]
        else:
            print(f"⚠️ LMStudio error: {response.status_code} - {response.text}")
            return None
    except Exception as e:
        print(f"⚠️ LMStudio request failed: {e}")
        return None
def lmstudio_embed(text: str):
    """Return an embedding vector (if you ever need it)."""
    payload = {
        "model": LMSTUDIO_EMBEDDING_MODEL,
        "input": text,
															   
    }
    try:
        r = requests.post(
            "http://localhost:1234/v1/embeddings",
            json=payload,
            timeout=LMSTUDIO_TIMEOUT,
        )
        if r.status_code == 200:
            vec = r.json().get("data", [{}])[0].get("embedding")
            return vec
        else:
            dprint(f"LMStudio embed error {r.status_code}: {r.text}")
					   
    except Exception as exc:
        dprint(f"LMStudio embed exception: {exc}")
    return None
def send_to_openai(user_message):
    dprint(f"send_to_openai: user_message='{user_message}'")
    info_print("[Info] Routing user message to OpenAI...")
    if not OPENAI_API_KEY:
        print("⚠️ No OpenAI API key provided.")
        return None
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}"
    }
    payload = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message}
        ],
    }
    # GPT-5 / o-series are *reasoning* models: hidden reasoning tokens are
    # counted against the completion budget, so a small max_tokens leaves no
    # room for visible text (the user just gets an empty reply). They also
    # require 'max_completion_tokens' instead of 'max_tokens'. Detect these and
    # give them a generous budget; we still truncate the visible answer to
    # MAX_RESPONSE_LENGTH afterward for the mesh.
    model_l = (OPENAI_MODEL or "").lower()
    is_reasoning = model_l.startswith(("gpt-5", "o1", "o3", "o4"))
    if is_reasoning:
        # Headroom for reasoning + the visible answer (configurable).
        payload["max_completion_tokens"] = int(config.get("openai_reasoning_max_tokens", 2000))
    else:
        payload["max_tokens"] = MAX_RESPONSE_LENGTH
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=OPENAI_TIMEOUT)
        if r.status_code == 200:
            jr = r.json()
            dprint(f"OpenAI raw => {jr}")
            choice0 = (jr.get("choices") or [{}])[0]
            content = (choice0.get("message") or {}).get("content") or ""
            if not content.strip():
                finish = choice0.get("finish_reason")
                usage = jr.get("usage", {})
                print(
                    f"⚠️ OpenAI returned empty content (model={OPENAI_MODEL}, "
                    f"finish_reason={finish}, usage={usage}). For reasoning "
                    f"models, raise 'openai_reasoning_max_tokens' in config."
                )
                return None
            content = sanitize_model_output(content)
            return content[:MAX_RESPONSE_LENGTH]
        else:
            print(f"⚠️ OpenAI error: {r.status_code} => {r.text}")
            return None
    except Exception as e:
        print(f"⚠️ OpenAI request failed: {e}")
        return None

def send_to_ollama(user_message):
    dprint(f"send_to_ollama: user_message='{user_message}'")
    info_print("[Info] Routing user message to Ollama...")
    # Normalize text for non-ASCII characters using unidecode
    user_message = unidecode(user_message)
    combined_prompt = f"{SYSTEM_PROMPT}\n{user_message}"
    payload = {
        "prompt": combined_prompt,
        "model": OLLAMA_MODEL,
        "stream": False,  # Disable streaming responses for simpler parsing
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": OLLAMA_OPTIONS,
    }

    # Simple retry for transient failures
    def _sanitize(text: str) -> str:
        try:
            t = text or ""
            # Normalize weird unicode and strip control chars
            t = unidecode(t)
            t = ''.join(ch for ch in t if ch.isprintable())
            # Collapse excessive whitespace
            return ' '.join(t.split())
        except Exception:
            return text or ""

    # Hint Ollama to limit token generation to avoid wasting time on text that gets truncated
    payload["options"] = dict(payload.get("options") or {})
    payload["options"].setdefault("num_predict", MAX_RESPONSE_LENGTH)

    for attempt in range(2):  # up to 2 attempts
        try:
            r = http_session.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
            if r.status_code == 200:
                jr = r.json()
                dprint(f"Ollama raw => {jr}")
                resp = jr.get("response", "")
                clean = sanitize_model_output(_sanitize(resp))
                return (clean if clean else "🤖 [No response]")[:MAX_RESPONSE_LENGTH]
            else:
                print(f"⚠️ Ollama error: {r.status_code} => {r.text}")
        except Exception as e:
            print(f"⚠️ Ollama request failed (attempt {attempt+1}): {e}")
        time.sleep(0.5 * (attempt + 1))
    return None

def send_to_claude(user_message):
    dprint(f"send_to_claude: user_message='{user_message}'")
    info_print("[Info] Routing user message to Claude...")
    if not CLAUDE_API_KEY:
        print("⚠️ No Claude API key provided.")
        return None
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": CLAUDE_API_KEY,
        "anthropic-version": "2023-06-01",
    }
    payload = {
        "model": CLAUDE_MODEL,
        "max_tokens": MAX_RESPONSE_LENGTH,
        "system": SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": user_message}
        ],
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=CLAUDE_TIMEOUT)
        if r.status_code == 200:
            jr = r.json()
            dprint(f"Claude raw => {jr}")
            content_blocks = jr.get("content", [])
            text_parts = [b.get("text", "") for b in content_blocks if b.get("type") == "text"]
            content = " ".join(text_parts) if text_parts else "🤖 [No response]"
            content = sanitize_model_output(content)
            return content[:MAX_RESPONSE_LENGTH]
        else:
            print(f"⚠️ Claude error: {r.status_code} => {r.text}")
            return None
    except Exception as e:
        print(f"⚠️ Claude request failed: {e}")
        return None

def send_to_gemini(user_message):
    dprint(f"send_to_gemini: user_message='{user_message}'")
    info_print("[Info] Routing user message to Gemini...")
    if not GEMINI_API_KEY:
        print("⚠️ No Gemini API key provided.")
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    headers = {"Content-Type": "application/json"}
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {"role": "user", "parts": [{"text": user_message}]}
        ],
        "generationConfig": {
            "maxOutputTokens": MAX_RESPONSE_LENGTH,
        },
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=GEMINI_TIMEOUT)
        if r.status_code == 200:
            jr = r.json()
            dprint(f"Gemini raw => {jr}")
            candidates = jr.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                content = " ".join(p.get("text", "") for p in parts)
            else:
                content = "🤖 [No response]"
            content = sanitize_model_output(content)
            return content[:MAX_RESPONSE_LENGTH]
        else:
            print(f"⚠️ Gemini error: {r.status_code} => {r.text}")
            return None
    except Exception as e:
        print(f"⚠️ Gemini request failed: {e}")
        return None

# -----------------------------
# Generic OpenAI-Compatible Helper
# -----------------------------
def _ai_request_payload(model, messages, base_url=""):
    """Build the chat/completions request body.

    Extracted so the web-tools loop and the plain sender cannot drift apart:
    they must send the same body, and the loop is only allowed to add the tool
    fields on top of it.
    """
    return {
        "model": model,
        "messages": messages,
        "max_tokens": MAX_RESPONSE_LENGTH,
    }


class _AIResponse:
    """A chat/completions reply kept in both forms the callers need.

    ``parsed`` is the decoded body, or None when the body is not JSON. ``text`` is
    the body exactly as the server sent it. Both matter: the tool loop reads
    ``choices[0].message.tool_calls`` out of ``parsed``, while the error log has
    always printed ``text``. Printing the re-parsed form instead turns the
    provider's own words into a Python repr, which is how a JSON error body
    reaches an operator reading the log.

    Parsing is deliberately not wrapped in the callers' exception handler: the
    text-only sender has always reported a body it cannot read as a failed
    request, and that is the contract MCP, Telegram, MeshCore and the channel
    agents already rely on.

    ``decode_error`` carries the exception raised by that failed parse, kept as an
    exception rather than a message because the plain senders let it escape from
    ``r.json()`` and their caller prints ``request failed: <that message>``. The
    refactor has to keep the reason, rather than degrade it into a complaint about
    a None it produced itself.
    """

    __slots__ = ("parsed", "text", "decode_error")

    def __init__(self, parsed, text, decode_error=None):
        self.parsed = parsed
        self.text = text
        self.decode_error = decode_error


def _ai_parse_response(r):
    try:
        return _AIResponse(r.json(), r.text)
    except ValueError as e:
        return _AIResponse(None, r.text, e)


def _ai_post(url, headers, payload, timeout, provider_name, allow_redirects=True):
    """One POST to a chat/completions endpoint. Returns (status, _AIResponse).

    The web-tools loop needs the parsed body because a tool call lives in
    ``choices[0].message.tool_calls``, which the text-only path discards, and the
    sender needs the untouched text for its error line. Exceptions are the
    caller's to report: the text-only sender prints one "request failed" line,
    and the tool loop treats a failure as an unknown outcome without forwarding a
    third-party message.

    ``allow_redirects=False`` is for the tool loop, so the destination of a tool
    round stays the one the operator configured. What a redirect would otherwise do
    depends on the status and on whether the host changes: measured against
    requests 2.34.2, a same-origin 301/302/303 re-sends as GET with the Authorization
    header kept and the body dropped, a same-origin 307/308 re-sends as POST with the
    header and the body both kept, and once the host (or even the port) changes the
    Authorization header is dropped while a 307/308 still re-sends the body. In every
    case the body the loop parses comes back from a destination the operator never
    configured. Refusing redirects avoids depending on which of those rules applies.
    The plain sender keeps the requests default so existing behaviour is untouched.
    """
    r = requests.post(url, headers=headers, json=payload, timeout=timeout,
                      allow_redirects=allow_redirects)
    return r.status_code, _ai_parse_response(r)


def _ai_extract_text(body):
    """Pull the reply text out of a chat/completions body exactly as the sender does.

    Malformed bodies raise here, and the text-only sender has always caught that
    as a failed request. The loop calls it only after checking the shape.
    """
    content = (
        body.get("choices", [{}])[0]
          .get("message", {})
          .get("content", "🤖 [No response]")
    )
    content = sanitize_model_output(content)
    return content[:MAX_RESPONSE_LENGTH]


def _ai_request_text(url, headers, payload, timeout, provider_name):
    """The text-only request: same body, same diagnostics, same return contract.

    ``_ai_extract_text`` raising on a body it cannot read is caught here, exactly
    as the inline request handling always caught it, so a malformed success
    response still returns None with one "request failed" line.
    """
    try:
        status, response = _ai_post(url, headers, payload, timeout, provider_name)
        if status != 200:
            print(f"⚠️ {provider_name} error: {status} => {response.text}")
            return None
        if response.parsed is None:
            # A success status whose body is not a usable chat completion. When the
            # body would not decode at all, main reached this through r.json(), so
            # re-raising the decoder's own exception keeps that diagnostic line
            # exactly as it has always been. A body that decoded to JSON null is a
            # different complaint and gets its own wording: the body decoded, so the
            # line cannot say it was not JSON, and an operator reading that would go
            # looking for a broken serializer rather than a provider that answered
            # with the wrong document.
            raise response.decode_error or ValueError(
                "response body is JSON null, not a chat completion")
        dprint(f"{provider_name} raw => {response.parsed}")
        return _ai_extract_text(response.parsed)
    except Exception as e:
        print(f"⚠️ {provider_name} request failed: {e}")
        return None


def _ai_base_url(base_url):
    return base_url.rstrip("/") + "/chat/completions" if "/chat/completions" not in base_url else base_url


def _ai_headers(api_key):
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }


def _send_to_openai_compatible(user_message, provider_name, api_key, base_url, model, timeout):
    """Shared helper for any provider with an OpenAI-compatible chat/completions API.

    The request body it builds is the same one each of these senders has always
    built; only the request/response plumbing below it is shared.
    """
    dprint(f"send_to_{provider_name}: user_message='{user_message}'")
    info_print(f"[Info] Routing user message to {provider_name}...")
    if not api_key:
        print(f"⚠️ No {provider_name} API key provided.")
        return None
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message}]
    payload = _ai_request_payload(model, messages, base_url)
    return _ai_request_text(_ai_base_url(base_url), _ai_headers(api_key), payload, timeout,
                            provider_name)

def send_to_grok(user_message):
    return _send_to_openai_compatible(
        user_message, "Grok", GROK_API_KEY,
        "https://api.x.ai/v1/chat/completions", GROK_MODEL, GROK_TIMEOUT)

def send_to_openrouter(user_message):
    return _send_to_openai_compatible(
        user_message, "OpenRouter", OPENROUTER_API_KEY,
        "https://openrouter.ai/api/v1/chat/completions", OPENROUTER_MODEL, OPENROUTER_TIMEOUT)

def send_to_groq(user_message):
    return _send_to_openai_compatible(
        user_message, "Groq", GROQ_API_KEY,
        "https://api.groq.com/openai/v1/chat/completions", GROQ_MODEL, GROQ_TIMEOUT)

def send_to_deepseek(user_message):
    return _send_to_openai_compatible(
        user_message, "DeepSeek", DEEPSEEK_API_KEY,
        "https://api.deepseek.com/v1/chat/completions", DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT)

def send_to_mistral(user_message):
    return _send_to_openai_compatible(
        user_message, "Mistral", MISTRAL_API_KEY,
        "https://api.mistral.ai/v1/chat/completions", MISTRAL_MODEL, MISTRAL_TIMEOUT)

def send_to_openai_compatible(user_message):
    if not OPENAI_COMPAT_URL:
        print("⚠️ No openai_compatible_url configured.")
        return None
    return _send_to_openai_compatible(
        user_message, "OpenAI-Compatible", OPENAI_COMPAT_API_KEY,
        OPENAI_COMPAT_URL, OPENAI_COMPAT_MODEL, OPENAI_COMPAT_TIMEOUT)

def send_to_home_assistant(user_message):
    dprint(f"send_to_home_assistant: user_message='{user_message}'")
    info_print("[Info] Routing user message to Home Assistant...")
    if not HOME_ASSISTANT_URL:
        return None
    headers = {"Content-Type": "application/json"}
    if HOME_ASSISTANT_TOKEN:
        headers["Authorization"] = f"Bearer {HOME_ASSISTANT_TOKEN}"
    payload = {"text": user_message}
    if HOME_ASSISTANT_AGENT_ID:
        payload["agent_id"] = HOME_ASSISTANT_AGENT_ID
    if HOME_ASSISTANT_LANGUAGE:
        payload["language"] = HOME_ASSISTANT_LANGUAGE
    try:
        r = requests.post(HOME_ASSISTANT_URL, json=payload, headers=headers, timeout=HOME_ASSISTANT_TIMEOUT)
        if r.status_code == 200:
            data = r.json()
            dprint(f"HA raw => {data}")
            speech = data.get("response", {}).get("speech", {})
            answer = speech.get("plain", {}).get("speech")
            if answer:
                answer = sanitize_model_output(answer)
                return answer[:MAX_RESPONSE_LENGTH]
            return "🤖 [No response from Home Assistant]"
        else:
            print(f"⚠️ HA error: {r.status_code} => {r.text}")
            return None
    except Exception as e:
        print(f"⚠️ HA request failed: {e}")
        return None

def send_to_named_endpoint(name, prompt):
    """Route a prompt to a user-defined named AI endpoint (see AI_ENDPOINTS).

    Named endpoints all speak the OpenAI-compatible chat/completions API, so a
    single helper drives any of them with the endpoint's own URL/key/model.
    """
    ep = AI_ENDPOINTS.get(name) if isinstance(AI_ENDPOINTS, dict) else None
    if not isinstance(ep, dict):
        print(f"⚠️ Unknown AI endpoint: {name}")
        return None
    ep_type = (ep.get("type") or "openai_compatible").lower()
    url = (ep.get("url") or "").strip() or AI_ENDPOINT_TYPE_URLS.get(ep_type, "")
    if not url:
        print(f"⚠️ AI endpoint '{name}' has no URL (type '{ep_type}').")
        return None
    api_key = ep.get("api_key", "")
    model = ep.get("model", "")
    timeout = int(ep.get("timeout", 60) or 60)
    return _send_to_openai_compatible(prompt, f"endpoint:{name}", api_key, url, model, timeout)


def _named_endpoint_route(name):
    """Resolved (base_url, api_key, model, timeout) for a named endpoint, or None."""
    ep = AI_ENDPOINTS.get(name) if isinstance(AI_ENDPOINTS, dict) else None
    if not isinstance(ep, dict):
        return None
    ep_type = (ep.get("type") or "openai_compatible").lower()
    url = (ep.get("url") or "").strip() or AI_ENDPOINT_TYPE_URLS.get(ep_type, "")
    if not url:
        return None
    return url, ep.get("api_key", ""), ep.get("model", ""), int(ep.get("timeout", 60) or 60)


def _endpoint_models_url(ep):
    """Derive a token-free health-check URL (``/models``) from an endpoint.

    Every named endpoint speaks the OpenAI-compatible API, which exposes a
    ``/models`` listing alongside ``/chat/completions``. Hitting it costs zero
    tokens, so it's ideal for a heartbeat. Returns ("" , "") if no URL is set.
    """
    ep_type = (ep.get("type") or "openai_compatible").lower()
    url = (ep.get("url") or "").strip() or AI_ENDPOINT_TYPE_URLS.get(ep_type, "")
    if not url:
        return ""
    base = url.strip()
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")] + "/models"
    if "/chat/completions" in base:
        return base.split("/chat/completions", 1)[0] + "/models"
    return base.rstrip("/") + "/models"


def check_ai_endpoint_health(name, ep, timeout=6):
    """Ping a named AI endpoint without spending tokens.

    Performs a GET on the endpoint's ``/models`` route. Any HTTP response means
    the server is reachable. Returns a status dict:
      - state ``online``   — 200 OK (reachable + key accepted)
      - state ``auth``     — 401/403 (reachable, but key/permission issue)
      - state ``reachable``— other HTTP status (server up, odd response)
      - state ``offline``  — connection refused / timeout / DNS error
      - state ``unconfigured`` — no URL configured
    """
    murl = _endpoint_models_url(ep) if isinstance(ep, dict) else ""
    if not murl:
        return {"ok": False, "state": "unconfigured", "status": None,
                "latency_ms": None, "detail": "No URL configured", "ts": time.time()}
    headers = {}
    api_key = (ep.get("api_key") or "") if isinstance(ep, dict) else ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t0 = time.time()
    try:
        r = requests.get(murl, headers=headers, timeout=timeout)
        latency = int((time.time() - t0) * 1000)
        code = r.status_code
        if code == 200:
            state, ok = "online", True
        elif code in (401, 403):
            state, ok = "auth", False
        else:
            state, ok = "reachable", True
        return {"ok": ok, "state": state, "status": code,
                "latency_ms": latency, "detail": f"HTTP {code}", "ts": time.time()}
    except requests.exceptions.Timeout:
        return {"ok": False, "state": "offline", "status": None,
                "latency_ms": int((time.time() - t0) * 1000),
                "detail": "Timeout", "ts": time.time()}
    except Exception as e:
        return {"ok": False, "state": "offline", "status": None,
                "latency_ms": int((time.time() - t0) * 1000),
                "detail": str(e)[:120], "ts": time.time()}


def refresh_ai_endpoint_health(names=None):
    """Check the given endpoints (or all) and update the shared health cache."""
    src = AI_ENDPOINTS if isinstance(AI_ENDPOINTS, dict) else {}
    targets = names if names is not None else list(src.keys())
    results = {}
    for nm in targets:
        ep = src.get(nm)
        if not isinstance(ep, dict):
            continue
        results[nm] = check_ai_endpoint_health(nm, ep)
    with AI_ENDPOINT_HEALTH_LOCK:
        # Drop stale entries for endpoints that no longer exist.
        for stale in [k for k in AI_ENDPOINT_HEALTH if k not in src]:
            AI_ENDPOINT_HEALTH.pop(stale, None)
        AI_ENDPOINT_HEALTH.update(results)
    return results


def ai_endpoint_heartbeat_loop():
    """Background heartbeat: periodically refresh AI-endpoint health (no tokens)."""
    # Small initial delay so startup isn't slowed by network checks.
    time.sleep(8)
    while True:
        try:
            if isinstance(AI_ENDPOINTS, dict) and AI_ENDPOINTS:
                refresh_ai_endpoint_health()
        except Exception as e:
            dprint(f"AI endpoint heartbeat error: {e}")
        time.sleep(max(15, AI_ENDPOINT_HEARTBEAT_SEC))


def _ext_ai_response(ext, prompt, sender_id=None):
    """Ask an extension AI provider, passing the sender only to providers that
    take it. Older extension files (a bind-mounted extensions folder) and
    third-party providers accept just the prompt."""
    fn = ext.get_ai_response
    if sender_id is not None and "sender_id" in inspect.signature(fn).parameters:
        return fn(prompt, sender_id=sender_id)
    return fn(prompt)


# -----------------------------
# Web tools (web_search tool calling)
# -----------------------------
# Two separate switches keep the blast radius small:
#   web_tools.enabled            — the operator opts this installation in
#   allow_tools on one call      — the caller opts that one request in
# So an enabled installation still answers every existing caller (MCP, Telegram,
# MeshCore, channel agents) with the plain one-shot request until a caller
# explicitly asks for tools.
web_tools = None
WEB_TOOLS_STATUS = "disabled"
_web_jobs = None
_web_worker = None
# The queue _web_worker is consuming. A worker retires when this stops being the
# active queue, and admission needs it to tell a live consumer from a live worker
# that is on its way out.
_web_worker_queue = None
_web_pool_lock = threading.Lock()
# endpoint key -> the state dict of the job holding that slot. A dict rather than
# a set so a stale slot can be recognised: state["phase"] is still "queued" and
# state["worker"] is dead for a job that no live worker will ever reach.
_web_endpoint_busy = {}


@dataclass(frozen=True)
class _MessageCtx:
    """Everything about the message that triggered this AI request.

    Passed explicitly down the call chain rather than kept in thread-local state.
    Thread-local state cannot do this job: the Meshtastic receive callback runs
    inline on one thread for every message, so a context set for one DM stays
    readable by the next unrelated call on that same thread (an MCP query, a
    Telegram command, a slash command that reaches the model before any gate). A
    context-free caller would then inherit the previous sender's private
    conversation and, here, that caller's right to trigger a web search.

    It is frozen and captured at submit time because a searched answer is
    delivered later, from a worker thread: the reply must go where the asking
    message came from, including after a radio reconnect replaced the interface
    object under it.
    """

    network: str = "meshtastic"
    sender_id: str = None
    is_direct: bool = None
    channel_idx: int = None
    reply_to_ts: int = None
    reply_target: dict = None
    send_gen: int = None


def _reply_target_for(network, sender_id, is_direct, channel_idx):
    """The MeshCore reply handle dispatch_response() expects, built at ask time."""
    if network not in ("meshcore", "both") or not isinstance(sender_id, str):
        return None
    if is_direct and sender_id.startswith("!mc-"):
        return {"kind": "dm", "key": sender_id.replace("!mc-", "")}
    if not is_direct:
        return {"kind": "channel", "channel": int(channel_idx or 0)}
    return None


def _deliver_ai_reply(ctx, text):
    """Send one AI answer the same way route_and_respond would, from any thread.

    Takes the captured context, not live globals, so a late answer cannot land on
    a channel that was not asked about or on an interface that no longer exists.
    """
    if not text:
        return
    network, sender_id = ctx.network, ctx.sender_id
    is_direct, channel_idx = ctx.is_direct, ctx.channel_idx
    if (network in ("meshtastic", "both")
            and ctx.send_gen != mesh_interface_send_gen):
        print("⚠️ Dropping a queued AI reply: the Meshtastic radio reconnected "
              "while the request was running.")
        network = "meshcore" if network == "both" else None
        if network is None:
            return
    try:
        if network == "meshtastic":
            info_print("[Info] Wait 10s before responding to reduce collisions.")
            time.sleep(10)
        ai_out = add_ai_prefix(text)
        log_message(AI_NODE_NAME, ai_out, reply_to=ctx.reply_to_ts, network=network)
        if (network == "meshtastic" and ENABLE_DISCORD and DISCORD_SEND_AI
                and DISCORD_INBOUND_CHANNEL_INDEX is not None
                and channel_idx == DISCORD_INBOUND_CHANNEL_INDEX):
            send_discord_message(f"🤖 **{AI_NODE_NAME}**: {ai_out}")
        if extension_loader:
            try:
                extension_loader.broadcast_message(ai_out, {
                    "is_ai_response": True,
                    "channel_idx": channel_idx,
                    "sender_id": sender_id,
                    "is_direct": is_direct,
                    "network": network,
                })
            except Exception as e:
                dprint(f"Extension send_message error: {e}")
        dispatch_response(network, ai_out, is_direct, sender_id, channel_idx, ctx.reply_target)
    except Exception as e:
        print(f"⚠️ Web tools reply failed: {e}")


# Sent once, to the asking message only, while a search is still running. The
# wording is a constant rather than a config string: it is raw radio traffic, it
# has to stay short enough to fit one 200-byte packet beside its marker, and a
# configurable version invites a per-install tuning debate nobody asked for. It is
# deliberately not model output, so a sender can tell "working" from "answered".
WEB_TOOLS_PROGRESS_TEXT = "One moment, looking that up."


def _send_search_notice(ctx):
    """Tell the asking radio that a searched answer is on its way.

    Exists because a searched turn costs a model call, a search and a second model
    call, and the sender sees nothing at all during that time. Silence is also what
    a dropped, refused or rate-limited message looks like, so a long wait on its own
    teaches the operator that the bot is unreliable, which is worse than saying
    nothing about it. Sent once per request, on the captured context, and never on
    the receive thread: the whole turn already runs on the web worker.

    No anti-collision sleep here, unlike a real answer. The notice is one short
    packet and the answer that follows it is delayed by the usual 10s, so the pair
    is already spaced.
    """
    if ctx is None:
        return
    network, sender_id = ctx.network, ctx.sender_id
    is_direct, channel_idx = ctx.is_direct, ctx.channel_idx
    if (network in ("meshtastic", "both")
            and ctx.send_gen != mesh_interface_send_gen):
        print("[Warning] Dropping a search progress notice: the Meshtastic radio "
              "reconnected while the request was running.")
        network = "meshcore" if network == "both" else None
        if network is None:
            return
    try:
        ai_out = add_ai_prefix(WEB_TOOLS_PROGRESS_TEXT)
        log_message(AI_NODE_NAME, ai_out, reply_to=ctx.reply_to_ts, network=network)
        dispatch_response(network, ai_out, is_direct, sender_id, channel_idx,
                          ctx.reply_target)
    except Exception as e:
        print(f"⚠️ Search progress notice failed: {e}")


def _search_progress_callback(ctx):
    """The on_progress hook for one turn, or None when there is nothing to tell.

    The switch is read here rather than inside web_tools: that module owns the turn
    budget and must not grow another opinion about radio policy, and a caller with no
    captured context (MCP, Telegram, WebUI) has no message to answer, so it gets no
    notice whatever the config says.
    """
    if ctx is None or not _web_tools_config_flag("progress_notice", True):
        return None
    return lambda: _send_search_notice(ctx)


# Bad booleans are reported, but reported once per spelling. The scope flags are
# consulted for every message that reaches the AI path, so an unbounded warning
# here turns one typo in config.json into a line of log per radio message, which
# buries the rest of the log on an install that forwards it. The set is bounded:
# eight distinct bad spellings per name is enough to make the mistake obvious, and
# a name cannot accumulate more warnings than that no matter how long the process
# runs or how creative the config gets.
_WEB_TOOLS_FLAG_WARNED = {}
_WEB_TOOLS_FLAG_WARN_LIMIT = 8
# The decide-and-record step below has to be one step. The flags are read from the
# radio threads and from the worker, so two messages carrying the same bad spelling
# can otherwise both see an empty set and both warn, which is the per-message spam
# this dedup exists to prevent. The lock is only around the bookkeeping; the print
# stays outside it.
_WEB_TOOLS_FLAG_WARN_LOCK = threading.Lock()


def _web_tools_config_flag(name, default):
    """Read a web_tools boolean strictly.

    A string in JSON is not a boolean, and bool("false") is True: an operator who
    writes "allow_channels": "false" means off and must get off. Anything that is
    not a real bool falls back to the documented default with a warning, so the
    mistake is visible instead of silently widening who can trigger a search. The
    fallback is applied on every call; only the warning is deduplicated, once per
    bad spelling and under a lock, so a misconfigured scope flag cannot fill the log
    once per message and two threads reading the same spelling cannot both warn.
    """
    value = WEB_TOOLS_CONFIG.get(name, default)
    if isinstance(value, bool):
        return value
    key = repr(value)
    with _WEB_TOOLS_FLAG_WARN_LOCK:
        seen = _WEB_TOOLS_FLAG_WARNED.setdefault(name, set())
        warn = key not in seen and len(seen) < _WEB_TOOLS_FLAG_WARN_LIMIT
        if warn:
            seen.add(key)
    if warn:
        print(f"⚠️ web_tools.{name} must be true or false; using {default}.")
    return default


def _setup_web_tools():
    """Build the WebTools object from config. Safe to call after the globals exist."""
    global web_tools, WEB_TOOLS_STATUS
    cfg = WEB_TOOLS_CONFIG if isinstance(WEB_TOOLS_CONFIG, dict) else {}
    # Read strictly, so a quoted "false" from a hand-edited config means off.
    # This is the gate that decides whether the feature exists at all, so the
    # warning belongs here and fires once, on this boot.
    if not _web_tools_config_flag("enabled", False):
        web_tools = None
        WEB_TOOLS_STATUS = "disabled"
        return None
    if not WEB_TOOLS_AVAILABLE:
        WEB_TOOLS_STATUS = "missing dependency"
        print("⚠️ web_tools.enabled is true but web_tools.py is not importable.")
        return None
    try:
        import ddgs  # noqa: F401  (checked once, loudly, instead of failing per message)
    except ImportError:
        WEB_TOOLS_STATUS = "missing dependency"
        print("⚠️ web_tools.enabled is true but the ddgs package is not installed. "
              "Install it (see requirements.txt) or set web_tools.enabled to false.")
        return None
    try:
        kwargs = {k: v for k, v in cfg.items() if k in WebToolsConfig.__dataclass_fields__}
        kwargs["enabled"] = True
        # The plain sender always runs the model text through
        # sanitize_model_output() and truncates to MAX_RESPONSE_LENGTH. Passing
        # the same sanitizer keeps a searched answer shaped like every other
        # answer instead of putting raw model output on the air.
        web_tools = WebTools(WebToolsConfig(**kwargs), sanitize=sanitize_model_output)
    except (TypeError, ValueError, OverflowError) as e:
        # Anything the config can make this raise is a config problem, and the
        # answer is the same: say what was wrong, leave the feature off, and let the
        # rest of the application start. A number this file cannot represent should
        # not be able to stop the radio from connecting.
        WEB_TOOLS_STATUS = "invalid config"
        print(f"⚠️ Ignoring web_tools config: {e}")
        return None
    WEB_TOOLS_STATUS = "ready"
    info_print(f"[Info] Web tools enabled: search only, backend {web_tools.config.backend}, "
               f"{web_tools.config.max_tool_calls} calls per request.")
    return web_tools


if WEB_TOOLS_CONFIG:
    _validate_web_tools_settings(WEB_TOOLS_CONFIG)
# Built at import time, before any radio connects, so an unusable config is
# reported once at startup instead of on the first DM that needs it.
_setup_web_tools()


def _web_tools_endpoint_supports(endpoint, provider, allow_tools, ctx):
    """Return (base_url, api_key, model, timeout) when this route can do tool calls.

    Only routes that go through the OpenAI-compatible chat/completions helper are
    eligible; Ollama, Claude, Gemini and extension providers are left exactly as
    they are. An endpoint must also be named in web_tools.endpoints (or be the
    globally selected provider) so enabling web search cannot silently re-point
    traffic at a different backend.
    """
    if not allow_tools or web_tools is None or not web_tools.config.enabled:
        return None
    if not _web_tools_scope_allows(ctx):
        return None
    cfg = WEB_TOOLS_CONFIG if isinstance(WEB_TOOLS_CONFIG, dict) else {}
    named = cfg.get("endpoints", [])
    named = [str(x).strip().lower() for x in named] if isinstance(named, list) else []
    if endpoint:
        if endpoint.lower() not in named:
            return None
        # send_to_named_endpoint() drives every named endpoint through the same
        # chat/completions builder whatever its "type" says (the type only picks
        # a default URL), so tool support follows the code path, not the label.
        return _named_endpoint_route(endpoint)
    prov = (provider or AI_PROVIDER or "").lower()
    if prov not in _WEB_TOOLS_PROVIDER_FAMILIES:
        return None
    if named:
        return None  # an endpoint list means: only those named endpoints
    if prov == "openai_compatible":
        if not OPENAI_COMPAT_URL:
            return None
        return (OPENAI_COMPAT_URL, OPENAI_COMPAT_API_KEY, OPENAI_COMPAT_MODEL, OPENAI_COMPAT_TIMEOUT)
    return _WEB_TOOLS_PROVIDER_ROUTES[prov]() if prov in _WEB_TOOLS_PROVIDER_ROUTES else None


def _web_tools_scope_allows(ctx):
    """Web search answers DMs by default; channels are a separate opt-in.

    A channel reply is heard by everyone on it, so a search a single user asked
    for should not be turned on by an unrelated operator default. Meshtastic
    channel 0 (LongFast) stays out even when channels are enabled, matching the
    existing AI_RESPOND_ON_LONGFAST gate; MeshCore channel 0 is its own "Public"
    channel and follows the ordinary channel rule, as everywhere else in the
    router. A caller with no message context at all (MCP, Telegram, WebUI) gets
    no tools, which is also the safe answer.
    """
    if ctx is None:
        return False
    sender = ctx.sender_id
    if not isinstance(sender, str) or not sender or sender == "Unknown":
        return False
    if ctx.is_direct:
        return _web_tools_config_flag("allow_dms", True)
    if not _web_tools_config_flag("allow_channels", False):
        return False
    return not (ctx.network == "meshtastic" and ctx.channel_idx == 0)


def _complete_with_web_tools(prompt, route, provider_label, timeout,
                             allow_tools, network, sender_id, usage_out=None,
                             progress=None):
    # network/sender_id are here for the admission counters only; the routing
    # decision was already made from the immutable _MessageCtx by the caller.
    """Send this request through web_tools.complete().

    web_tools.complete() passes a no-tools payload straight to post(), so with
    tools not requested this is the same single POST, the same parsing and the
    same text-or-None contract as the plain sender.
    """
    base_url, api_key, model, route_timeout = route
    if not api_key:
        # The plain sender refuses without a key; a tool round must not be the
        # path that skips that guard and sends an unauthenticated POST.
        print(f"⚠️ No {provider_label} API key provided.")
        return None
    eff_timeout = timeout if timeout else route_timeout
    payload = _ai_request_payload(model, [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ])
    url, headers = _ai_base_url(base_url), _ai_headers(api_key)

    def post(_payload, *, timeout=None):
        # complete() hands in the budget left for this POST: the request deadline
        # minus whatever the turn has already used, never more than the endpoint's
        # own timeout. It has to be the number that reaches the socket. Taking the
        # endpoint timeout here instead would let one round of a search turn hold a
        # connection open for the full provider limit after the deadline had passed,
        # so web_tools.deadline_seconds would bound only the gaps between calls,
        # which is not what the setting says it does.
        eff = eff_timeout if timeout is None else min(float(timeout), float(eff_timeout))
        # Redirects are refused here (the plain sender keeps its existing behaviour).
        # A redirect can move this POST to a different destination, and requests then
        # decides what survives the move: the bearer is kept on a same-origin redirect
        # and dropped when the host changes, while a 307/308 re-sends the request body
        # either way. Whichever way that falls out, the completion the loop would parse
        # comes from somewhere the operator did not configure, and a search round is
        # already handling untrusted text. See the _ai_post docstring for the measured
        # behaviour.
        return _ai_post(url, headers, _payload, eff, provider_label,
                        allow_redirects=False)

    return web_tools.complete(payload, post, timeout=eff_timeout,
                              allow_tools=allow_tools, network=network,
                              sender_id=sender_id, usage=usage_out,
                              on_progress=progress)


def _web_queue_maxsize():
    """Queue depth from config, clamped, and never zero.

    A written zero is not "no room": Queue(maxsize=0) is unbounded, so taking the
    written value at face value would leave the queue with no bound at all rather
    than no capacity. The clamp floor is one queued job plus the one in flight.
    """
    cfg = WEB_TOOLS_CONFIG if isinstance(WEB_TOOLS_CONFIG, dict) else {}
    return _effective_int_setting(cfg, "max_queue")


def _web_queue():
    """Create the job queue on first use, under the pool lock.

    Two inbound DMs can arrive on different threads (MeshCore starts one worker
    per message), so the check-and-create has to be atomic or two unbounded
    queues can be built and each admit its own flood.
    """
    global _web_jobs
    with _web_pool_lock:
        if _web_jobs is None:
            _web_jobs = queue.Queue(maxsize=_web_queue_maxsize())
        return _web_jobs


def _start_web_worker_locked(jobs):
    """Spawn the worker. The caller must already hold _web_pool_lock.

    The liveness check and the spawn are one critical section, so two inbound
    messages arriving at the same moment cannot both decide "no live worker" and
    each start a thread, which leaves an orphan consumer on the same queue.
    Thread.start() returns as soon as the thread is spawned, so the lock is held
    only for the spawn, and the queue is handed to the new thread as an argument
    so it never needs the lock to begin working.
    """
    global _web_worker, _web_worker_queue
    worker = _web_worker
    # A retiring worker stays alive for up to one poll interval after the pool
    # swaps queues, so liveness alone is not "somebody will run this job": the
    # worker also has to be the one consuming this queue. Returning a retiring
    # consumer would let admission put a job on a queue nobody reads and still
    # report a live worker.
    if worker is not None and worker.is_alive() and _web_worker_queue is jobs:
        return worker
    candidate = threading.Thread(target=_web_worker_loop, args=(jobs,),
                                 name="web-tools-worker", daemon=True)
    try:
        candidate.start()
    except (RuntimeError, OSError) as e:
        print(f"⚠️ Could not start the web search worker: {e}")
        if _web_worker is not None and _web_worker.is_alive() and _web_worker_queue is jobs:
            return _web_worker
        return None
    _web_worker = candidate
    _web_worker_queue = jobs
    return candidate


def _ensure_web_worker():
    """Return the live worker thread, starting one when needed.

    Admission normally goes through _submit_web_job, which owns the endpoint slot
    as well as the worker. This is the worker half on its own: it exists so a
    caller that only needs a consumer (and the tests that pin single-worker
    behaviour under concurrent admission) can ask for one without taking a slot.
    A failed start (a thread limit on a small box) leaves the next call able to
    try again, a worker that died is replaced, and a worker still attached to a
    superseded queue is replaced too rather than counted as this queue's consumer.

    Returns the thread that is now live, or None when no worker is available.
    Callers must not accept work when they get None.
    """
    jobs = _web_queue()
    with _web_pool_lock:
        return _start_web_worker_locked(jobs)


def _web_worker_loop(jobs):
    # The queue is handed in rather than looked up, so the new thread never needs
    # the pool lock just to start working, and it can never consume from a
    # different queue object than the one admission is using.
    #
    # A worker retires when its queue is no longer the active one. Without that
    # rule, every reassignment of the queue leaves a daemon blocked in get()
    # forever: harmless on its own, but it means the pool can end up with several
    # live consumers while the bookkeeping believes there is one, and a caller
    # waiting for "no live worker" can never be told the truth.
    while _web_jobs is jobs:
        try:
            # A timed get is what makes the retirement check reachable: a blocking
            # get() would park an obsolete worker here forever, and the pool would
            # report a live worker that will never take another job.
            job = jobs.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            job()
        except Exception as e:
            print(f"⚠️ Web tools job failed: {e}")
        finally:
            jobs.task_done()


def _submit_web_job(job, endpoint_key, network, sender_id, reply):
    """Queue a web-enabled request, then answer on a worker, not on radio ingress.

    A search round can take a couple of model calls plus a search; the Meshtastic
    receive callback runs inline, so blocking it there stalls all inbound
    messages. One in-flight job per endpoint and a bounded queue keep the cost
    visible instead of letting a flood of DMs fan out.

    Admission is one critical section: the endpoint busy check, the worker spawn
    and the enqueue all happen under the same lock, so a job is never accepted
    unless a live worker exists to run it, and two arrivals cannot both take the
    one in-flight slot. The spawn helper assumes the caller already holds the
    lock and never takes it again, which is what lets it share the section; the
    lock itself is a plain Lock, so anything called from here must not re-acquire
    it. The worker is asked for first: refusing on queue depth before checking
    whether anything can run is what previously kept the feature dead after a
    series of failed starts.
    """
    jobs = _web_queue()
    if jobs is None:
        return "Web search is unavailable right now."

    # A job is never put on the queue unless a live worker on that queue was
    # already found, and it is never taken back afterwards. "Cancel it later" is not
    # a guarantee: a worker parked in get() takes the entry the moment it lands,
    # and it is already past its cancellation check before any later code can set
    # the flag, so the refused job would still call the search engine and still
    # reply, on top of the apology already sent. Refusing before the enqueue has no
    # such window, and nothing has to be unpicked: the queue keeps exactly the jobs
    # that were accepted.
    #
    # state["phase"] says what is actually true about the job, because a job that
    # is waiting its turn and a job whose worker died look identical from the
    # queue: both are entries nobody has run. Collapsing the two into a boolean
    # made the reclaim rule below free a slot that was legitimately held, so two
    # searches for one endpoint could run at once.
    #
    # The transition into "running" is taken under the same lock as that reclaim
    # rule, which is what makes the two mutually exclusive. An arrival that frees a
    # slot because its recorded worker is gone and a replacement consumer that is
    # about to start the job it left behind are the same decision, and both of them
    # make it in this critical section.
    state = {"cancel": False, "phase": "pending", "worker": None}

    def wrapper():
        with _web_pool_lock:
            # The decision to run is taken here, inside the same lock that
            # admission uses when it hands this endpoint to somebody else. A job
            # can be withdrawn between leaving the queue and starting: the entry sat
            # behind a worker that died, a replacement consumer took it, and a new
            # arrival for the same endpoint found the recorded worker gone and
            # reclaimed the slot. Checking the flag outside the critical section left
            # a window between that check and marking the job running, and a job
            # withdrawn inside the window still issued its search and still replied,
            # after the apology already sent to the user. Under the lock the
            # decision is final in both directions: either this job still owns the
            # slot, in which case no arrival can take it away behind its back, or it
            # was withdrawn and the search is never issued.
            if state["cancel"] or _web_endpoint_busy.get(endpoint_key) is not state:
                return
            state["phase"] = "running"
            # Record who is actually running it. The reclaim rule only ever looks
            # at a "queued" entry, so this is for honesty rather than control flow:
            # a slot that says running should name the thread that is running.
            state["worker"] = threading.current_thread()
        try:
            reply(job())
        except Exception as e:
            print(f"⚠️ Web tools request failed: {e}")
        finally:
            with _web_pool_lock:
                if _web_endpoint_busy.get(endpoint_key) is state:
                    _web_endpoint_busy.pop(endpoint_key, None)

    with _web_pool_lock:
        held = _web_endpoint_busy.get(endpoint_key)
        if (held is not None and held["phase"] == "queued"
                and not (held["worker"] is not None and held["worker"].is_alive())):
            # Nobody will ever run that job: it never left the queue and the
            # worker that was going to run it is gone. Free the slot rather than
            # leaving the endpoint locked for the rest of the run.
            _web_endpoint_busy.pop(endpoint_key, None)
            held["cancel"] = True
        if _web_endpoint_busy.get(endpoint_key) is not None:
            return "Web search is already running for this endpoint; try again in a moment."
        # Ask for a worker before looking at the backlog. A queue that is full of
        # withdrawn entries from an earlier failed start is not "busy": nothing is
        # running, and refusing on the queue depth alone would keep the feature
        # dead until a restart even after thread creation starts working again.
        # A live worker drains those inert entries within its poll interval, so a
        # genuinely full queue is a short-lived condition worth reporting as one.
        worker = _start_web_worker_locked(jobs)
        if worker is None:
            return "Web search is unavailable right now."
        if not worker.is_alive():
            # A worker that is already gone when we look at it cannot reach a job
            # enqueued after that, so refuse here rather than enqueue and cancel:
            # nothing enters the queue, and no apology is followed by an answer.
            return "Web search is unavailable right now."
        try:
            jobs.put_nowait(wrapper)
        except queue.Full:
            return "Web search is unavailable right now; try again in a moment."
        # The slot is taken in the same locked section as the enqueue, so two
        # arrivals cannot both be accepted for one endpoint, and the worker that
        # owns it is recorded, which is what lets a later arrival tell a job
        # waiting its turn from a job whose worker died before it dequeued.
        state["phase"] = "queued"
        state["worker"] = worker
        _web_endpoint_busy[endpoint_key] = state
    return None

# get_ai_response returns this when it has queued the answer itself (see
# _submit_web_job): the caller must not try to reply again.
#
# A job is refused before it is enqueued, so a refused request never enters the
# queue and never needs unpicking. The entries that can sit in the queue are the
# accepted ones, bounded by max_queue, and admission asks for a live worker on the
# active queue before the backlog is consulted, so a queue left full by a worker
# that died mid-poll is drained by its replacement instead of wedging the feature
# shut.
WEB_TOOLS_ASYNC = object()


def _ai_for_message(prompt, sender_id, network, allow_tools=False, ctx=None):
    """Answer a chat message from a radio user.

    Unlike the other get_ai_response callers this one knows the asking node, so
    it is the only place web_search is offered by default, and the only one that
    has to leave the receive thread: a searched answer can take two model calls
    plus a search, and the Meshtastic pubsub callback runs inline.
    """
    if not allow_tools:
        return get_ai_response(prompt, sender_id=sender_id, network=network, ctx=ctx)
    route = _web_tools_endpoint_supports(None, None, True, ctx)
    if route is None:
        return get_ai_response(prompt, sender_id=sender_id, network=network, ctx=ctx)

    def job():
        return _complete_with_web_tools(prompt, route, (AI_PROVIDER or "ai"), None,
                                        True, network, sender_id,
                                        progress=_search_progress_callback(ctx))

    def reply(text):
        _deliver_ai_reply(ctx, text or "🤖 [No AI response]")

    busy = _submit_web_job(job, route[0], network, sender_id, reply)
    if busy:
        return busy
    return WEB_TOOLS_ASYNC


def _ai_for_channel_agent(prompt, sender_id, ctx, provider=None, endpoint=None):
    """Answer a channel-agent request, off the receive thread when it searches.

    A searched answer needs two model calls plus a search. The only way an
    eligible endpoint is reached is through the bounded worker, so no radio
    inbound path can block on it and every search passes the same busy and
    admission checks.
    """
    route = _web_tools_endpoint_supports(endpoint, provider, ctx is not None, ctx)
    if route is None:
        return get_ai_response(prompt, provider=provider, endpoint=endpoint,
                               sender_id=sender_id, ctx=ctx)

    def job():
        return _complete_with_web_tools(prompt, route, endpoint or provider or (AI_PROVIDER or "ai"),
                                        None, True, ctx.network, sender_id,
                                        progress=_search_progress_callback(ctx))

    def reply(answer):
        _deliver_ai_reply(ctx, answer or "🤖 [No AI response]")

    busy = _submit_web_job(job, route[0], ctx.network, sender_id, reply)
    if busy:
        return busy
    return WEB_TOOLS_ASYNC


def get_ai_response(prompt, provider=None, endpoint=None, sender_id=None,
                    allow_tools=False, network=None, timeout=None, ctx=None):
    """Get an AI response. ``provider`` overrides the global AI_PROVIDER so a
    channel agent can pin a specific provider (e.g. hermes) per channel.
    ``endpoint`` routes to a user-defined named AI endpoint instead (v0.7.3.1).
    ``sender_id`` (the asking mesh node, when known) lets a stateful provider
    such as Home Assistant keep one conversation per sender (#61).
    ``allow_tools`` opts this one request in to web_search tool calling; it only
    takes effect when the operator has also turned on web_tools.enabled and the
    resolved endpoint is listed as eligible (see web_tools.endpoints).
    ``ctx`` is the immutable _MessageCtx for the message that triggered the call.
    Tool calling requires it: a caller that cannot say which message, sender and
    scope it is answering gets no tools, so MCP, Telegram and WebUI entry points
    keep the plain one-shot request whatever the routing happened to look like
    earlier on the same thread."""
    route = _web_tools_endpoint_supports(endpoint, provider, allow_tools, ctx)
    if route is not None and allow_tools:
        return _complete_with_web_tools(prompt, route,
                                        endpoint or (provider or AI_PROVIDER or "ai"),
                                        timeout, True, network, sender_id,
                                        progress=_search_progress_callback(ctx))
    if endpoint:
        return send_to_named_endpoint(endpoint, prompt)
    prov = (provider or AI_PROVIDER or "").lower()
    if prov == "lmstudio":
        return send_to_lmstudio(prompt)
    elif prov == "openai":
        return send_to_openai(prompt)
    elif prov == "ollama":
        return send_to_ollama(prompt)
    elif prov == "claude":
        return send_to_claude(prompt)
    elif prov == "gemini":
        return send_to_gemini(prompt)
    elif prov == "grok":
        return send_to_grok(prompt)
    elif prov == "openrouter":
        return send_to_openrouter(prompt)
    elif prov == "groq":
        return send_to_groq(prompt)
    elif prov == "deepseek":
        return send_to_deepseek(prompt)
    elif prov == "mistral":
        return send_to_mistral(prompt)
    elif prov == "openai_compatible":
        return send_to_openai_compatible(prompt)
    elif prov == "home_assistant":
        # Delegate to the Home Assistant extension if loaded, else fall back to built-in
        if extension_loader:
            ha_ext = extension_loader.get_ai_provider("home_assistant")
            if ha_ext:
                return _ext_ai_response(ha_ext, prompt, sender_id)
        return send_to_home_assistant(prompt)
    else:
        # Extension-supplied AI providers (e.g. the bundled Hermes extension)
        # register via ``ai_provider_name``; route to them generically.
        if extension_loader:
            ext = extension_loader.get_ai_provider(prov)
            if ext:
                return _ext_ai_response(ext, prompt, sender_id)
        print(f"⚠️ Unknown AI provider: {prov}")
        return None

def send_discord_message(content):
    if not (ENABLE_DISCORD and DISCORD_WEBHOOK_URL):
        return
    try:
        # Timeout is essential: this runs synchronously on the Meshtastic pubsub
        # receive thread, so a hung Discord endpoint would stall all inbound
        # message processing indefinitely.
        requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=10)
    except Exception as e:
        print(f"⚠️ Discord webhook error: {e}")

# -----------------------------
# Revised Emergency Notification Function
# -----------------------------
def send_emergency_notification(node_id, user_msg, lat=None, lon=None, position_time=None):
    info_print("[Info] Sending emergency notification...")

    sn = get_node_shortname(node_id)
    fullname = get_node_fullname(node_id)
    full_msg = f"EMERGENCY from {sn} ({fullname}) [Node {node_id}]:\n"
    if lat is not None and lon is not None:
        maps_url = f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
        full_msg += f" - Location: {maps_url}\n"
    if position_time:
        full_msg += f" - Last GPS time: {position_time}\n"
    if user_msg:
        full_msg += f" - Message: {user_msg}\n"
    
    # Attempt to send SMS via Twilio if configured.
    try:
        if ENABLE_TWILIO and TWILIO_SID and TWILIO_AUTH_TOKEN and ALERT_PHONE_NUMBER and TWILIO_FROM_NUMBER:
            client = Client(TWILIO_SID, TWILIO_AUTH_TOKEN)
            client.messages.create(
                body=full_msg,
                from_=TWILIO_FROM_NUMBER,
                to=ALERT_PHONE_NUMBER
            )
            print("✅ Emergency SMS sent via Twilio.")
        else:
            print("Twilio not properly configured for SMS.")
    except Exception as e:
        print(f"⚠️ Twilio error: {e}")

    # Attempt to send email via SMTP if configured.
    try:
        if ENABLE_SMTP and SMTP_HOST and SMTP_USER and SMTP_PASS and ALERT_EMAIL_TO:
            if isinstance(ALERT_EMAIL_TO, list):
                email_to = ", ".join(ALERT_EMAIL_TO)
            else:
                email_to = ALERT_EMAIL_TO
            msg = MIMEText(full_msg)
            msg["Subject"] = f"EMERGENCY ALERT from {sn} ({fullname}) [Node {node_id}]"
            msg["From"] = SMTP_USER
            msg["To"] = email_to
            if SMTP_PORT == 465:
                s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT)
            else:
                s = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
                s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, email_to, msg.as_string())
            s.quit()
            print("✅ Emergency email sent via SMTP.")
        else:
            print("SMTP not properly configured for email alerts.")
    except Exception as e:
        print(f"⚠️ SMTP error: {e}")

    # Attempt to post emergency alert to Discord if enabled.
    try:
        if DISCORD_SEND_EMERGENCY and ENABLE_DISCORD and DISCORD_WEBHOOK_URL:
            requests.post(DISCORD_WEBHOOK_URL, json={"content": full_msg})
            print("✅ Emergency alert posted to Discord.")
        else:
            print("Discord emergency notifications disabled or not configured.")
    except Exception as e:
        print(f"⚠️ Discord webhook error: {e}")

    # Broadcast emergency to all loaded extensions
    if extension_loader:
        gps = None
        if lat is not None and lon is not None:
            gps = {"lat": lat, "lon": lon, "time": str(position_time) if position_time else None}
        try:
            extension_loader.broadcast_emergency(full_msg, gps)
        except Exception as e:
            print(f"⚠️ Extension emergency broadcast error: {e}")

# -----------------------------
# Helper: Validate/Strip PIN (for Home Assistant)
# -----------------------------
def pin_is_valid(text):
    pin = HOME_ASSISTANT_SECURE_PIN or ""
    if not pin:
        return False
    lower = text.lower()
    if "pin=" not in lower:
        return False
    idx = lower.find("pin=") + 4
    # Compare against the actual PIN length, not a hardcoded 4 chars — otherwise
    # any secure_pin whose length != 4 could never validate.
    candidate = lower[idx:idx + len(pin)]
    return (candidate == pin.lower())

def strip_pin(text):
    lower = text.lower()
    idx = lower.find("pin=")
    if idx == -1:
        return text
    # Remove "pin=" + the PIN itself (length-aware, not a hardcoded 8).
    end = idx + 4 + len(HOME_ASSISTANT_SECURE_PIN or "")
    return (text[:idx].strip() + " " + text[end:].strip()).strip()

def route_message_text(user_message, channel_idx):
    if HOME_ASSISTANT_ENABLED and channel_idx == HOME_ASSISTANT_CHANNEL_INDEX:
        info_print("[Info] Routing to Home Assistant channel.")
        if HOME_ASSISTANT_ENABLE_PIN:
            if not pin_is_valid(user_message):
                return "Security code missing/invalid. Format: 'PIN=XXXX your msg'"
            user_message = strip_pin(user_message)
        ha_response = send_to_home_assistant(user_message)
        return ha_response if ha_response else "🤖 [No response from Home Assistant]"
    else:
        info_print(f"[Info] Using default AI provider: {AI_PROVIDER}")
        resp = get_ai_response(user_message)
        return resp if resp else "🤖 [No AI response]"

# -----------------------------
# v0.7.0 — Channel Agents (assign a channel to an AI provider or extension)
# -----------------------------
def get_channel_agent(channel_idx):
    """Return the agent spec assigned to a channel, or None.

    Supports the generalized ``channel_agents`` config plus backward-compat with
    the legacy ``home_assistant_channel_index`` setting.
    """
    if channel_idx is None:
        return None
    spec = CHANNEL_AGENTS.get(str(channel_idx))
    if isinstance(spec, dict) and spec.get("enabled", True):
        return spec
    # Legacy Home Assistant channel mapping still works.
    if HOME_ASSISTANT_ENABLED and channel_idx == HOME_ASSISTANT_CHANNEL_INDEX:
        return {"agent": "ai", "provider": "home_assistant",
                "require_pin": HOME_ASSISTANT_ENABLE_PIN}
    return None


def route_channel_agent(text, channel_idx, sender_id, ctx=None):
    """Route plain-text traffic on an assigned channel to its agent.

    Returns the agent's response string, or None if there is no agent for this
    channel (so the caller can fall through to default behavior).
    """
    spec = get_channel_agent(channel_idx)
    if not spec:
        return None

    # Optional per-channel PIN gate (mirrors Home Assistant security).
    if spec.get("require_pin"):
        if not pin_is_valid(text):
            return "Security code missing/invalid. Format: 'PIN=XXXX your msg'"
        text = strip_pin(text)

    agent = (spec.get("agent") or "ai").lower()

    if agent == "ai":
        ep_name = spec.get("endpoint")
        if ep_name:
            info_print(f"[ChannelAgent] ch{channel_idx} → AI endpoint '{ep_name}'")
            resp = _ai_for_channel_agent(text, endpoint=ep_name, sender_id=sender_id, ctx=ctx)
        else:
            provider = spec.get("provider") or AI_PROVIDER
            info_print(f"[ChannelAgent] ch{channel_idx} → AI provider '{provider}'")
            resp = _ai_for_channel_agent(text, provider=provider, sender_id=sender_id, ctx=ctx)
        if resp is WEB_TOOLS_ASYNC:
            return resp
        return resp if resp else "🤖 [No response]"

    if agent == "extension":
        slug = spec.get("slug", "")
        if not (extension_loader and slug):
            return None
        ext = extension_loader.loaded.get(slug)
        if not ext:
            info_print(f"[ChannelAgent] extension '{slug}' not loaded for ch{channel_idx}")
            return None
        node_info = {
            "node_id": sender_id,
            "shortname": get_node_shortname(sender_id),
            "channel_idx": channel_idx,
        }
        info_print(f"[ChannelAgent] ch{channel_idx} → extension '{slug}'")
        # Preferred: a dedicated channel-watch handler.
        if hasattr(ext, "handle_channel_message"):
            try:
                resp = ext.handle_channel_message(text, node_info)
                if resp:
                    return resp
            except Exception as e:
                dprint(f"[ChannelAgent] {slug}.handle_channel_message error: {e}")
        # Next: extension acts as an AI provider (e.g. Home Assistant, OpenClaw).
        if hasattr(ext, "get_ai_response"):
            try:
                resp = _ext_ai_response(ext, text, sender_id)
                if resp:
                    return resp
            except Exception as e:
                dprint(f"[ChannelAgent] {slug}.get_ai_response error: {e}")
        # Fallback: run the extension's primary slash command with the text.
        cmd = spec.get("command")
        if cmd:
            try:
                resp = extension_loader.route_command(cmd, text, node_info)
                if resp:
                    return resp
            except Exception as e:
                dprint(f"[ChannelAgent] {slug} command route error: {e}")
        return None

    return None

# -----------------------------
# Revised Command Handler (Case-Insensitive)
# -----------------------------
def handle_command(cmd, full_text, sender_id, ctx=None):
  cmd = cmd.lower()
  dprint(f"handle_command => cmd='{cmd}', full_text='{full_text}', sender_id={sender_id}")
  # --- Extension command routing (runs before built-ins) ---
  if cmd == "/extensions":
    if extension_loader:
      return extension_loader.list_extensions()
    return "Extension system not initialised."
  if extension_loader:
    node_info = {"node_id": sender_id, "shortname": get_node_shortname(sender_id)}
    ext_args = full_text[len(cmd):].strip()
    ext_result = extension_loader.route_command(cmd, ext_args, node_info)
    if ext_result is not None:
      return ext_result
  # --- Built-in commands ---
  if cmd == ABOUT_COMMAND:
    return "MESH-API Off Grid Chat Bot - By: MR-TBOT.com"
  elif cmd in AI_COMMANDS:
    user_prompt = full_text[len(cmd):].strip()
    if AI_PROVIDER == "home_assistant" and HOME_ASSISTANT_ENABLE_PIN:
      if not pin_is_valid(user_prompt):
        return "Security code missing or invalid. Use 'PIN=XXXX'"
      user_prompt = strip_pin(user_prompt)
    # The command came from a radio user, so it goes through the same entry point
    # as plain DM chat: an eligible endpoint is answered on the bounded worker,
    # not on the receive thread. A search is two model calls plus a lookup, and
    # the Meshtastic callback runs inline, so answering this command inline would
    # stall inbound traffic including a following /emergency. Without ctx (MCP,
    # the dashboard, Telegram) there is no message to reply to, so this stays a
    # plain one-shot request on the caller's thread.
    if ctx is None:
      ai_answer = get_ai_response(user_prompt, sender_id=sender_id,
                                  network=(ctx.network if ctx else "meshtastic"))
      return ai_answer if ai_answer else "🤖 [No AI response]"
    resp = _ai_for_message(user_prompt, sender_id, ctx.network,
                           allow_tools=_web_tools_config_flag("enabled", False), ctx=ctx)
    if resp is WEB_TOOLS_ASYNC:
      return resp
    return resp if resp else "🤖 [No AI response]"
  elif cmd == WHEREAMI_COMMAND:
    lat, lon, tstamp = get_node_location(sender_id)
    sn = get_node_shortname(sender_id)
    if lat is None or lon is None:
      return f"🤖 Sorry {sn}, I have no GPS fix for your node."
    tstr = str(tstamp) if tstamp else "Unknown"
    return f"Node {sn} GPS: {lat}, {lon} (time: {tstr})"
  elif cmd in ["/emergency", "/911"]:
    lat, lon, tstamp = get_node_location(sender_id)
    user_msg = full_text[len(cmd):].strip()
    send_emergency_notification(sender_id, user_msg, lat, lon, tstamp)
    log_message(sender_id, f"EMERGENCY TRIGGERED: {full_text}", is_emergency=True)
    return "🚨 Emergency alert sent. Stay safe."
  elif cmd == "/ping":
    return "pong"
  elif cmd == "/pong":
    return "ping"
  elif cmd == "/test":
    sn = get_node_shortname(sender_id)
    return f"Hello {sn}! Received {LOCAL_LOCATION_STRING} by {AI_NODE_NAME}."
  elif cmd == HELP_COMMAND:
    # Show only suffixed commands to avoid collisions (except emergency/911)
    built_in = [
      ABOUT_COMMAND,
      WHEREAMI_COMMAND,
      "/emergency",
      "/911",
      "/ping",
      "/test",
      MOTD_COMMAND,
      "/extensions",
    ] + AI_COMMANDS + [SMS_COMMAND]
    custom_cmds = [c.get("command") for c in commands_config.get("commands", [])]
    ext_cmds = []
    if extension_loader:
      ext_cmds = [cmd for cmd, _ in extension_loader.list_extension_commands()]
    return "Commands:\n" + ", ".join(built_in + custom_cmds + ext_cmds)
  elif cmd == MOTD_COMMAND:
    return motd_content
  elif cmd == SMS_COMMAND:
    parts = full_text.split(" ", 2)
    if len(parts) < 3:
      return f"Invalid syntax. Use: {SMS_COMMAND} <phone_number> <message>"
    phone_number = parts[1]
    message_text = parts[2]
    try:
      client = Client(TWILIO_SID, TWILIO_AUTH_TOKEN)
      client.messages.create(
        body=message_text,
        from_=TWILIO_FROM_NUMBER,
        to=phone_number
      )
      print(f"✅ SMS sent to {phone_number}")
      return "SMS sent successfully."
    except Exception as e:
      print(f"⚠️ Failed to send SMS: {e}")
      return "Failed to send SMS."
  for c in commands_config.get("commands", []):
    if c.get("command").lower() == cmd:
      if "ai_prompt" in c:
        user_input = full_text[len(cmd):].strip()
        custom_text = c["ai_prompt"].replace("{user_input}", user_input)
        if AI_PROVIDER == "home_assistant" and HOME_ASSISTANT_ENABLE_PIN:
          if not pin_is_valid(custom_text):
            return "Security code missing or invalid."
          custom_text = strip_pin(custom_text)
        ans = get_ai_response(custom_text)
        return ans if ans else "🤖 [No AI response]"
      elif "response" in c:
        return c["response"]
      return "No configured response for this command."
  return None

# -----------------------------
# Commands inventory helpers (for /help, /commands page, and startup logs)
# -----------------------------
def get_available_commands_list():
  """Return a list of (command, description) for built-ins, AI, SMS, and custom commands."""
  desc = {}
  # Built-ins
  desc[ABOUT_COMMAND] = "About this bot"
  desc[WHEREAMI_COMMAND] = "Show your node's GPS coordinates (if available)"
  desc[MOTD_COMMAND] = "Show the Message of the Day"
  desc[HELP_COMMAND] = "List available commands"
  desc["/emergency"] = "Send an emergency alert (Twilio/Email/Discord if enabled)"
  desc["/911"] = "Alias for /emergency"
  desc["/ping"] = "Health check (returns 'pong')"
  desc["/test"] = "Test greeting"
  # AI
  for c in AI_COMMANDS:
    desc[c] = "Ask the AI (requires your unique dashed suffix)"
  # SMS
  desc[SMS_COMMAND] = "Send an SMS: /sms-XY <+15555555555> <message>"
  # Custom commands
  for c in commands_config.get("commands", []):
    cmd = c.get("command")
    if not cmd:
      continue
    if c.get("description"):
      d = c["description"]
    elif c.get("ai_prompt"):
      d = "Custom AI command"
    elif c.get("response"):
      d = "Custom canned response"
    else:
      d = "Custom command"
    desc[cmd] = d
  # Return stable ordering: group by category similar to /help
  built_in = [
    ABOUT_COMMAND,
    WHEREAMI_COMMAND,
    "/emergency",
    "/911",
    "/ping",
    "/test",
    MOTD_COMMAND,
  ]
  all_cmds = []
  for c in built_in:
    if c in desc:
      all_cmds.append((c, desc[c]))
  for c in AI_COMMANDS:
    all_cmds.append((c, desc[c]))
  all_cmds.append((SMS_COMMAND, desc[SMS_COMMAND]))
  # Append custom at the end sorted by name
  custom_items = [(k, v) for k, v in desc.items() if k not in {x for x, _ in all_cmds} and k.startswith("/")]
  for k, v in sorted(custom_items, key=lambda kv: kv[0].lower()):
    all_cmds.append((k, v))
  return all_cmds

def get_available_commands_text():
  """One-line string of commands for logs/terminal."""
  return ", ".join(cmd for cmd, _ in get_available_commands_list())

def parse_incoming_text(text, sender_id, is_direct, channel_idx, network="meshtastic",
                        reply_to_ts=None, reply_target=None):
  dprint(f"parse_incoming_text => text='{text}' is_direct={is_direct} channel={channel_idx}")
  info_print(f"[Info] Received from node {sender_id} (direct={is_direct}, ch={channel_idx}) => '{text}'")
  # Routing facts for this message, handed to everything that answers it. This is
  # a value, not thread state: it cannot outlive the message, and a caller that
  # arrives here without going through the radio (an extension, an automated
  # check) simply has no context and gets the conservative answer.
  ctx = _MessageCtx(
      network=network, sender_id=sender_id, is_direct=bool(is_direct),
      channel_idx=None if channel_idx is None else int(channel_idx),
      reply_to_ts=reply_to_ts,
      reply_target=reply_target or _reply_target_for(network, sender_id, is_direct, channel_idx),
      send_gen=mesh_interface_send_gen,
  )
  text = text.strip()
  if not text:
    return None
  # Ignore messages that look like they came from an AI node
  if text.startswith(AI_PREFIX_TAG):
    AI_NODE_IDS.add(sender_id)
    dprint(f"Ignoring AI-tagged message from {sender_id}.")
    return None
  # If we've previously seen this sender use the AI tag, don't respond to any of its messages
  if sender_id in AI_NODE_IDS:
    dprint(f"Ignoring message from known AI node {sender_id}.")
    return None
  # Slash commands (including safety-critical /emergency and /911) ALWAYS route —
  # before every reply/AI gate — so alerts fire regardless of reply_in_directs,
  # reply_in_channels, or the LongFast setting. Only AI/agent chatter is gated below.
  if text.startswith("/"):
    cmd = text.split()[0]
    return handle_command(cmd, text, sender_id, ctx=ctx)
  # --- Below here are AI / agent chat replies, which ARE gated. ---
  if is_direct and not config.get("reply_in_directs", True):
    return None
  # Channels with an assigned agent (Home Assistant, OpenClaw, Hermes, etc.)
  # always respond, bypassing the global reply_in_channels gate.
  has_agent = (not is_direct) and (get_channel_agent(channel_idx) is not None)
  if (not is_direct) and not has_agent and not config.get("reply_in_channels", True):
    return None
  # LongFast (Meshtastic channel 0) AI gate: don't emit AI/agent replies on the
  # public broadcast channel unless explicitly enabled. Moved here (from on_receive)
  # so it no longer swallows slash commands. Scoped to Meshtastic so MeshCore's
  # channel 0 ("Public") keeps its prior behavior.
  if (network == "meshtastic" and not is_direct and channel_idx == 0
      and not AI_RESPOND_ON_LONGFAST):
    dprint("AI_RESPOND_ON_LONGFAST=False; not emitting AI reply on LongFast (ch 0).")
    return None
  if is_direct:
    return _ai_for_message(text, sender_id, network,
                           allow_tools=_web_tools_config_flag("enabled", False), ctx=ctx)
  if has_agent:
    return route_channel_agent(text, channel_idx, sender_id, ctx=ctx)
  return None

# -----------------------------
# v0.7.0 — Network-agnostic message pipeline
# -----------------------------
# Both radios (Meshtastic + MeshCore) funnel inbound traffic through the same
# routing/response path so that slash commands, the AI assistant, and *every*
# extension/plugin work identically regardless of which network a message came
# from. This is the core of the multi-radio design and the fix for the issue
# where MeshCore-originated messages never reached plugins like Telegram.

def sync_bundled_extensions():
    """Docker: bring the mounted extensions folder up to this image's code.

    The documented docker-compose.yml bind-mounts ``./mesh-api/extensions`` over
    ``/app/extensions`` (for config editing and custom extensions), which hid the
    extension code shipped in the image: ``docker pull`` updated the core but the
    extensions stayed at whatever version was first copied to the host, so
    extension fixes never reached Docker installs (#59, #61).

    The image keeps a pristine copy (``MESH_API_BUNDLED_EXTENSIONS``, set in the
    Dockerfile). On startup every bundled file that differs is copied over the
    mounted one. Never touched: an existing ``config.json`` (your settings) and
    anything the image does not ship (custom extensions). Each replaced file is
    first saved under ``extensions/_replaced/<version>/``. Opt out with
    ``MESH_API_SYNC_EXTENSIONS=0``. Outside Docker the variable is unset and
    this does nothing.
    """
    src = os.environ.get("MESH_API_BUNDLED_EXTENSIONS", "")
    dst = os.path.abspath(EXTENSIONS_PATH)
    if not src or not os.path.isdir(src) or os.path.abspath(src) == dst:
        return
    if os.environ.get("MESH_API_SYNC_EXTENSIONS", "1").strip().lower() in ("0", "false", "no", "off"):
        print("Extension sync is disabled (MESH_API_SYNC_EXTENSIONS=0); using the mounted extension code as-is.")
        return
    backup_root = os.path.join(dst, "_replaced", MESH_API_VERSION)
    added = updated = 0
    try:
        for root, dirs, files in os.walk(src):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            rel_dir = os.path.relpath(root, src)
            for fname in files:
                if fname.endswith((".pyc", ".pyo")):
                    continue
                rel = os.path.normpath(os.path.join(rel_dir, fname))
                s_file, d_file = os.path.join(src, rel), os.path.join(dst, rel)
                if os.path.exists(d_file):
                    if fname == "config.json" or filecmp.cmp(s_file, d_file, shallow=False):
                        continue
                    os.makedirs(os.path.dirname(os.path.join(backup_root, rel)), exist_ok=True)
                    shutil.copyfile(d_file, os.path.join(backup_root, rel))
                    updated += 1
                else:
                    os.makedirs(os.path.dirname(d_file), exist_ok=True)
                    added += 1
                shutil.copyfile(s_file, d_file)
    except Exception as e:
        print(f"⚠️ Extension sync stopped early: {e}")
    if added or updated:
        # print() is already routed to the script log (StreamToLogger).
        print(f"Extensions synced to v{MESH_API_VERSION}: {updated} file(s) updated, {added} added"
              + (f" (previous copies saved in {backup_root})." if updated else "."))


def notify_extensions_inbound(network, sender_id, sender_name, text, is_direct, channel_idx, via_mqtt=False):
    """Broadcast an inbound message to all extensions (plugins)."""
    if not extension_loader:
        return
    try:
        msg_meta = {
            "sender_id": sender_id,
            "sender_info": f"{sender_name} ({sender_id})",
            "channel_idx": channel_idx,
            "is_direct": is_direct,
            "via_mqtt": via_mqtt,
            "network": network,
        }
        extension_loader.broadcast_on_message(text, msg_meta)
    except Exception as e:
        dprint(f"Extension on_message error: {e}")


def dispatch_response(network, text, is_direct, dest, channel_idx, reply_target=None):
    """Send a response out over the given network (meshtastic|meshcore|both)."""
    if network in ("meshcore", "both"):
        if meshcore_manager is not None and meshcore_manager.is_connected:
            if reply_target and reply_target.get("kind") == "dm":
                meshcore_manager.send_dm(reply_target.get("key", ""), text)
            elif reply_target and reply_target.get("kind") == "channel":
                meshcore_manager.send_channel(int(reply_target.get("channel", 0)), text)
            elif is_direct and isinstance(dest, str) and dest.startswith("!mc-"):
                meshcore_manager.send_dm(dest.replace("!mc-", ""), text)
            else:
                meshcore_manager.send_channel(int(channel_idx or 0), text)
            record_traffic("meshcore", "tx")
        if network == "meshcore":
            return
    # Meshtastic (also the second leg of "both")
    if is_direct and dest is not None and not (isinstance(dest, str) and dest.startswith("!mc-")):
        send_direct_chunks(interface, text, dest)
    elif not is_direct:
        send_broadcast_chunks(interface, text, int(channel_idx or 0))


def resolve_send_networks(requested):
    """Resolve a requested send target into a concrete list of networks."""
    requested = (requested or DEFAULT_SEND_NETWORK or "auto").lower()
    mt_active = MESHTASTIC_ENABLED and interface is not None
    mc_active = meshcore_manager is not None and meshcore_manager.is_connected
    if requested == "both":
        return ["meshtastic", "meshcore"]
    if requested in ("meshtastic", "meshcore"):
        return [requested]
    # "auto": use whichever radios are actually active
    nets = []
    if mt_active:
        nets.append("meshtastic")
    if mc_active:
        nets.append("meshcore")
    return nets or ["meshtastic"]


def web_send(message, network, mode, dest_node=None, channel_idx=0):
    """Outbound send from the web UI / API, honoring the network selection.

    Direct messages route by the destination id's network prefix; broadcasts
    fan out to every network the user selected (one, the other, or both).
    """
    if mode == "direct" and dest_node:
        if isinstance(dest_node, str) and dest_node.startswith("!mc-"):
            if meshcore_manager is not None:
                meshcore_manager.send_dm(dest_node.replace("!mc-", ""), message)
        else:
            send_direct_chunks(interface, message, dest_node)
        return
    for net in resolve_send_networks(network):
        if net == "meshcore":
            if meshcore_manager is not None:
                meshcore_manager.send_channel(int(channel_idx or 0), message)
        else:
            send_broadcast_chunks(interface, message, int(channel_idx or 0))


def route_and_respond(network, sender_id, sender_name, text, is_direct, channel_idx,
                      reply_to_ts=None, reply_target=None):
    """Route an inbound message through commands/AI and dispatch any reply.

    Safe to call from a worker thread (it may block on AI HTTP calls and an
    intentional anti-collision delay), so MeshCore's asyncio loop is never
    blocked.
    """
    try:
        if text.strip().startswith(AI_PREFIX_TAG):
            AI_NODE_IDS.add(sender_id)
            return
        if sender_id in AI_NODE_IDS:
            return
        resp = parse_incoming_text(text, sender_id, is_direct, channel_idx, network=network,
                                   reply_to_ts=reply_to_ts, reply_target=reply_target)
        if resp is WEB_TOOLS_ASYNC:
            # A web-search answer was queued on the worker; it replies on its own.
            return
        if not resp:
            return
        if network == "meshtastic":
            info_print("[Info] Wait 10s before responding to reduce collisions.")
            time.sleep(10)
        ai_out = add_ai_prefix(resp)
        log_message(AI_NODE_NAME, ai_out, reply_to=reply_to_ts, network=network)
        # Discord AI-response forwarding (Meshtastic inbound channel only)
        if (network == "meshtastic" and ENABLE_DISCORD and DISCORD_SEND_AI
                and DISCORD_INBOUND_CHANNEL_INDEX is not None
                and channel_idx == DISCORD_INBOUND_CHANNEL_INDEX):
            send_discord_message(f"🤖 **{AI_NODE_NAME}**: {ai_out}")
        if extension_loader:
            try:
                extension_loader.broadcast_message(ai_out, {
                    "is_ai_response": True,
                    "channel_idx": channel_idx,
                    "sender_id": sender_id,
                    "is_direct": is_direct,
                    "network": network,
                })
            except Exception as e:
                dprint(f"Extension send_message error: {e}")
        dispatch_response(network, ai_out, is_direct, sender_id, channel_idx, reply_target)
    except Exception as e:
        print(f"⚠️ route_and_respond error ({network}): {e}")


def bridge_to_other_network(source_network, sender_name, text, is_direct, channel_idx):
    """Mirror a chat message to the *other* mesh network (man-in-the-middle).

    Only active when both radios are enabled and bridging is turned on. Uses a
    small fingerprint cache to prevent cross-network echo loops.
    """
    cfg = MESHCORE_CONFIG
    if not cfg.get("bridge_enabled", False):
        return
    if not (MESHTASTIC_ENABLED and MESHCORE_ENABLED and meshcore_manager is not None):
        return
    # Don't bridge slash commands or AI-tagged output.
    t = (text or "").strip()
    if not t or t.startswith("/") or t.startswith(AI_PREFIX_TAG):
        return
    if is_direct and not cfg.get("bridge_direct_messages", False):
        return
    if t in _bridge_recent:
        return
    try:
        if source_network == "meshcore":
            mapping = cfg.get("bridge_meshcore_channel_to_meshtastic_channel", {})
            mt_ch = mapping.get(str(channel_idx))
            if mt_ch is None:
                return
            out = f"{cfg.get('meshcore_to_meshtastic_tag', '[MC]')} {sender_name}: {text}"
            _remember_bridged(out)
            send_broadcast_chunks(interface, out, int(mt_ch))
        else:  # meshtastic -> meshcore
            mapping = cfg.get("bridge_meshtastic_channel_to_meshcore_channel", {})
            mc_ch = mapping.get(str(channel_idx))
            if mc_ch is None:
                return
            out = f"{cfg.get('meshtastic_to_meshcore_tag', '[MT]')} {sender_name}: {text}"
            _remember_bridged(out)
            meshcore_manager.send_channel(int(mc_ch), out)
    except Exception as e:
        dprint(f"bridge error: {e}")


def _remember_bridged(text):
    _bridge_recent.append(text)
    if len(_bridge_recent) > 80:
        del _bridge_recent[0:len(_bridge_recent) - 80]


def handle_meshcore_inbound(network, sender_id, sender_name, text, is_direct, channel_idx, reply_target):
    """Core callback for messages received from the MeshCore radio.

    Runs on the MeshCore asyncio thread, so the heavy lifting (AI + delays) is
    offloaded to a worker thread.
    """
    try:
        if text in _bridge_recent:
            # This is our own bridged echo coming back; log nothing, do nothing.
            return
        record_traffic("meshcore", "rx")
        entry = log_message(
            sender_id, text,
            direct=is_direct,
            channel_idx=(None if is_direct else channel_idx),
            network=network,
            display_name=sender_name,
        )
        global lastDMNode, lastChannelIndex
        if is_direct:
            lastDMNode = sender_id
        else:
            lastChannelIndex = channel_idx
        notify_extensions_inbound(network, sender_id, sender_name, text, is_direct, channel_idx)
        bridge_to_other_network(network, sender_name, text, is_direct, channel_idx)
        threading.Thread(
            target=route_and_respond,
            args=(network, sender_id, sender_name, text, is_direct, channel_idx),
            kwargs={"reply_to_ts": entry["timestamp"], "reply_target": reply_target},
            daemon=True,
        ).start()
    except Exception as e:
        print(f"⚠️ handle_meshcore_inbound error: {e}")


def on_packet_any(packet=None, interface=None, **kwargs):
  """Lightweight callback fired for EVERY received Meshtastic packet (not just
  text messages) so the WebUI traffic monitor reflects all mesh radio activity
  — position, telemetry, nodeinfo, routing, text, etc. Subscribed alongside
  on_receive on the 'meshtastic.receive' topic."""
  try:
    record_traffic("meshtastic", "rx")
  except Exception:
    pass
  # v0.7.2.4: record per-node MQTT vs direct-RF state from any packet type.
  try:
    if packet:
      via_mqtt = bool(packet.get('viaMqtt') or packet.get('rxViaMqtt')
                      or packet.get('decoded', {}).get('viaMqtt'))
      record_node_mqtt(packet.get('fromId'), via_mqtt)
  except Exception:
    pass


def on_receive(packet=None, interface=None, **kwargs):
  dprint(f"on_receive => packet={packet}")
  if not packet or 'decoded' not in packet:
    dprint("No decoded packet => ignoring.")
    return
  if packet['decoded']['portnum'] != 'TEXT_MESSAGE_APP':
    dprint("Not TEXT_MESSAGE_APP => ignoring.")
    return
  try:
    text_raw = packet['decoded']['payload']
    text = text_raw.decode('utf-8', errors='replace')
    sender_node = packet.get('fromId', None)
    raw_to = packet.get('toId', None)
    to_node_int = parse_node_id(raw_to)
    ch_idx = packet.get('channel', 0)

    # MQTT gating: ignore MQTT-originated traffic if configured to do so
    via_mqtt = bool(packet.get('viaMqtt') or packet.get('rxViaMqtt') or packet.get('decoded', {}).get('viaMqtt'))
    if via_mqtt and not RESPOND_TO_MQTT_MESSAGES:
      dprint("Message received via MQTT; RESPOND_TO_MQTT_MESSAGES is False. Ignoring.")
      # Still log the message for visibility
      log_message(sender_node, text, direct=(to_node_int != BROADCAST_ADDR), channel_idx=(None if to_node_int != BROADCAST_ADDR else ch_idx))
      return

    dprint(f"[MSG] from {sender_node} to {raw_to} (ch={ch_idx}): {text}")
    entry = log_message(sender_node, text, direct=(to_node_int != BROADCAST_ADDR), channel_idx=(None if to_node_int != BROADCAST_ADDR else ch_idx))

    # Notify all loaded extensions about the inbound message (network-tagged)
    notify_extensions_inbound(
        "meshtastic", sender_node, get_node_shortname(sender_node), text,
        is_direct=(to_node_int != BROADCAST_ADDR), channel_idx=ch_idx, via_mqtt=via_mqtt,
    )
    # Mirror broadcast chat to MeshCore if cross-network bridging is enabled
    if to_node_int == BROADCAST_ADDR:
        bridge_to_other_network("meshtastic", get_node_shortname(sender_node), text,
                                is_direct=False, channel_idx=ch_idx)

    global lastDMNode, lastChannelIndex
    if to_node_int != BROADCAST_ADDR:
      lastDMNode = sender_node
    else:
      lastChannelIndex = ch_idx

    # Only forward messages on the configured Discord inbound channel to Discord.
    if ENABLE_DISCORD and DISCORD_SEND_ALL and DISCORD_INBOUND_CHANNEL_INDEX is not None and ch_idx == DISCORD_INBOUND_CHANNEL_INDEX:
      sender_info = f"{get_node_shortname(sender_node)} ({sender_node})"
      disc_content = f"**{sender_info}**: {text}"
      send_discord_message(disc_content)

    my_node_num = None
    if FORCE_NODE_NUM is not None:
      my_node_num = FORCE_NODE_NUM
    else:
      if hasattr(interface, "myNode") and interface.myNode:
        my_node_num = interface.myNode.nodeNum
      elif hasattr(interface, "localNode") and interface.localNode:
        my_node_num = interface.localNode.nodeNum

    if to_node_int == BROADCAST_ADDR:
      is_direct = False
    elif my_node_num is not None and to_node_int == my_node_num:
      is_direct = True
    else:
      is_direct = (my_node_num == to_node_int)

    # NOTE: LongFast (channel 0) gating now lives in parse_incoming_text so that
    # slash commands (e.g. /emergency, /911) still route on channel 0 while AI
    # replies stay suppressed. Do not early-return here or commands are lost.

    # Ignore AI-tagged messages and known AI nodes before parsing
    if text.strip().startswith(AI_PREFIX_TAG):
      AI_NODE_IDS.add(sender_node)
      dprint("Inbound message is AI-tagged; skipping response.")
      return
    if sender_node in AI_NODE_IDS:
      dprint("Sender is a known AI node; skipping response.")
      return

    # Route through the shared pipeline (commands, AI, extensions, reply dispatch)
    route_and_respond("meshtastic", sender_node, get_node_shortname(sender_node), text,
                      is_direct, ch_idx, reply_to_ts=entry['timestamp'])
  except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError) as e:
    print(f"⚠️ Connection error in on_receive: {e}")
    global connection_status
    connection_status = "Disconnected"
    reset_event.set()
    return
  except OSError as e:
    error_code = getattr(e, 'errno', None) or getattr(e, 'winerror', None)
    print(f"⚠️ OSError detected in on_receive: {e} (error code: {error_code})")
    if error_code in (10053, 10054, 10060):
      print("⚠️ Connection error detected. Restarting interface...")
      connection_status = "Disconnected"
      reset_event.set()
    return
  except Exception as e:
    print(f"⚠️ Unexpected error in on_receive: {e}")
    return

@app.route("/messages", methods=["GET"])
def get_messages_api():
    dprint("GET /messages => returning current messages")
    return jsonify(messages)

@app.route("/nodes", methods=["GET"])
def get_nodes_api():
    node_list = []
    if interface and hasattr(interface, "nodes"):
        for nid in interface.nodes:
            sn = get_node_shortname(nid)
            ln = get_node_fullname(nid)
            # v0.7.2.4: surface whether this node is heard via MQTT. Prefer a
            # per-node hint from the device DB, else fall back to the last packet
            # we observed for this node id.
            node_obj = interface.nodes.get(nid, {}) if isinstance(interface.nodes, dict) else {}
            via_mqtt = bool(node_obj.get("viaMqtt")) if isinstance(node_obj, dict) else False
            if not via_mqtt:
                via_mqtt = bool(mqtt_nodes.get(str(nid), {}).get("mqtt"))
            node_list.append({
                "id": nid,
                "shortName": sn,
                "longName": ln,
                "network": "meshtastic",
                "via_mqtt": via_mqtt,
            })
    # v0.7.0: include MeshCore contacts so the UI/map sees both networks
    if meshcore_manager is not None:
        try:
            node_list.extend(meshcore_manager.get_nodes())
        except Exception as e:
            dprint(f"meshcore get_nodes error: {e}")
    return jsonify(node_list)


@app.route("/api/networks", methods=["GET"])
def api_networks():
    """Status of both radios so the web UI can adapt what it shows."""
    mc_status = meshcore_manager.get_status() if meshcore_manager is not None else {
        "available": False, "enabled": MESHCORE_ENABLED, "connected": False,
    }
    return jsonify({
        "meshtastic": {
            "enabled": MESHTASTIC_ENABLED,
            "connected": connection_status == "Connected",
            "status": connection_status,
            "error": last_error_message,
        },
        "meshcore": mc_status,
        "default_send_network": DEFAULT_SEND_NETWORK,
    })

@app.route("/api/traffic", methods=["GET"])
def api_traffic():
    """Real-time mesh radio traffic, bucketed for the WebUI traffic monitor.

    Returns rx/tx counts over a sliding window (user-selectable, default 60s),
    split into a fixed number of time buckets so the graph stays readable at any
    window length, plus rolling totals. Counts *all* received packets (every
    Meshtastic port type), not just text messages.
    """
    try:
        window = int(request.args.get("seconds", 60))
    except (TypeError, ValueError):
        window = 60
    # Allow 10 seconds up to 6 hours.
    window = max(10, min(window, 21600))
    try:
        buckets = int(request.args.get("buckets", 120))
    except (TypeError, ValueError):
        buckets = 120
    buckets = max(20, min(buckets, 300))
    now = time.time()
    start = now - window
    bucket_sec = window / buckets
    rx = [0] * buckets
    tx = [0] * buckets
    total_rx = 0
    total_tx = 0
    for ts, _net, direction in list(traffic_events):
        if ts < start:
            continue
        idx = int((ts - start) / bucket_sec)
        if idx < 0:
            continue
        if idx >= buckets:
            idx = buckets - 1
        if direction == "tx":
            tx[idx] += 1
            total_tx += 1
        else:
            rx[idx] += 1
            total_rx += 1
    peak = max([0] + rx + tx)
    return jsonify({
        "seconds": window,
        "buckets": buckets,
        "bucket_sec": bucket_sec,
        "rx": rx,
        "tx": tx,
        "total_rx": total_rx,
        "total_tx": total_tx,
        "peak": peak,
    })

@app.route("/api/meshcore/channels", methods=["GET"])
def api_meshcore_channels():
    """MeshCore channels (group chats / private channels) for the send UI."""
    if meshcore_manager is None:
        return jsonify([])
    try:
        return jsonify(meshcore_manager.get_channels())
    except Exception as e:
        dprint(f"meshcore channels error: {e}")
        return jsonify([])

@app.route("/api/meshcore/contacts", methods=["GET"])
def api_meshcore_contacts():
    """MeshCore contacts (DM targets) with pubkeys for the web UI."""
    if meshcore_manager is None:
        return jsonify([])
    try:
        return jsonify(meshcore_manager.get_contacts())
    except Exception as e:
        dprint(f"meshcore contacts error: {e}")
        return jsonify([])

# -----------------------------
# v0.7.0: MCP (Model Context Protocol) endpoint
# -----------------------------
@app.route("/mcp", methods=["POST", "GET", "DELETE", "OPTIONS"])
def mcp_endpoint():
    """MCP Streamable-HTTP endpoint. External AI agents POST JSON-RPC here to
    call MESH-API core functions and extensions as tools."""
    if mcp_server is None or not mcp_server.enabled:
        return jsonify({"error": "MCP server is disabled. Enable 'mcp.enabled' in config."}), 404
    if request.method == "OPTIONS":
        return ("", 204, {
            "Access-Control-Allow-Origin": request.headers.get("Origin", "*"),
            "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, X-API-Key, Mcp-Session-Id, MCP-Protocol-Version",
        })
    if request.method == "GET":
        # We don't offer a server-initiated SSE stream.
        return ("Method Not Allowed", 405)
    if request.method == "DELETE":
        return ("", 204)
    body, status, headers = mcp_server.handle_http(request)
    resp = Response(body, status=status)
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    resp.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
    return resp

@app.route("/api/mcp/info", methods=["GET"])
def api_mcp_info():
    """Status/introspection of the MCP server for the web UI."""
    if mcp_server is None:
        return jsonify({"enabled": False, "available": False})
    info = mcp_server.info()
    info["available"] = True
    return jsonify(info)

@app.route("/api/channel_agents", methods=["GET"])
def api_channel_agents():
    """Channel→agent assignments for the web UI, plus the metadata the editor
    needs (available AI providers, loadable extensions, channel names).

    Includes the legacy Home Assistant channel mapping for completeness.
    """
    agents = dict(CHANNEL_AGENTS) if isinstance(CHANNEL_AGENTS, dict) else {}
    out = {}
    for ch, spec in agents.items():
        if isinstance(spec, dict):
            out[str(ch)] = {k: v for k, v in spec.items()
                            if k in ("agent", "provider", "endpoint", "slug", "command", "require_pin", "enabled")}
    if HOME_ASSISTANT_ENABLED and HOME_ASSISTANT_CHANNEL_INDEX >= 0 \
            and str(HOME_ASSISTANT_CHANNEL_INDEX) not in out:
        out[str(HOME_ASSISTANT_CHANNEL_INDEX)] = {
            "agent": "ai", "provider": "home_assistant", "legacy": True}
    # Extensions that can act as channel agents (must be currently loaded).
    ext_list = []
    if extension_loader:
        for slug, ext in extension_loader.loaded.items():
            try:
                ext_list.append({"slug": slug, "name": ext.name})
            except Exception:
                ext_list.append({"slug": slug, "name": slug})
    return jsonify({
        "channel_agents": out,
        "providers": available_ai_providers(),
        "current_provider": AI_PROVIDER,
        "endpoints": sorted(list(AI_ENDPOINTS.keys())) if isinstance(AI_ENDPOINTS, dict) else [],
        "extensions": sorted(ext_list, key=lambda e: e["name"].lower()),
        "channel_names": config.get("channel_names", {}) or {},
    })

@app.route("/api/channel_agents", methods=["POST", "PUT"])
def api_channel_agents_save():
    """Persist channel→agent assignments and apply them live (no restart).

    Writes only the ``channel_agents`` key back into config.json (preserving
    everything else) and updates the in-memory ``CHANNEL_AGENTS`` global so
    routing reflects the change on the very next message.
    """
    global CHANNEL_AGENTS
    try:
        data = request.get_json(force=True) or {}
        agents = data.get("channel_agents", data)
        if not isinstance(agents, dict):
            return jsonify({"message": "channel_agents must be a JSON object"}), 400
        cleaned = {}
        for ch, spec in agents.items():
            if not isinstance(spec, dict):
                continue
            agent = (spec.get("agent") or "ai").lower()
            if agent not in ("ai", "extension"):
                continue
            entry = {"agent": agent}
            if agent == "ai":
                ep_name = str(spec.get("endpoint") or "").strip()
                if ep_name and isinstance(AI_ENDPOINTS, dict) and ep_name in AI_ENDPOINTS:
                    entry["endpoint"] = ep_name
                else:
                    prov = (spec.get("provider") or "").lower()
                    if prov not in available_ai_providers():
                        continue
                    entry["provider"] = prov
            else:
                slug = str(spec.get("slug") or "").strip()
                if not slug:
                    continue
                entry["slug"] = slug
                if spec.get("command"):
                    entry["command"] = spec["command"]
            if spec.get("require_pin"):
                entry["require_pin"] = True
            if spec.get("enabled") is False:
                entry["enabled"] = False
            cleaned[str(ch)] = entry
        # Persist: read the on-disk config and update only channel_agents.
        on_disk = safe_load_json(CONFIG_FILE, {})
        if not isinstance(on_disk, dict):
            on_disk = {}
        on_disk["channel_agents"] = cleaned
        _atomic_write_json(CONFIG_FILE, on_disk)
        # Apply live.
        CHANNEL_AGENTS = cleaned
        config["channel_agents"] = cleaned
        add_script_log(f"[WebUI] channel_agents updated ({len(cleaned)} assignment(s)).")
        return jsonify({"status": "ok", "channel_agents": cleaned})
    except Exception as e:
        return jsonify({"message": str(e)}), 500


# v0.7.3.1: named AI endpoints (multiple distinct AI targets, each with its own
# name + type + URL/key/model) selectable per channel via Channel Agents.
AI_ENDPOINT_TYPES = (
    "openai_compatible", "openai", "hermes", "grok", "openrouter",
    "groq", "deepseek", "mistral", "lmstudio",
)

@app.route("/api/ai_endpoints", methods=["GET"])
def api_ai_endpoints():
    """Return the named AI endpoints (with API keys masked) + type metadata."""
    eps = {}
    src = AI_ENDPOINTS if isinstance(AI_ENDPOINTS, dict) else {}
    for name, ep in src.items():
        if not isinstance(ep, dict):
            continue
        eps[name] = {
            "type": ep.get("type", "openai_compatible"),
            "url": ep.get("url", ""),
            "model": ep.get("model", ""),
            "timeout": ep.get("timeout", 60),
            "has_key": bool(ep.get("api_key")),
        }
    return jsonify({
        "endpoints": eps,
        "types": list(AI_ENDPOINT_TYPES),
        "type_urls": AI_ENDPOINT_TYPE_URLS,
    })

@app.route("/api/ai_endpoints", methods=["POST", "PUT"])
def api_ai_endpoints_save():
    """Persist named AI endpoints and apply them live.

    Each endpoint is ``{type, url, api_key, model, timeout}``. An empty/omitted
    ``api_key`` for an existing endpoint keeps the stored key (so the masked UI
    doesn't wipe it). Writes only the ``ai_endpoints`` block of config.json.
    """
    global AI_ENDPOINTS
    try:
        data = request.get_json(force=True) or {}
        incoming = data.get("endpoints", data)
        if not isinstance(incoming, dict):
            return jsonify({"message": "endpoints must be a JSON object"}), 400
        existing = AI_ENDPOINTS if isinstance(AI_ENDPOINTS, dict) else {}
        cleaned = {}
        for name, ep in incoming.items():
            nm = str(name).strip()
            if not nm or not isinstance(ep, dict):
                continue
            ep_type = (ep.get("type") or "openai_compatible").lower()
            if ep_type not in AI_ENDPOINT_TYPES:
                ep_type = "openai_compatible"
            entry = {
                "type": ep_type,
                "url": str(ep.get("url") or "").strip(),
                "model": str(ep.get("model") or "").strip(),
                "timeout": int(ep.get("timeout") or 60),
            }
            # Preserve an existing key when the UI sends a blank (masked) value.
            new_key = ep.get("api_key")
            if new_key:
                entry["api_key"] = new_key
            elif nm in existing and existing[nm].get("api_key"):
                entry["api_key"] = existing[nm]["api_key"]
            else:
                entry["api_key"] = ""
            cleaned[nm] = entry
        on_disk = safe_load_json(CONFIG_FILE, {})
        if not isinstance(on_disk, dict):
            on_disk = {}
        on_disk["ai_endpoints"] = cleaned
        _atomic_write_json(CONFIG_FILE, on_disk)
        AI_ENDPOINTS = cleaned
        config["ai_endpoints"] = cleaned
        add_script_log(f"[WebUI] ai_endpoints updated ({len(cleaned)} endpoint(s)).")
        # Return masked view.
        masked = {n: {"type": e["type"], "url": e["url"], "model": e["model"],
                      "timeout": e["timeout"], "has_key": bool(e.get("api_key"))}
                  for n, e in cleaned.items()}
        return jsonify({"status": "ok", "endpoints": masked})
    except Exception as e:
        return jsonify({"message": str(e)}), 500


@app.route("/api/ai_endpoints/health", methods=["GET"])
def api_ai_endpoints_health():
    """Token-free heartbeat for named AI endpoints.

    Returns the cached connection status per endpoint (state/latency/detail).
    Pass ``?check=1`` to force an immediate live check instead of using the
    background-cached values. Never sends a chat completion, so it costs no
    AI tokens — it only pings each endpoint's ``/models`` route.
    """
    src = AI_ENDPOINTS if isinstance(AI_ENDPOINTS, dict) else {}
    force = request.args.get("check") in ("1", "true", "yes")
    if force:
        refresh_ai_endpoint_health()
    with AI_ENDPOINT_HEALTH_LOCK:
        health = {n: dict(v) for n, v in AI_ENDPOINT_HEALTH.items() if n in src}
    return jsonify({
        "health": health,
        "interval_sec": AI_ENDPOINT_HEARTBEAT_SEC,
        "names": sorted(list(src.keys())),
    })


@app.route("/api/channel_bridge", methods=["GET"])
def api_channel_bridge():
    """Cross-network channel bridge config for the web UI editor.

    Returns the current Meshtastic<->MeshCore channel maps and tags, plus the
    channel names/lists for both networks and whether both radios are active so
    the UI can present a friendly mapping editor.
    """
    cfg = MESHCORE_CONFIG if isinstance(MESHCORE_CONFIG, dict) else {}
    mt_to_mc = cfg.get("bridge_meshtastic_channel_to_meshcore_channel", {}) or {}
    mc_to_mt = cfg.get("bridge_meshcore_channel_to_meshtastic_channel", {}) or {}
    # Build a unified, de-duplicated list of links the UI can render. A link is
    # bidirectional when both maps agree on the pairing, else one-directional.
    links = {}
    for mt, mc in mt_to_mc.items():
        key = (str(mt), str(mc))
        links.setdefault(key, {"mt": int(mt), "mc": int(mc), "mt_to_mc": False, "mc_to_mt": False})
        links[key]["mt_to_mc"] = True
    for mc, mt in mc_to_mt.items():
        key = (str(mt), str(mc))
        links.setdefault(key, {"mt": int(mt), "mc": int(mc), "mt_to_mc": False, "mc_to_mt": False})
        links[key]["mc_to_mt"] = True
    link_list = []
    for v in links.values():
        if v["mt_to_mc"] and v["mc_to_mt"]:
            d = "both"
        elif v["mt_to_mc"]:
            d = "mt_to_mc"
        else:
            d = "mc_to_mt"
        link_list.append({"mt": v["mt"], "mc": v["mc"], "dir": d})
    link_list.sort(key=lambda x: (x["mt"], x["mc"]))
    # MeshCore channels (best-effort; empty if radio not connected)
    mc_channels = []
    if meshcore_manager is not None:
        try:
            mc_channels = meshcore_manager.get_channels()
        except Exception:
            mc_channels = []
    mt_active = MESHTASTIC_ENABLED and interface is not None
    mc_active = meshcore_manager is not None and getattr(meshcore_manager, "is_connected", False)
    return jsonify({
        "enabled": bool(cfg.get("bridge_enabled", False)),
        "bridge_direct_messages": bool(cfg.get("bridge_direct_messages", False)),
        "links": link_list,
        "tag_mc": cfg.get("meshcore_to_meshtastic_tag", "[MC]"),
        "tag_mt": cfg.get("meshtastic_to_meshcore_tag", "[MT]"),
        "mt_channel_names": config.get("channel_names", {}) or {},
        "mc_channels": mc_channels,
        "meshtastic_active": bool(mt_active),
        "meshcore_active": bool(mc_active),
        "both_active": bool(mt_active and mc_active),
    })


@app.route("/api/channel_bridge", methods=["POST", "PUT"])
def api_channel_bridge_save():
    """Persist the cross-network channel bridge config and apply it live.

    Rebuilds the two directional channel maps from the UI's link list, writes
    them (plus enabled flag + tags) into the ``meshcore`` block of config.json
    (preserving every other key), and updates the in-memory ``MESHCORE_CONFIG``
    so ``bridge_to_other_network`` picks up the change on the next message.
    """
    global MESHCORE_CONFIG
    try:
        data = request.get_json(force=True) or {}
        links = data.get("links", [])
        if not isinstance(links, list):
            return jsonify({"message": "links must be a list"}), 400
        mt_to_mc = {}
        mc_to_mt = {}
        for ln in links:
            if not isinstance(ln, dict):
                continue
            try:
                mt = int(ln.get("mt"))
                mc = int(ln.get("mc"))
            except (TypeError, ValueError):
                continue
            d = (ln.get("dir") or "both").lower()
            if d in ("both", "mt_to_mc"):
                mt_to_mc[str(mt)] = mc
            if d in ("both", "mc_to_mt"):
                mc_to_mt[str(mc)] = mt
        # Read on-disk config; update only the meshcore bridge keys.
        on_disk = safe_load_json(CONFIG_FILE, {})
        if not isinstance(on_disk, dict):
            on_disk = {}
        mc_block = on_disk.get("meshcore")
        if not isinstance(mc_block, dict):
            mc_block = {}
        mc_block["bridge_enabled"] = bool(data.get("enabled", False))
        mc_block["bridge_meshtastic_channel_to_meshcore_channel"] = mt_to_mc
        mc_block["bridge_meshcore_channel_to_meshtastic_channel"] = mc_to_mt
        if "tag_mt" in data:
            mc_block["meshtastic_to_meshcore_tag"] = str(data.get("tag_mt") or "[MT]")
        if "tag_mc" in data:
            mc_block["meshcore_to_meshtastic_tag"] = str(data.get("tag_mc") or "[MC]")
        if "bridge_direct_messages" in data:
            mc_block["bridge_direct_messages"] = bool(data.get("bridge_direct_messages"))
        on_disk["meshcore"] = mc_block
        _atomic_write_json(CONFIG_FILE, on_disk)
        # Apply live: mutate the in-memory MeshCore config the bridge reads.
        MESHCORE_CONFIG.update({
            "bridge_enabled": mc_block["bridge_enabled"],
            "bridge_meshtastic_channel_to_meshcore_channel": mt_to_mc,
            "bridge_meshcore_channel_to_meshtastic_channel": mc_to_mt,
            "meshtastic_to_meshcore_tag": mc_block.get("meshtastic_to_meshcore_tag", "[MT]"),
            "meshcore_to_meshtastic_tag": mc_block.get("meshcore_to_meshtastic_tag", "[MC]"),
        })
        if "bridge_direct_messages" in data:
            MESHCORE_CONFIG["bridge_direct_messages"] = mc_block["bridge_direct_messages"]
        config["meshcore"] = mc_block
        add_script_log(f"[WebUI] channel bridge updated ({len(mt_to_mc)} MT→MC, {len(mc_to_mt)} MC→MT).")
        return jsonify({"status": "ok", "links_mt_to_mc": mt_to_mc, "links_mc_to_mt": mc_to_mt})
    except Exception as e:
        return jsonify({"message": str(e)}), 500



# -----------------------------
# v0.7.0: firmware / software update endpoints
# -----------------------------
@app.route("/api/firmware/status", methods=["GET"])
def api_firmware_status():
    """Cached update status for Mesh-API, Meshtastic fw, and MeshCore fw."""
    if firmware_updater is None:
        return jsonify({"available": False})
    try:
        data = firmware_updater.get_status()
        data["available"] = True
        return jsonify(data)
    except Exception as e:
        dprint(f"firmware status error: {e}")
        return jsonify({"available": False, "error": str(e)})

@app.route("/api/firmware/check", methods=["POST"])
def api_firmware_check():
    """Force an immediate update check."""
    if firmware_updater is None:
        return jsonify({"ok": False, "error": "Firmware updater unavailable"}), 404
    try:
        firmware_updater.check_updates()
        return jsonify({"ok": True, "status": firmware_updater.get_status()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/firmware/flash", methods=["POST"])
def api_firmware_flash():
    """Flash Meshtastic firmware (ESP32 only; gated by config). Body: {confirm:bool}."""
    if firmware_updater is None:
        return jsonify({"ok": False, "error": "Firmware updater unavailable"}), 404
    data = request.get_json(silent=True) or {}
    confirm = bool(data.get("confirm", False))
    try:
        return jsonify(firmware_updater.flash_meshtastic(request_confirm=confirm))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/firmware/channel", methods=["POST"])
def api_firmware_channel():
    """Set the release channel (stable/beta/alpha) for a firmware. Body:
    {which: 'meshtastic'|'meshcore', channel: 'stable'|'beta'|'alpha'}."""
    if firmware_updater is None:
        return jsonify({"ok": False, "error": "Firmware updater unavailable"}), 404
    data = request.get_json(silent=True) or {}
    which = data.get("which", "")
    channel = data.get("channel", "stable")
    try:
        return jsonify(firmware_updater.set_channel(which, channel))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/channels", methods=["GET"])
def get_channels_api():
    """Return channel names from the connected Meshtastic node."""
    channels = {}
    try:
        if interface and hasattr(interface, "localNode") and interface.localNode:
            node = interface.localNode
            if hasattr(node, "channels") and node.channels:
                for i, ch in enumerate(node.channels):
                    if ch and hasattr(ch, "settings") and ch.settings:
                        name = ch.settings.name if hasattr(ch.settings, "name") else ""
                        role = ch.role if hasattr(ch, "role") else 0
                        if role > 0 or i == 0:  # Primary or secondary channels
                            channels[str(i)] = name if name else ("Primary" if i == 0 else f"Channel {i}")
    except Exception as e:
        dprint(f"Error reading channels: {e}")
    return jsonify(channels)

@app.route("/connection_status", methods=["GET"], endpoint="connection_status_info")
def connection_status_info():
    return jsonify({"status": connection_status, "error": last_error_message})

@app.route("/logs_stream")
def logs_stream():
    def generate():
        last_index = 0
        while True:
            # apply your noise filter
            visible = [
                line for line in script_logs
                if DEBUG_ENABLED or not any(p in line for p in _ProtoNoiseFilter.NOISY)
            ]
            # send only the new lines
            if last_index < len(visible):
                for line in visible[last_index:]:
                    # each SSE “data:” is one log line
                    yield f"data: {line}\n\n"
                last_index = len(visible)
            time.sleep(0.5)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no"   # for nginx, disables proxy buffering
    }
    return Response(
        stream_with_context(generate()),
        headers=headers,
        mimetype="text/event-stream"
    )

@app.route("/logs", methods=["GET"])
def logs():
    uptime = datetime.now(timezone.utc) - server_start_time
    uptime_str = str(uptime).split('.')[0]

    # build a regex that matches any protobuf noise
    noise_re = re.compile(r"protobuf|DecodeError|ParseFromString", re.IGNORECASE)

    # include only non-noisy lines unless DEBUG_ENABLED
    visible = [
        line for line in script_logs
        if DEBUG_ENABLED or not noise_re.search(line)
    ]
    log_text = "\n".join(visible)

    html = f"""<html>
  <head>
    <meta http-equiv="refresh" content="1">
    <title>MESH-API Logs</title>
    <style>
      body {{ background:#000; color:#fff; font-family:monospace; padding:20px; }}
      pre {{ white-space: pre-wrap; word-break: break-word; }}
    </style>
  </head>
  <body>
    <h1>Script Logs</h1>
    <div><strong>Uptime:</strong> {uptime_str}</div>
    <div><strong>Restarts:</strong> {restart_count}</div>
    <pre id="logbox">{log_text}</pre>
    <script>
      // once the page renders, scroll to the bottom
      document.addEventListener("DOMContentLoaded", () => {{
        window.scrollTo(0, document.body.scrollHeight);
      }});
    </script>
  </body>
</html>"""
    return html
# -----------------------------
# Revised Discord Webhook Route for Inbound Messages
# -----------------------------
@app.route("/discord_webhook", methods=["POST"])
def discord_webhook():
    if not DISCORD_RECEIVE_ENABLED:
        return jsonify({"status": "disabled", "message": "Discord receive is disabled"}), 200
    data = request.json
    if not data:
        return jsonify({"status": "error", "message": "No JSON payload provided"}), 400

    # Extract the username (default if not provided)
    username = data.get("username", "DiscordUser")
    channel_index = DISCORD_INBOUND_CHANNEL_INDEX
    message_text = data.get("message")
    if message_text is None:
        return jsonify({"status": "error", "message": "Missing message"}), 400

    # Prepend username to the message
    formatted_message = f"**{username}**: {message_text}"

    try:
        log_message("Discord", formatted_message, direct=False, channel_idx=int(channel_index))
        if interface is None:
            print("❌ Cannot route Discord message: interface is None.")
        else:
            send_broadcast_chunks(interface, formatted_message, int(channel_index))
        print(f"✅ Routed Discord message back on channel {channel_index}")
        return jsonify({"status": "sent", "channel_index": channel_index, "message": formatted_message})
    except Exception as e:
        print(f"⚠️ Discord webhook error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

# -----------------------------
# New Twilio SMS Webhook Route for Inbound SMS
# -----------------------------
@app.route("/twilio_webhook", methods=["POST"])
def twilio_webhook():
    # Inbound SMS is part of the Twilio integration. With Twilio switched off this
    # route used to stay live on the default inbound channel, so anyone who could
    # reach the port could broadcast text onto the mesh. It is also exempt from the
    # WebUI login (Twilio cannot log in), so it must not answer unless it is in use.
    if not ENABLE_TWILIO:
        return "Twilio is not enabled", 403
    sms_body = request.form.get("Body")
    from_number = request.form.get("From")
    if not sms_body:
        return "No SMS body received", 400
    target = config.get("twilio_inbound_target", "channel")
    if target == "channel":
        channel_index = config.get("twilio_inbound_channel_index")
        if channel_index is None:
            return "No inbound channel index configured", 400
        log_message("Twilio", f"From {from_number}: {sms_body}", direct=False, channel_idx=int(channel_index))
        send_broadcast_chunks(interface, sms_body, int(channel_index))
        print(f"✅ Routed incoming SMS from {from_number} to channel {channel_index}")
    elif target == "node":
        node_id = config.get("twilio_inbound_node")
        if node_id is None:
            return "No inbound node configured", 400
        log_message("Twilio", f"From {from_number}: {sms_body}", direct=True)
        send_direct_chunks(interface, sms_body, node_id)
        print(f"✅ Routed incoming SMS from {from_number} to node {node_id}")
    else:
        return "Invalid twilio_inbound_target config", 400
    return "SMS processed", 200

@app.route("/dashboard", methods=["GET"])
def dashboard():
    channel_names = config.get("channel_names", {})
    channel_names_json = json.dumps(channel_names)

    # Prepare node GPS and beacon info for JS
    node_gps_info = {}
    if interface and hasattr(interface, "nodes"):
        for nid, ninfo in interface.nodes.items():
            pos = ninfo.get("position", {})
            lat = pos.get("latitude")
            lon = pos.get("longitude")
            tstamp = pos.get("time")
            # Try all possible hop keys, fallback to None
            hops = (
                ninfo.get("hopLimit")
                or ninfo.get("hop_count")
                or ninfo.get("hopCount")
                or ninfo.get("numHops")
                or ninfo.get("num_hops")
                or ninfo.get("hops")
                or None
            )
            # Convert tstamp (epoch) to readable UTC if present
            if tstamp:
                try:
                    dt = datetime.fromtimestamp(tstamp, timezone.utc)
                    tstr = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
                except Exception:
                    tstr = str(tstamp)
            else:
                tstr = None
            # Last heard time from Meshtastic node info
            last_heard_epoch = ninfo.get("lastHeard") or ninfo.get("last_heard")
            last_heard_str = None
            if last_heard_epoch:
                try:
                    lh_dt = datetime.fromtimestamp(last_heard_epoch, timezone.utc)
                    last_heard_str = lh_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
                except Exception:
                    last_heard_str = str(last_heard_epoch)
            node_gps_info[str(nid)] = {
                "lat": lat,
                "lon": lon,
                "beacon_time": tstr,
                "hops": hops,
                "lastHeard": last_heard_str,
            }
    # v0.7.0: merge MeshCore contacts into the harmonized map / node list
    try:
        if meshcore_manager is not None:
            for n in meshcore_manager.get_nodes():
                nid = n.get("id")
                # v0.7.4.1: give MeshCore nodes the same last-heard/beacon signal
                # as Meshtastic so "Previously Seen" hiding works for them too.
                # last_advert (node advertisement) -> beacon_time; last_heard
                # (newest of advert + received messages) -> lastHeard.
                def _mc_epoch_to_utc(ep):
                    try:
                        if ep:
                            return datetime.fromtimestamp(int(ep), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                    except Exception:
                        pass
                    return None
                node_gps_info[str(nid)] = {
                    "lat": n.get("lat"),
                    "lon": n.get("lon"),
                    "beacon_time": _mc_epoch_to_utc(n.get("last_advert")),
                    "hops": None,
                    "lastHeard": _mc_epoch_to_utc(n.get("last_heard")),
                    "network": "meshcore",
                    "shortName": n.get("shortName"),
                }
    except Exception as _e:
        dprint(f"meshcore node inject error: {_e}")
    # Tag native Meshtastic entries with their network for the adaptive UI
    for _v in node_gps_info.values():
        if isinstance(_v, dict):
            _v.setdefault("network", "meshtastic")
    node_gps_info_json = json.dumps(node_gps_info)

    # Get connected node's GPS for distance calculation
    my_lat, my_lon, _ = get_node_location(interface.myNode.nodeNum) if interface and hasattr(interface, "myNode") and interface.myNode else (None, None, None)
    my_gps_json = json.dumps({"lat": my_lat, "lon": my_lon})

    html = """
<html>
<head>
  <title>MESH-API Dashboard</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin=""/>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
  <script src="https://cdn.jsdelivr.net/npm/sortablejs@1.15.6/Sortable.min.js"></script>
  <style>
  :root { --theme-color: #ffa500; --bg-primary: #000; --bg-panel: #111; --bg-panel-glass: rgba(17,17,17,0.65); --bg-input: #222; --text-primary: #fff; --text-muted: #aaa; --border-radius: 10px; --color-map: #ffa500; --color-send: #ffa500; --color-dm: #ffa500; --color-channel: #ffa500; --color-nodes: #ffa500; --color-discord: #ffa500; }
  html, body { margin: 0; padding: 0; }
  /* Beta Disclaimer Modal */
  #disclaimerOverlay { position:fixed; inset:0; background:rgba(0,0,0,0.92); z-index:100000; display:flex; align-items:center; justify-content:center; }
  #disclaimerOverlay .disclaimer-box { background:#111; border:2px solid var(--theme-color); border-radius:12px; max-width:560px; width:90%; padding:32px; text-align:center; }
  #disclaimerOverlay h2 { color:var(--theme-color); margin-top:0; font-size:1.5em; }
  #disclaimerOverlay .disclaimer-text { color:#ccc; font-size:0.95em; line-height:1.6; margin:16px 0 24px; text-align:left; }
  #disclaimerOverlay .disclaimer-btns { display:flex; gap:16px; justify-content:center; }
  #disclaimerOverlay .btn-accept { background:#2e7d32; color:#fff; border:none; padding:12px 32px; border-radius:8px; font-size:1em; font-weight:bold; cursor:pointer; }
  #disclaimerOverlay .btn-accept:hover { background:#388e3c; }
  body { background: var(--bg-primary); color: var(--text-primary); font-family: 'Segoe UI', Arial, sans-serif; margin: 0; transition: filter 0.5s linear; }
  /* v0.7.2.5: mouse-reactive animated "mesh" grid background behind everything */
  #meshBgCanvas { position: fixed; inset: 0; width: 100vw; height: 100vh; z-index: 0; display: block; pointer-events: none; background: var(--bg-primary); }
  #appRoot { position: relative; z-index: 1; }
  #connectionStatus { position: relative; width: 100%; text-align: center; padding: 0; font-size: 14px; font-weight: bold; display: block; min-height: 20px; background: green; margin: 0; border-bottom: 1px solid var(--theme-color); }
  /* Header buttons moved inside Send Form panel */
  #ticker-container { position: relative; width: 100%; display: none; align-items: center; justify-content: center; pointer-events: none; margin: 0; }
    #ticker { background: #111; color: var(--theme-color); white-space: nowrap; overflow: hidden; width: 100%; padding: 5px 0; font-size: 36px; display: none; position: relative; border-bottom: 2px solid var(--theme-color); min-height: 50px; pointer-events: auto; }
    #ticker p { display: inline-block; margin: 0; animation: tickerScroll 30s linear infinite; vertical-align: middle; min-width: 100vw; }
    #ticker .dismiss-btn { position: absolute; right: 20px; top: 50%; transform: translateY(-50%); font-size: 18px; background: #222; color: #fff; border: 1px solid var(--theme-color); border-radius: 4px; cursor: pointer; padding: 2px 10px; z-index: 10; }
    @keyframes tickerScroll { 0% { transform: translateX(100%); } 100% { transform: translateX(-100%); } }
    #sendForm { margin: 20px; padding: 20px; background: var(--bg-panel-glass); border: 2px solid var(--color-send); border-radius: var(--border-radius); position: relative; }
    #sendForm h2 { color: var(--color-send); }
    #nodeMapPanel { border-color: var(--color-map); }
    #nodeMapPanel h2 { color: var(--color-map); }
    #nodeMapPanel .collapse-btn { border-color: var(--color-map); }
    [data-col="dm"] .lcars-panel { border-color: var(--color-dm); }
    [data-col="dm"] .lcars-panel h2 { color: var(--color-dm); }
    [data-col="dm"] .collapse-btn { border-color: var(--color-dm); }
    [data-col="channel"] .lcars-panel { border-color: var(--color-channel); }
    [data-col="channel"] .lcars-panel h2 { color: var(--color-channel); }
    [data-col="channel"] .collapse-btn { border-color: var(--color-channel); }
    [data-col="nodes"] .lcars-panel { border-color: var(--color-nodes); }
    [data-col="nodes"] .lcars-panel h2 { color: var(--color-nodes); }
    [data-col="nodes"] .collapse-btn { border-color: var(--color-nodes); }
    #discordSection { border-color: var(--color-discord); }
    #discordSection h2 { color: var(--color-discord); }
    .panel-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
    .three-col { display: flex; flex-wrap: wrap; gap: 20px; margin: 20px; }
    .three-col .col { flex: 1 1 100%; min-width: 0; }
    @media (min-width: 992px) {
      .three-col { flex-wrap: nowrap; }
      .three-col .col { flex: 1 1 0; min-width: 0; }
    }
    .three-col .col .drag-handle { cursor: grab; display: inline-block; margin-right: 6px; color: #666; font-size: 1em; user-select: none; }
    .three-col .col .drag-handle:hover { color: var(--theme-color); }
    .lcars-panel { background: var(--bg-panel-glass); padding: 20px; border: 2px solid var(--theme-color); border-radius: var(--border-radius); transition: box-shadow 0.2s; }
    .lcars-panel:hover { box-shadow: 0 0 8px rgba(255,165,0,0.15); }
    .lcars-panel h2 { color: var(--theme-color); margin-top: 0; font-size: 1.15em; }
    .lcars-panel .panel-title-row { display:flex; align-items:center; justify-content: space-between; gap: 10px; }
    .lcars-panel .collapse-btn { background:var(--bg-input); color:#fff; border:1px solid var(--theme-color); border-radius:4px; padding:2px 8px; cursor:pointer; display:inline-block; font-size:0.85em; }
    .lcars-panel .panel-body { overflow-y:auto; max-height: 50vh; }
    @media (min-width: 992px) { .lcars-panel .panel-body { max-height: calc(100vh - 360px); } }
    .message { border: 1px solid var(--theme-color); border-radius: 6px; margin: 6px 0; padding: 8px 10px; transition: background 0.2s; }
    .message:hover { background: #1a1a1a; }
    .message.outgoing { background: var(--bg-input); }
    .message.newMessage { border-color: #00ff00; background: rgba(0,170,34,0.15); }
    .message.recentNode { border-color: #00bfff; background: rgba(17,51,85,0.6); }
    .timestamp { font-size: 0.8em; color: #666; }
    .btn { margin-left: 10px; padding: 2px 6px; font-size: 0.8em; cursor: pointer; }
    .switch { position: relative; display: inline-block; width: 60px; height: 34px; vertical-align: middle; }
    .switch input { opacity: 0; width: 0; height: 0; }
    .slider { position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: #ccc; transition: .4s; }
    .slider:before { position: absolute; content: ""; height: 26px; width: 26px; left: 4px; bottom: 4px; background-color: white; transition: .4s; }
    input:checked + .slider { background-color: #2196F3; }
    input:focus + .slider { box-shadow: 0 0 1px #2196F3; }
    input:checked + .slider:before { transform: translateX(26px); }
    .slider.round { border-radius: 34px; }
    .slider.round:before { border-radius: 50%; }
    #charCounter { font-size: 0.9em; color: #ccc; text-align: right; margin-top: 5px; }
    .nodeItem { margin-bottom: 10px; padding: 8px; border: 1px solid #333; border-radius: 6px; display: flex; flex-direction: column; align-items: flex-start; flex-wrap: wrap; transition: background 0.15s; }
    .nodeItem:hover { background: #1a1a1a; }
    .nodeItem.recentNode { border-color: #00bfff; background: rgba(17,51,85,0.5); }
    .nodeMainLine { font-weight: bold; font-size: 1.1em; }
    .nodeLongName { color: #aaa; font-size: 0.98em; margin-top: 2px; }
    .nodeInfoLine { margin-top: 2px; font-size: 0.95em; color: #ccc; display: flex; flex-wrap: wrap; gap: 10px; }
    .nodeGPS { margin-left: 0; }
    .nodeBeacon { color: #aaa; font-size: 0.92em; }
    .nodeHops { color: #6cf; font-size: 0.92em; }
    .nodeMapBtn { margin-left: 0; background: #222; color: #fff; border: 1px solid #ffa500; border-radius: 4px; padding: 2px 6px; font-size: 1em; cursor: pointer; text-decoration: none; }
    .nodeMapBtn:hover { background: #ffa500; color: #000; }
    .channel-header { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    /* Collapsible channel groups */
    .channel-group { border: 1px solid #333; border-radius: 8px; margin-bottom: 12px; overflow: hidden; }
    .channel-group-header { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 8px 12px; background: var(--bg-input); cursor: pointer; user-select: none; border-bottom: 1px solid #333; }
    .channel-group-header:hover { background: #2a2a2a; }
    .channel-group-header h3 { margin: 0; font-size: 1em; }
    .channel-group-header .ch-toggle { font-size: 0.85em; transition: transform 0.2s; }
    .channel-group-header .ch-toggle.collapsed { transform: rotate(-90deg); }
    .channel-group-body { padding: 6px 10px; }
    .channel-group-body.collapsed { display: none; }
    /* Extensions Manager: header and rows share one grid so the columns line up. */
    .ext-grid { display: grid; grid-template-columns: 14px minmax(150px, 1.2fr) 80px minmax(0, 2fr) 180px;
      grid-template-areas: "dot name status cmds actions"; align-items: center; column-gap: 14px; padding: 8px 12px; }
    .ext-grid .ext-dot { grid-area: dot; } .ext-grid .ext-name { grid-area: name; }
    .ext-grid .ext-status { grid-area: status; } .ext-grid .ext-cmds { grid-area: cmds; overflow-wrap: anywhere; }
    .ext-grid .ext-actions { grid-area: actions; display: flex; gap: 6px; justify-content: flex-end; }
    .ext-grid .ext-actions .reply-btn { margin-left: 0; }
    .ext-grid-head { position: sticky; top: 0; z-index: 1; }
    /* Channel Agents: same idea as .ext-grid. */
    .ca-grid { display: grid; grid-template-columns: 180px 140px minmax(0, 1fr) 80px;
      grid-template-areas: "ch type prov pin"; align-items: center; column-gap: 14px; padding: 8px 12px; }
    .ca-grid .ca-ch { grid-area: ch; overflow-wrap: anywhere; } .ca-grid .ca-typecell { grid-area: type; }
    .ca-grid .ca-provcell { grid-area: prov; min-width: 0; } .ca-grid .ca-pincell { grid-area: pin; justify-self: end; white-space: nowrap; }
    .ca-grid select { width: 100%; box-sizing: border-box; }
    .ca-grid-head { position: sticky; top: 0; z-index: 1; }
    @media (max-width: 640px) {
      .ca-grid { grid-template-columns: minmax(0, 1fr) 80px; row-gap: 6px;
        grid-template-areas: "ch pin" "type type" "prov prov"; }
      .ca-grid-head { display: none; }
    }
    @media (max-width: 640px) {
      .ext-grid { grid-template-columns: 14px minmax(0, 1fr) 160px; row-gap: 4px;
        grid-template-areas: "dot name actions" ". status status" ". cmds cmds"; }
      .ext-grid-head { display: none; }
    }
    .reply-btn { margin-left: 10px; padding: 4px 10px; font-size: 0.85em; background: var(--bg-input); color: var(--theme-color); border: 1px solid var(--theme-color); border-radius: 5px; cursor: pointer; transition: background 0.15s, color 0.15s; }
    .reply-btn:hover { background: var(--theme-color); color: #000; }
    .btn-send { background: #1b5e20; color: #fff; border-color: #388e3c; }
    .btn-send:hover { background: #388e3c; color: #fff; }
    .btn-reply-dm { background: #0d47a1; color: #fff; border-color: #1565c0; }
    .btn-reply-dm:hover { background: #1565c0; color: #fff; }
    .btn-reply-channel { background: #4a148c; color: #fff; border-color: #7b1fa2; }
    .btn-reply-channel:hover { background: #7b1fa2; color: #fff; }
    .mark-read-btn { margin-left: 10px; padding: 2px 8px; font-size: 0.85em; background: #222; color: #0f0; border: 1px solid #0f0; border-radius: 4px; cursor: pointer; }
    .mark-all-read-btn { margin-left: 10px; padding: 2px 8px; font-size: 0.85em; background: #222; color: #ff0; border: 1px solid #ff0; border-radius: 4px; cursor: pointer; }
  /* React / Emoji */
  .react-btn { margin-left: 10px; padding: 2px 8px; font-size: 0.85em; background: #222; color: #0ff; border: 1px solid #0ff; border-radius: 4px; cursor: pointer; }
  .react-btn.sending { opacity: 0.6; pointer-events: none; }
  .react-btn.sent { color: #0f0; border-color: #0f0; }
  .react-btn.error { color: #f66; border-color: #f66; }
  .emoji-picker { margin-top: 6px; display: none; gap: 6px; flex-wrap: wrap; }
  .emoji-btn { font-size: 1.1em; padding: 2px 6px; cursor: pointer; background: #111; border: 1px solid #444; border-radius: 6px; }
  .emoji-btn:hover { background: #222; }
    /* Threaded DM styles */
    .dm-thread { margin-bottom: 16px; border-left: 3px solid var(--theme-color); padding-left: 10px; }
    .dm-thread .message { margin-left: 0; }
    .dm-thread .reply-btn { margin-top: 5px; }
    .dm-thread .thread-replies { margin-left: 30px; border-left: 2px dashed #555; padding-left: 10px; }
    /* Hide Discord section by default */
    #discordSection { display: none; }
    /* Node sort controls */
    .nodeSortBar { margin-bottom: 10px; }
    .nodeSortBar label { margin-right: 8px; }
    .nodeSortBar select { background: #222; color: #fff; border: 1px solid var(--theme-color); border-radius: 4px; padding: 2px 8px; }
    /* Full width search bar for nodes */
    #nodeSearch { width: 100%; margin-bottom: 10px; font-size: 1em; padding: 6px; box-sizing: border-box; }
  /* UI Settings panel: fixed overlay */
  .settings-panel { display:none; position:fixed; top:0; right:0; bottom:0; width:min(90vw,900px); background:var(--bg-panel); border-left:2px solid var(--theme-color); z-index:50000; overflow-y:auto; padding:24px; box-shadow:-4px 0 30px rgba(0,0,0,0.7); transition:transform 0.3s ease; }
  .settings-panel.open { display:block; }
  .settings-panel .sticky-actions { position:sticky; bottom:0; background:#111; padding:12px 0 6px; z-index:1; }
  .settings-panel .settings-two-col { display:grid; grid-template-columns:1fr 1fr; gap:0 32px; }
  .settings-panel .settings-two-col > div { min-width:0; }
  @media (max-width:768px) { .settings-panel { width:100vw; } .settings-panel .settings-two-col { grid-template-columns:1fr; } }
  .settings-panel h3 { color:var(--theme-color); margin:16px 0 8px; font-size:1em; }
  #applySettingsBtn { background:var(--theme-color); color:#000; border:none; padding:10px 28px; border-radius:6px; font-weight:bold; font-size:1em; cursor:pointer; transition:background 0.15s,transform 0.1s; }
  #applySettingsBtn:hover { filter:brightness(1.15); transform:scale(1.02); }
  #applySettingsBtn:active { transform:scale(0.98); }
  .settings-overlay { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.5); z-index:49999; }
  .settings-overlay.open { display:block; }
    /* Timezone selector */
    #timezoneSelect { margin-left: 10px; }
  /* Footer link bottom right (version only) */
  .footer-right-link { position: fixed; bottom: 10px; right: 10px; z-index: 10000; text-align: right; }
  /* Centered footer bar for Support + Bug buttons */
  .footer-center-bar { position: fixed; bottom: 10px; left: 50%; transform: translateX(-50%); z-index: 10000; display: flex; gap: 8px; align-items: center; justify-content: center; }
  .footer-center-bar .btnlink { display:inline-block; color:#fff; text-decoration:none; font-weight:bold; padding:6px 10px; border:1px solid var(--theme-color); border-radius:6px; white-space:nowrap; text-align:center; cursor:pointer; font-size:0.85em; }
  .footer-center-bar .btnlink:hover { filter:brightness(1.2); }
  /* Node map panel */
  #nodeMapPanel { margin: 20px; }
  #nodeMapPanel .panel-body { overflow: hidden; }
  #nodeMapPanel.collapsed .panel-body { display: none; }
  #nodeMap { width: 100%; height: 400px; background: var(--bg-input); border-radius: 6px; position: relative; }
  /* Shortname labels on map markers */
  .leaflet-marker-label { background: rgba(0,0,0,0.75); color: #fff; font-size: 11px; padding: 1px 5px; border-radius: 3px; white-space: nowrap; border: 1px solid var(--theme-color); }
  /* Mini DM box floating over the map */
  #mapDmBox { display:none; position:absolute; bottom:12px; left:50%; transform:translateX(-50%); z-index:10001; background:var(--bg-panel); border:2px solid var(--theme-color); border-radius:10px; padding:12px 16px; min-width:280px; max-width:90%; box-shadow:0 4px 20px rgba(0,0,0,0.6); }
  #mapDmBox .mapDm-header { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; }
  #mapDmBox .mapDm-header h4 { margin:0; color:var(--theme-color); font-size:0.95em; }
  #mapDmBox .mapDm-header button { background:none; border:none; color:#aaa; font-size:1.2em; cursor:pointer; }
  #mapDmBox textarea { width:100%; min-height:48px; background:var(--bg-input); color:var(--text-primary); border:1px solid #444; border-radius:6px; padding:6px 8px; font-size:0.9em; resize:vertical; box-sizing:border-box; }
  #mapDmBox .mapDm-send { margin-top:6px; background:var(--theme-color); color:#000; border:none; padding:6px 18px; border-radius:6px; font-weight:bold; cursor:pointer; }
  #mapDmBox .mapDm-send:hover { filter:brightness(0.85); }
  /* Draggable sections — flex layout for side-by-side */
  #sortableContainer { display: flex; flex-wrap: wrap; align-items: stretch; }
  #sortableContainer > div { position: relative; box-sizing: border-box; }
  /* Map and Send side by side at half width */
  #sortableContainer > div[data-section="nodeMapPanel"],
  #sortableContainer > div[data-section="sendForm"] { flex: 1 1 50%; min-width: 320px; display: flex; flex-direction: column; }
  #sortableContainer > div[data-section="nodeMapPanel"] > .lcars-panel,
  #sortableContainer > div[data-section="sendForm"] > .lcars-panel { flex: 1; display: flex; flex-direction: column; }
  #sortableContainer > div[data-section="sendForm"] > .lcars-panel > form { flex: 1; display: flex; flex-direction: column; }
  /* Full width for three-col and discord */
  #sortableContainer > div[data-section="threeCol"],
  #sortableContainer > div[data-section="discordSection"] { flex: 1 1 100%; }
  /* v0.7.2.3: Traffic Monitor is full width ("double wide") and sits above the
     map/send row by default; still draggable/hideable like every other box. */
  #sortableContainer > div[data-section="trafficMonitor"] { flex: 1 1 100%; }
  #trafficMonitorPanel { margin: 20px 20px 0 20px; }
  /* Resizable panels — only on panels that handle overflow safely (not the map) */
  #sendForm { resize: horizontal; overflow: auto; }
  .three-col .lcars-panel { resize: horizontal; overflow: auto; }
  #discordSection { resize: horizontal; overflow: auto; }
  /* Section hide button */
  .section-hide-btn { background:none; border:1px solid #666; color:#aaa; font-size:0.85em; cursor:pointer; border-radius:4px; padding:1px 7px; margin-left:6px; }
  .section-hide-btn:hover { color:#f66; border-color:#f66; }
  @media (max-width: 600px) {
    #nodeMap { height: 280px; }
    .masthead { flex-direction: column; text-align: center; }
    .masthead-actions { justify-content: center; }
    .footer-center-bar { flex-direction: row; gap: 4px; bottom: 50px; }
    .footer-left-link { bottom: auto; top: auto; }
    #sendForm { margin: 10px; padding: 12px; resize: none; }
    .three-col { margin: 10px; gap: 12px; }
    .three-col .lcars-panel { resize: none; }
    #discordSection { resize: none; }
    #sortableContainer > div[data-section="nodeMapPanel"],
    #sortableContainer > div[data-section="sendForm"] { flex: 1 1 100%; min-width: 0; }
  }
  .drag-handle { cursor: grab; display: inline-block; margin-right: 8px; color: #666; font-size: 1.1em; user-select: none; vertical-align: middle; }
  .drag-handle:hover { color: var(--theme-color); }
  .sortable-ghost { opacity: 0.4; }
  .sortable-chosen { box-shadow: 0 0 12px var(--theme-color); }
  .footer-right-link .btnlink { display:inline-block; color: var(--theme-color); text-decoration: none; font-weight: bold; background: #111; padding: 6px 10px; border: 1px solid var(--theme-color); border-radius: 6px; white-space: pre-line; text-align: center; }
  .footer-right-link .btnlink:hover { background: var(--theme-color); color: #000; }
  /* Footer UI Settings button bottom left */
  .footer-left-link { position: fixed; bottom: 10px; left: 10px; z-index: 10000; text-align: left; }
  .footer-left-link .btnlink { display:inline-block; color: var(--theme-color); text-decoration: none; font-weight: bold; background: #111; padding: 6px 10px; border: 1px solid var(--theme-color); border-radius: 6px; white-space: pre-line; text-align: center; cursor: pointer; }
  .footer-left-link .btnlink:hover { background: var(--theme-color); color: #000; }
    /* Suffix chip */
    .suffix-chip { background:#111; color: var(--theme-color); border:1px solid var(--theme-color); padding:6px 10px; border-radius:6px; display:inline-block; }
    /* Modal overlay for Commands */
    .modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.7); z-index: 60000; display: none; align-items: center; justify-content: center; }
    .modal-content { background:#111; border:2px solid var(--theme-color); border-radius:10px; width: 80vw; max-width: 1000px; max-height: 80vh; overflow:auto; box-shadow: 0 0 20px rgba(0,0,0,0.6); }
    .modal-header { display:flex; align-items:center; justify-content: space-between; padding:10px 14px; background:#222; border-bottom:2px solid var(--theme-color); }
    .modal-header h3 { margin:0; color: var(--theme-color); }
    .modal-close { background:#222; color:#fff; border:1px solid var(--theme-color); border-radius:4px; padding:4px 8px; cursor:pointer; }
    .modal-body { padding: 10px 14px; }
    .commands-table { width:100%; border-collapse: collapse; }
    .commands-table th { text-align:left; padding:8px 10px; background:#222; border-bottom:2px solid var(--theme-color); }
    .commands-table td { padding:8px 10px; border-bottom:1px solid #333; }
    .commands-table code { color:#0ff; }
  /* Masthead logo above Send a Message */
  .masthead { display:flex; flex-wrap:wrap; align-items:center; justify-content: space-between; gap: 16px; margin: 20px 20px 0 20px; }
  .masthead .logo-wrap { position: relative; display: inline-block; flex: 0 0 auto; }
  .masthead img { width: clamp(140px, 20vw, 260px); height:auto; display:block; }
  /* Logo overlay — fixed color, NOT affected by theme/color settings */
  .masthead .logo-overlay { position: absolute; inset: 0; background: #ffa500; opacity: 0.35; pointer-events: none; }
  .masthead-actions { display:flex; flex-wrap:wrap; align-items:center; justify-content:flex-end; gap: 10px; margin-left: auto; }
  .masthead-actions button { background: #222; color: var(--theme-color); padding: 8px 12px; border:1px solid var(--theme-color); border-radius: 4px; font-weight: bold; cursor:pointer; font-size: 0.95em; }
  .masthead-actions a { background: var(--theme-color); color: #000; padding: 8px 12px; text-decoration: none; border-radius: 4px; font-weight: bold; font-size: 0.95em; border: 1px solid var(--theme-color); }
  .masthead-actions button:hover, .masthead-actions a:hover { filter: brightness(0.9); }
  /* v0.7.2.2: emergency alert flashing box (sits between logo and actions) */
  #emergencyAlertBox { flex: 1 1 auto; max-width: 420px; margin: 0 auto; text-align: center; cursor: pointer;
    background: #b00000; color: #fff; border: 3px solid #ff5252; border-radius: 10px; padding: 10px 16px;
    box-shadow: 0 0 18px 4px rgba(255,0,0,0.6); animation: emrgFlash 1s steps(1,end) infinite; user-select: none; }
  #emergencyAlertBox .emrg-icon { font-size: 1.5em; vertical-align: middle; margin-right: 8px; }
  #emergencyAlertBox .emrg-text { font-size: 1.15em; font-weight: 900; letter-spacing: 1px; vertical-align: middle; }
  #emergencyAlertBox #emergencyAlertCount { margin-left: 6px; }
  #emergencyAlertBox .emrg-sub { display: block; font-size: 0.72em; opacity: 0.9; margin-top: 2px; }
  @keyframes emrgFlash {
    0%   { background: #b00000; box-shadow: 0 0 18px 4px rgba(255,0,0,0.6); }
    50%  { background: #ff1a1a; box-shadow: 0 0 28px 10px rgba(255,0,0,0.95); }
    100% { background: #b00000; box-shadow: 0 0 18px 4px rgba(255,0,0,0.6); }
  }
  @media (max-width: 768px) {
    .masthead { flex-direction: column; align-items: flex-start; }
    .masthead-actions { width: 100%; justify-content: flex-start; }
    #emergencyAlertBox { width: 100%; max-width: none; }
  }
  /* Content flows naturally; no offset needed */
  #appRoot { padding-top: 0; }
  </style>

  <script>
    // --- Mark as Read/Unread State ---
    // Ensure logo tint overlay is clipped to the logo shape
    document.addEventListener('DOMContentLoaded', function(){
      const logo = document.getElementById('mastheadLogo');
      const overlay = document.querySelector('.masthead .logo-overlay');
      function applyLogoMask(){
        if (!logo || !overlay) return;
        const url = getComputedStyle(logo).getPropertyValue('content'); // placeholder
        // Use the logo src as mask
        const src = logo.getAttribute('src');
        if (src) {
          overlay.style.webkitMaskImage = `url(${src})`;
          overlay.style.maskImage = `url(${src})`;
          overlay.style.webkitMaskSize = 'contain';
          overlay.style.maskSize = 'contain';
          overlay.style.webkitMaskRepeat = 'no-repeat';
          overlay.style.maskRepeat = 'no-repeat';
          overlay.style.webkitMaskPosition = 'center';
          overlay.style.maskPosition = 'center';
        }
      }
      if (logo.complete) applyLogoMask();
      else logo.addEventListener('load', applyLogoMask);
    });
    function togglePanel(btn) {
      const panel = btn.closest('.lcars-panel');
      const body = panel.querySelector('.panel-body');
      if (!body) return;
      const isHidden = body.style.display === 'none';
      body.style.display = isHidden ? '' : 'none';
      btn.textContent = isHidden ? 'Collapse' : 'Expand';
    }

    let readDMs = JSON.parse(localStorage.getItem("readDMs") || "[]");
    let readChannels = JSON.parse(localStorage.getItem("readChannels") || "{}");

    function saveReadDMs() {
      localStorage.setItem("readDMs", JSON.stringify(readDMs));
    }
    function saveReadChannels() {
      localStorage.setItem("readChannels", JSON.stringify(readChannels));
    }
    function markDMAsRead(ts) {
      if (!readDMs.includes(ts)) {
        readDMs.push(ts);
        saveReadDMs();
        fetchMessagesAndNodes();
      }
    }
    function markAllDMsAsRead() {
      if (!confirm("Are you sure you want to mark ALL direct messages as read?")) return;
      let dms = allMessages.filter(m => m.direct);
      readDMs = dms.map(m => m.timestamp);
      saveReadDMs();
      fetchMessagesAndNodes();
    }
    function markChannelAsRead(channelIdx) {
      if (!confirm("Are you sure you want to mark ALL messages in this channel as read?")) return;
      const key = String(channelIdx);
      let msgs = allMessages.filter(m => !m.direct && m.channel_idx != null && String(m.channel_idx) === key);
      if (!readChannels) readChannels = {};
      readChannels[key] = msgs.map(m => m.timestamp);
      saveReadChannels();
      fetchMessagesAndNodes();
    }
    function isDMRead(ts) {
      return readDMs.includes(ts);
    }
    function isChannelMsgRead(ts, channelIdx) {
      const key = String(channelIdx);
      return readChannels && readChannels[key] && readChannels[key].includes(ts);
    }

    // --- Ticker Dismissal State ---
    function loadDismissedSet() {
      try { return JSON.parse(localStorage.getItem('tickerDismissedSet') || '[]'); } catch(e) { return []; }
    }
    function saveDismissedSet(arr) {
      // keep it from growing forever
      const trimmed = arr.slice(-200);
      localStorage.setItem('tickerDismissedSet', JSON.stringify(trimmed));
    }
    function setTickerDismissed(ts) {
      const set = loadDismissedSet();
      if (!set.includes(ts)) { set.push(ts); saveDismissedSet(set); }
    }
    function isTickerDismissed(ts) {
      const set = loadDismissedSet();
      return set.includes(ts);
    }

    // --- Timezone Offset State ---
    function getTimezoneOffset() {
      let tz = localStorage.getItem("meshtastic_ui_tz_offset");
      if (tz === null || isNaN(Number(tz))) return 0;
      return Number(tz);
    }
    function setTimezoneOffset(val) {
      localStorage.setItem("meshtastic_ui_tz_offset", String(val));
    }

    // Globals for reply targets
    var lastDMTarget = null;
    var lastChannelTarget = null;
    var lastChannelNetwork = null;
    let allNodes = [];
    let allMessages = [];
    // --- Emoji helpers ---
    const COMMON_EMOJIS = ["👍","❤️","😂","🔥","🎉","🙏","✅","❓","👏","😮","👀","💡","📍","🆘"];

    function setReactState(btn, state) {
      if (!btn) return;
      btn.classList.remove('sending','sent','error');
      btn.disabled = false;
      if (state === 'sending') {
        btn.disabled = true;
        btn.classList.add('sending');
        btn.textContent = 'Sending…';
      } else if (state === 'sent') {
        btn.classList.add('sent');
        btn.textContent = 'Sent ✓';
      } else if (state === 'error') {
        btn.classList.add('error');
        btn.textContent = 'Failed ✖';
      } else {
        btn.textContent = 'React';
      }
    }

    function handleReactSend(reactBtn, picker, sendFn) {
      try {
        if (reactBtn && reactBtn.disabled) return;
        setReactState(reactBtn, 'sending');
        if (picker) picker.style.display = 'none';
        Promise.resolve().then(() => sendFn())
          .then(() => {
            setReactState(reactBtn, 'sent');
            setTimeout(() => setReactState(reactBtn, 'idle'), 1000);
          })
          .catch(err => {
            console.error(err);
            setReactState(reactBtn, 'error');
            setTimeout(() => setReactState(reactBtn, 'idle'), 1200);
            alert('Failed to send reaction: ' + (err && err.message ? err.message : err));
          });
      } catch (e) {
        console.error(e);
        setReactState(reactBtn, 'error');
        setTimeout(() => setReactState(reactBtn, 'idle'), 1200);
      }
    }

    function renderEmojiPicker(container, onSelect) {
      container.innerHTML = "";
      COMMON_EMOJIS.forEach(e => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'emoji-btn';
        b.textContent = e;
        b.onclick = () => { onSelect(e); container.style.display = 'none'; };
        container.appendChild(b);
      });
      // Add a small close control
      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'emoji-btn';
      close.textContent = '✖';
      close.title = 'Close';
      close.onclick = () => { container.style.display = 'none'; };
      container.appendChild(close);
    }

    async function sendEmojiDirect(nodeId, emoji) {
      try {
        const res = await fetch('/send', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: emoji, node_id: nodeId, direct: true })
        });
        const j = await res.json();
        if (j.status !== 'sent') throw new Error(j.message || 'Failed');
        fetchMessagesAndNodes();
      } catch(e) { alert('Failed to send reaction: ' + e.message); }
    }

    async function sendEmojiChannel(channelIdx, emoji) {
      try {
        const res = await fetch('/send', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: emoji, channel_index: channelIdx, direct: false })
        });
        const j = await res.json();
        if (j.status !== 'sent') throw new Error(j.message || 'Failed');
        fetchMessagesAndNodes();
      } catch(e) { alert('Failed to send reaction: ' + e.message); }
    }

    function quickSendEmojiFromForm(emoji) {
      // Insert emoji into the message box at the cursor position, do not auto-send
      const ta = document.getElementById('messageBox');
      if (!ta) return;
      const start = ta.selectionStart ?? ta.value.length;
      const end = ta.selectionEnd ?? ta.value.length;
      const insert = emoji + ' ';
      ta.value = ta.value.slice(0, start) + insert + ta.value.slice(end);
      const newPos = start + insert.length;
      ta.selectionStart = ta.selectionEnd = newPos;
      ta.focus();
      updateCharCounter();
    }
    let lastMessageTimestamp = null;
    let tickerTimeout = null;
    let tickerLastShownTimestamp = null;
    let nodeGPSInfo = """ + node_gps_info_json + """;
    let myGPS = """ + my_gps_json + """;
    // Override myGPS with manual lat/lon from UI settings if set
    function getEffectiveMyGPS() {
      if (uiSettings.myLat !== '' && uiSettings.myLon !== '' && uiSettings.myLat != null && uiSettings.myLon != null) {
        return { lat: parseFloat(uiSettings.myLat), lon: parseFloat(uiSettings.myLon) };
      }
      return myGPS;
    }

    // --- Node Sorting ---
    let nodeSortKey = localStorage.getItem("nodeSortKey") || "name";
    let nodeSortDir = localStorage.getItem("nodeSortDir") || "asc";

    function setNodeSort(key, dir) {
      nodeSortKey = key;
      nodeSortDir = dir;
      localStorage.setItem("nodeSortKey", key);
      localStorage.setItem("nodeSortDir", dir);
      updateNodesUI(allNodes, false);
    }

    function compareNodes(a, b) {
      // Favorites always first
      const aFav = isFavoriteNode(a.id) ? 0 : 1;
      const bFav = isFavoriteNode(b.id) ? 0 : 1;
      if (aFav !== bFav) return aFav - bFav;
      // Helper for null/undefined
      function safe(v) { return v === undefined || v === null ? "" : v; }
      // For distance, use haversine if both have GPS, else sort GPS-enabled first
      if (nodeSortKey === "distance") {
        let aGPS = nodeGPSInfo[String(a.id)];
        let bGPS = nodeGPSInfo[String(b.id)];
        let aHas = aGPS && aGPS.lat != null && aGPS.lon != null;
        let bHas = bGPS && bGPS.lat != null && bGPS.lon != null;
        if (!aHas && !bHas) return 0;
        if (aHas && !bHas) return -1;
        if (!aHas && bHas) return 1;
        let distA = calcDistance(myGPS.lat, myGPS.lon, aGPS.lat, aGPS.lon);
        let distB = calcDistance(myGPS.lat, myGPS.lon, bGPS.lat, bGPS.lon);
        return (distA - distB) * (nodeSortDir === "asc" ? 1 : -1);
      }
      if (nodeSortKey === "gps") {
        let aGPS = nodeGPSInfo[String(a.id)];
        let bGPS = nodeGPSInfo[String(b.id)];
        let aHas = aGPS && aGPS.lat != null && aGPS.lon != null;
        let bHas = bGPS && bGPS.lat != null && bGPS.lon != null;
        if (aHas && !bHas) return nodeSortDir === "asc" ? -1 : 1;
        if (!aHas && bHas) return nodeSortDir === "asc" ? 1 : -1;
        return 0;
      }
      if (nodeSortKey === "name") {
        let cmp = safe(a.shortName).localeCompare(safe(b.shortName), undefined, {sensitivity:"base"});
        return cmp * (nodeSortDir === "asc" ? 1 : -1);
      }
      if (nodeSortKey === "beacon") {
        let aGPS = nodeGPSInfo[String(a.id)];
        let bGPS = nodeGPSInfo[String(b.id)];
        let aTime = aGPS && aGPS.beacon_time ? Date.parse(aGPS.beacon_time.replace(" UTC","Z")) : 0;
        let bTime = bGPS && bGPS.beacon_time ? Date.parse(bGPS.beacon_time.replace(" UTC","Z")) : 0;
        return (bTime - aTime) * (nodeSortDir === "asc" ? -1 : 1);
      }
      if (nodeSortKey === "hops") {
        let aGPS = nodeGPSInfo[String(a.id)];
        let bGPS = nodeGPSInfo[String(b.id)];
        let aH = aGPS && aGPS.hops != null ? aGPS.hops : 99;
        let bH = bGPS && bGPS.hops != null ? bGPS.hops : 99;
        return (aH - bH) * (nodeSortDir === "asc" ? 1 : -1);
      }
      return 0;
    }

    // Haversine formula (km)
    function calcDistance(lat1, lon1, lat2, lon2) {
      if (
        lat1 == null || lon1 == null ||
        lat2 == null || lon2 == null
      ) return 99999;
      let toRad = x => x * Math.PI / 180;
      let R = 6371;
      let dLat = toRad(lat2 - lat1);
      let dLon = toRad(lon2 - lon1);
      let a = Math.sin(dLat/2) * Math.sin(dLat/2) +
              Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) *
              Math.sin(dLon/2) * Math.sin(dLon/2);
      let c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1-a));
      return R * c;
    }

    // --- UI Settings State ---
    let uiSettings = {
      themeColor: "#ffa500",
      hueRotateEnabled: false,
      hueRotateSpeed: 10,
      mapStyle: "carto-light",
      soundEnabled: true,
      soundVolume: 0.7,
      soundType: "two-tone",
      soundTypeDm: "two-tone",
      soundTypeChannel: "two-tone",
      soundURL: "",
      customSounds: {},
      nodeSounds: {},
      colorMap: "#ffa500",
      colorSend: "#ffa500",
      colorDm: "#ffa500",
      colorChannel: "#ffa500",
      colorNodes: "#ffa500",
      colorDiscord: "#ffa500",
      myLat: "",
      myLon: "",
      channelNames: {},
      bgMeshEnabled: true,
      bgMeshSpeed: 1.0,
      bgMeshColor: "#ffa500",
      bgMeshThickness: 2.0,
      bgPanelOpacity: 0.65
    };
    let hueRotateInterval = null;
    let currentHue = 0;
    let seenMessageTimestamps = new Set();
    let initialLoadDone = false;

    // --- Favorites & Custom Node Names ---
    function getFavoriteNodes() {
      try { return JSON.parse(localStorage.getItem('meshapi_favorite_nodes') || '[]'); } catch(e) { return []; }
    }
    function setFavoriteNodes(arr) {
      localStorage.setItem('meshapi_favorite_nodes', JSON.stringify(arr));
    }
    function toggleFavoriteNode(nodeId) {
      let favs = getFavoriteNodes();
      const nid = String(nodeId);
      if (favs.includes(nid)) favs = favs.filter(f => f !== nid);
      else favs.push(nid);
      setFavoriteNodes(favs);
      updateNodesUI(allNodes, false);
    }
    function isFavoriteNode(nodeId) {
      return getFavoriteNodes().includes(String(nodeId));
    }
    function getCustomNodeNames() {
      try { return JSON.parse(localStorage.getItem('meshapi_custom_node_names') || '{}'); } catch(e) { return {}; }
    }
    function setCustomNodeName(nodeId, name) {
      let names = getCustomNodeNames();
      if (name && name.trim()) names[String(nodeId)] = name.trim();
      else delete names[String(nodeId)];
      localStorage.setItem('meshapi_custom_node_names', JSON.stringify(names));
      updateNodesUI(allNodes, false);
    }
    function getCustomNodeName(nodeId) {
      return (getCustomNodeNames())[String(nodeId)] || '';
    }
    function promptCustomNodeName(nodeId, currentName) {
      const name = prompt('Set a custom name for this node (leave blank to clear):', currentName || '');
      if (name !== null) setCustomNodeName(nodeId, name);
    }

    // --- Built-in notification sounds using Web Audio API ---
    let audioCtx = null;
    function getAudioCtx() {
      if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      return audioCtx;
    }
    function playTone(ctx, freq, startTime, duration, vol, type) {
      const g = ctx.createGain();
      g.connect(ctx.destination);
      g.gain.setValueAtTime(vol * 0.3, startTime);
      g.gain.exponentialRampToValueAtTime(0.001, startTime + duration);
      const o = ctx.createOscillator();
      o.type = type || 'sine';
      o.frequency.setValueAtTime(freq, startTime);
      o.connect(g);
      o.start(startTime);
      o.stop(startTime + duration);
    }
    // Sound: Two-tone beep (original)
    function playBeepTwoTone(vol) {
      try {
        const ctx = getAudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        playTone(ctx, 880, ctx.currentTime, 0.15, vol, 'sine');
        playTone(ctx, 1320, ctx.currentTime + 0.15, 0.4, vol, 'sine');
      } catch (e) { console.warn('Sound failed:', e); }
    }
    // Sound: Triple chirp
    function playTripleChirp(vol) {
      try {
        const ctx = getAudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        playTone(ctx, 1200, ctx.currentTime, 0.1, vol, 'sine');
        playTone(ctx, 1500, ctx.currentTime + 0.12, 0.1, vol, 'sine');
        playTone(ctx, 1800, ctx.currentTime + 0.24, 0.15, vol, 'sine');
      } catch (e) { console.warn('Sound failed:', e); }
    }
    // Sound: Alert chime
    function playAlertChime(vol) {
      try {
        const ctx = getAudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        playTone(ctx, 523, ctx.currentTime, 0.2, vol, 'triangle');
        playTone(ctx, 659, ctx.currentTime + 0.2, 0.2, vol, 'triangle');
        playTone(ctx, 784, ctx.currentTime + 0.4, 0.3, vol, 'triangle');
      } catch (e) { console.warn('Sound failed:', e); }
    }
    // Sound: Sonar ping
    function playSonarPing(vol) {
      try {
        const ctx = getAudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        const g = ctx.createGain();
        g.connect(ctx.destination);
        g.gain.setValueAtTime(vol * 0.4, ctx.currentTime);
        g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.8);
        const o = ctx.createOscillator();
        o.type = 'sine';
        o.frequency.setValueAtTime(1000, ctx.currentTime);
        o.frequency.exponentialRampToValueAtTime(500, ctx.currentTime + 0.8);
        o.connect(g);
        o.start(ctx.currentTime);
        o.stop(ctx.currentTime + 0.8);
      } catch (e) { console.warn('Sound failed:', e); }
    }
    // Sound: Radio blip
    function playRadioBlip(vol) {
      try {
        const ctx = getAudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        playTone(ctx, 600, ctx.currentTime, 0.08, vol, 'square');
        playTone(ctx, 800, ctx.currentTime + 0.1, 0.08, vol, 'square');
      } catch (e) { console.warn('Sound failed:', e); }
    }

    const builtinSounds = {
      'two-tone': playBeepTwoTone,
      'triple-chirp': playTripleChirp,
      'alert-chime': playAlertChime,
      'sonar-ping': playSonarPing,
      'radio-blip': playRadioBlip
    };

    function playSoundByType(type, vol) {
      // Check custom sounds library first (type starts with 'custom:')
      if (type && type.startsWith('custom:')) {
        const customName = type.slice(7);
        const customData = (uiSettings.customSounds || {})[customName];
        if (customData) {
          const audio = new Audio(customData);
          audio.volume = vol;
          audio.play().catch(e => console.warn('Custom sound play blocked:', e));
          return;
        }
      }
      // Legacy single custom sound
      if (type === 'custom' && uiSettings.soundURL) {
        let audio = document.getElementById('incomingSound');
        if (audio && audio.src) {
          audio.volume = vol;
          audio.currentTime = 0;
          audio.play().catch(e => console.warn('Sound play blocked:', e));
        }
      } else if (builtinSounds[type]) {
        builtinSounds[type](vol);
      } else {
        playBeepTwoTone(vol);
      }
    }
    function getSoundOptionsList() {
      const opts = [
        { value: 'two-tone', label: 'Two-Tone Beep' },
        { value: 'triple-chirp', label: 'Triple Chirp' },
        { value: 'alert-chime', label: 'Alert Chime' },
        { value: 'sonar-ping', label: 'Sonar Ping' },
        { value: 'radio-blip', label: 'Radio Blip' }
      ];
      Object.keys(uiSettings.customSounds || {}).forEach(name => {
        opts.push({ value: 'custom:' + name, label: '🎵 ' + name });
      });
      return opts;
    }
    function populateSoundSelect(selEl, selectedVal) {
      const prev = selEl.value;
      selEl.innerHTML = '';
      getSoundOptionsList().forEach(o => {
        const opt = document.createElement('option');
        opt.value = o.value; opt.textContent = o.label;
        selEl.appendChild(opt);
      });
      selEl.value = selectedVal || prev || 'two-tone';
      if (!selEl.value) selEl.value = 'two-tone';
    }
    function refreshAllSoundSelects() {
      const ids = ['soundTypeSelect','soundTypeDmSelect','soundTypeChannelSelect'];
      ids.forEach(id => {
        const el = document.getElementById(id);
        if (el) populateSoundSelect(el, el.value);
      });
      // Refresh per-node sound dropdowns too
      document.querySelectorAll('#nodeSoundEntries .node-sound-type').forEach(sel => {
        populateSoundSelect(sel, sel.value);
      });
    }
    function renderCustomSoundsLibrary() {
      const container = document.getElementById('customSoundsLibrary');
      if (!container) return;
      container.innerHTML = '';
      const cs = uiSettings.customSounds || {};
      Object.keys(cs).forEach(name => {
        const row = document.createElement('div');
        row.style.cssText = 'display:flex;gap:6px;align-items:center;margin-bottom:4px;';
        const label = document.createElement('span');
        label.textContent = '🎵 ' + name;
        label.style.cssText = 'flex:1;color:#ccc;font-size:0.85em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
        const testBtn = document.createElement('button');
        testBtn.textContent = '▶'; testBtn.title = 'Test';
        testBtn.style.cssText = 'background:#333;color:#fff;border:1px solid #555;border-radius:4px;padding:2px 8px;cursor:pointer;font-size:0.85em;';
        testBtn.onclick = () => { const vol = parseFloat(document.getElementById('soundVolume').value)||0.7; playSoundByType('custom:'+name, vol); };
        const delBtn = document.createElement('button');
        delBtn.textContent = '✕'; delBtn.title = 'Remove';
        delBtn.style.cssText = 'background:#611;color:#fff;border:1px solid #933;border-radius:4px;padding:2px 8px;cursor:pointer;font-size:0.85em;';
        delBtn.onclick = () => { delete uiSettings.customSounds[name]; saveUISettings(); renderCustomSoundsLibrary(); refreshAllSoundSelects(); };
        row.appendChild(label); row.appendChild(testBtn); row.appendChild(delBtn);
        container.appendChild(row);
      });
      if (Object.keys(cs).length === 0) {
        container.innerHTML = '<p style="color:#666;font-size:0.8em;margin:0;">No custom sounds uploaded yet.</p>';
      }
    }
    function uploadCustomSound() {
      const fileInput = document.getElementById('customSoundUpload');
      if (!fileInput || !fileInput.files.length) { alert('Please select an audio file first.'); return; }
      const file = fileInput.files[0];
      const name = file.name.replace(/\\.[^.]+$/, '');
      if (!uiSettings.customSounds) uiSettings.customSounds = {};
      // Convert to base64 data URL for persistence in localStorage
      const reader = new FileReader();
      reader.onload = function(e) {
        uiSettings.customSounds[name] = e.target.result;
        saveUISettings();
        renderCustomSoundsLibrary();
        refreshAllSoundSelects();
        fileInput.value = '';
      };
      reader.readAsDataURL(file);
    }

    function playIncomingSound(isDm, nodeId) {
      if (!uiSettings.soundEnabled) return;
      const vol = uiSettings.soundVolume || 0.7;
      // Per-node override
      if (nodeId && uiSettings.nodeSounds && uiSettings.nodeSounds[String(nodeId)]) {
        playSoundByType(uiSettings.nodeSounds[String(nodeId)], vol);
        return;
      }
      // Per-type sound
      if (isDm) {
        playSoundByType(uiSettings.soundTypeDm || uiSettings.soundType || 'two-tone', vol);
      } else {
        playSoundByType(uiSettings.soundTypeChannel || uiSettings.soundType || 'two-tone', vol);
      }
    }

    function testSelectedSound() {
      const sel = document.getElementById('soundTypeSelect');
      const vol = parseFloat(document.getElementById('soundVolume').value) || 0.7;
      const type = sel ? sel.value : 'two-tone';
      playSoundByType(type, vol);
    }
    function testSoundSelect(selId) {
      const sel = document.getElementById(selId);
      const vol = parseFloat(document.getElementById('soundVolume').value) || 0.7;
      const type = sel ? sel.value : 'two-tone';
      playSoundByType(type, vol);
    }

    function checkForNewMessages(messages) {
      if (!initialLoadDone) {
        messages.forEach(m => seenMessageTimestamps.add(m.timestamp));
        initialLoadDone = true;
        return;
      }
      let latestNewMsg = null;
      messages.forEach(m => {
        if (!seenMessageTimestamps.has(m.timestamp)) {
          seenMessageTimestamps.add(m.timestamp);
          if (m.node !== 'WebUI' && m.node !== 'Discord' && m.node !== 'Twilio' &&
              m.node !== 'DiscordPoll') {
            playIncomingSound(!!m.direct, m.node_id);
            latestNewMsg = m;
          }
        }
      });
      // For the most recent new message, fly map to sender and open reply UI
      try {
        if (latestNewMsg && latestNewMsg.node_id) {
          let nid = String(latestNewMsg.node_id);
          // Fly to the node on map if it has a marker
          if (nodeMarkerLookup[nid]) {
            flyToNode(nid);
          }
          // Open reply box: DM box on map for DMs, or scroll to send form for channels
          if (latestNewMsg.direct) {
            let node = allNodes.find(n => String(n.id) === nid);
            let shortName = node ? (node.shortName || nid) : nid;
            openMapDm(nid, shortName);
          }
        }
      } catch(e) { console.warn('Map fly/reply error:', e); }
    }

    function toggleMode(force) {
      // Legacy shim -> new tabbed Broadcast/Direct switcher (setSendMode).
      if (force === 'direct') setSendMode('direct');
      else if (force === 'broadcast') setSendMode('broadcast');
      else setSendMode(_sendMode === 'direct' ? 'broadcast' : 'direct');
    }

    document.addEventListener("DOMContentLoaded", function() {
      const netFilterEl = document.getElementById('nodeNetFilter');
      if (netFilterEl) {
        netFilterEl.addEventListener('change', function() { updateNodesUI(allNodes, false); });
      }
      const settingsBtn = document.getElementById('settingsFloatBtn');
      const settingsPanel = document.getElementById('settingsPanel');
      const settingsOverlay = document.getElementById('settingsOverlay');
  settingsPanel.classList.remove('open');
  settingsBtn.textContent = "Show UI Settings";
      function openSettings() {
        settingsPanel.classList.add('open');
        settingsOverlay.classList.add('open');
        settingsBtn.textContent = 'Hide UI Settings';
        updateSectionVisibilityCheckboxes();
      }
      function closeSettings() {
        settingsPanel.classList.remove('open');
        settingsOverlay.classList.remove('open');
        settingsBtn.textContent = 'Show UI Settings';
      }
      settingsBtn.addEventListener('click', function(e) {
        e.preventDefault();
        settingsPanel.classList.contains('open') ? closeSettings() : openSettings();
      });
      settingsOverlay.addEventListener('click', closeSettings);
      document.getElementById('nodeSearch').addEventListener('input', function() {
        filterNodes(this.value, false);
      });
      document.getElementById('destNodeSearch').addEventListener('input', function() {
        filterNodes(this.value, true);
      });

      // Node sort controls
      document.getElementById('nodeSortKey').addEventListener('change', function() {
        setNodeSort(this.value, nodeSortDir);
      });
      document.getElementById('nodeSortDir').addEventListener('change', function() {
        setNodeSort(nodeSortKey, this.value);
      });

      // --- UI Settings: Load from localStorage ---
      loadUISettings();

      // Set initial values in settings panel
      document.getElementById('uiColorPicker').value = uiSettings.themeColor;
      document.getElementById('hueRotateEnabled').checked = uiSettings.hueRotateEnabled;
      document.getElementById('hueRotateSpeed').value = uiSettings.hueRotateSpeed;
      document.getElementById('mapStyleSelect').value = uiSettings.mapStyle || 'carto-light';
      // Populate map style select
      (function() {
        const msel = document.getElementById('mapStyleSelect');
        msel.innerHTML = '';
        Object.keys(mapTileProviders).forEach(k => {
          const o = document.createElement('option');
          o.value = k; o.textContent = mapTileProviders[k].name;
          msel.appendChild(o);
        });
        msel.value = uiSettings.mapStyle || 'carto-light';
      })();
      // Populate offline map bounds from saved data
      (function() {
        const offData = getOfflineMapData();
        if (offData && offData.bounds) {
          document.getElementById('offlineMapNorth').value = offData.bounds.north;
          document.getElementById('offlineMapSouth').value = offData.bounds.south;
          document.getElementById('offlineMapWest').value = offData.bounds.west;
          document.getElementById('offlineMapEast').value = offData.bounds.east;
        }
      })();
      // Populate sound selects with built-in + custom sounds
      populateSoundSelect(document.getElementById('soundTypeSelect'), uiSettings.soundType || 'two-tone');
      populateSoundSelect(document.getElementById('soundTypeDmSelect'), uiSettings.soundTypeDm || 'two-tone');
      populateSoundSelect(document.getElementById('soundTypeChannelSelect'), uiSettings.soundTypeChannel || 'two-tone');
      // Render custom sounds library
      renderCustomSoundsLibrary();
      document.getElementById('soundEnabled').checked = uiSettings.soundEnabled !== false;
      document.getElementById('soundVolume').value = uiSettings.soundVolume || 0.7;
      document.getElementById('soundVolumeVal').textContent = Math.round((uiSettings.soundVolume || 0.7) * 100) + '%';
      // Render per-node sound entries
      renderNodeSoundEntries();
      // Set section color pickers
      document.getElementById('colorMapPicker').value = uiSettings.colorMap || '#ffa500';
      document.getElementById('colorSendPicker').value = uiSettings.colorSend || '#ffa500';
      document.getElementById('colorDmPicker').value = uiSettings.colorDm || '#ffa500';
      document.getElementById('colorChannelPicker').value = uiSettings.colorChannel || '#ffa500';
      document.getElementById('colorNodesPicker').value = uiSettings.colorNodes || '#ffa500';
      document.getElementById('colorDiscordPicker').value = uiSettings.colorDiscord || '#ffa500';
      // Set manual GPS fields
      document.getElementById('myLatInput').value = uiSettings.myLat || '';
      document.getElementById('myLonInput').value = uiSettings.myLon || '';
      // Populate channel names list
      populateChannelNamesList();

      // Apply settings on load
      applyThemeColor(uiSettings.themeColor);
      applySectionColors();
      if (uiSettings.hueRotateEnabled) startHueRotate(uiSettings.hueRotateSpeed);
      setIncomingSound(uiSettings.soundURL);
      // Mesh background controls
      document.getElementById('bgMeshEnabled').checked = uiSettings.bgMeshEnabled !== false;
      document.getElementById('bgMeshSpeed').value = uiSettings.bgMeshSpeed || 1.0;
      document.getElementById('bgMeshColor').value = uiSettings.bgMeshColor || '#ffa500';
      document.getElementById('bgMeshThickness').value = uiSettings.bgMeshThickness || 2.0;
      document.getElementById('bgPanelOpacity').value = (uiSettings.bgPanelOpacity != null ? uiSettings.bgPanelOpacity : 0.65);
      applyMeshBg();
      applyPanelOpacity();

      // Apply button
      document.getElementById('applySettingsBtn').addEventListener('click', function() {
        // Read values
        uiSettings.themeColor = document.getElementById('uiColorPicker').value;
        uiSettings.hueRotateEnabled = document.getElementById('hueRotateEnabled').checked;
        uiSettings.hueRotateSpeed = parseFloat(document.getElementById('hueRotateSpeed').value);
        // Map style
        uiSettings.mapStyle = document.getElementById('mapStyleSelect').value;
        // Sound settings
        uiSettings.soundEnabled = document.getElementById('soundEnabled').checked;
        uiSettings.soundVolume = parseFloat(document.getElementById('soundVolume').value);
        uiSettings.soundType = document.getElementById('soundTypeSelect').value;
        applyThemeColor(uiSettings.themeColor);
        if (uiSettings.hueRotateEnabled) {
          startHueRotate(uiSettings.hueRotateSpeed);
        } else {
          stopHueRotate();
        }
        setIncomingSound(uiSettings.soundURL);
        applyMapTileLayer();
        // DM / Channel sound types
        uiSettings.soundTypeDm = document.getElementById('soundTypeDmSelect').value;
        uiSettings.soundTypeChannel = document.getElementById('soundTypeChannelSelect').value;
        // Per-node sounds
        uiSettings.nodeSounds = collectNodeSoundEntries();
        // Section colors
        uiSettings.colorMap = document.getElementById('colorMapPicker').value;
        uiSettings.colorSend = document.getElementById('colorSendPicker').value;
        uiSettings.colorDm = document.getElementById('colorDmPicker').value;
        uiSettings.colorChannel = document.getElementById('colorChannelPicker').value;
        uiSettings.colorNodes = document.getElementById('colorNodesPicker').value;
        uiSettings.colorDiscord = document.getElementById('colorDiscordPicker').value;
        applySectionColors();
        // Mesh background
        uiSettings.bgMeshEnabled = document.getElementById('bgMeshEnabled').checked;
        uiSettings.bgMeshSpeed = parseFloat(document.getElementById('bgMeshSpeed').value);
        uiSettings.bgMeshColor = document.getElementById('bgMeshColor').value;
        uiSettings.bgMeshThickness = parseFloat(document.getElementById('bgMeshThickness').value);
        uiSettings.bgPanelOpacity = parseFloat(document.getElementById('bgPanelOpacity').value);
        applyMeshBg();
        applyPanelOpacity();
        // Manual GPS
        uiSettings.myLat = document.getElementById('myLatInput').value;
        uiSettings.myLon = document.getElementById('myLonInput').value;
        // Channel name overrides
        let chOverrides = {};
        document.querySelectorAll('#channelNamesList input[data-ch]').forEach(inp => {
          const ch = inp.getAttribute('data-ch');
          const v = inp.value.trim();
          if (v) chOverrides[ch] = v;
        });
        uiSettings.channelNames = chOverrides;
        // Save timezone offset
        setTimezoneOffset(document.getElementById('timezoneSelect').value);
        saveUISettings();
        fetchMessagesAndNodes();
      });

      // Set initial sort controls
      document.getElementById('nodeSortKey').value = nodeSortKey;
      document.getElementById('nodeSortDir').value = nodeSortDir;

      // Set timezone selector
      let tzSel = document.getElementById('timezoneSelect');
      let tz = getTimezoneOffset();
      tzSel.value = tz;

      // --- Init char/chunk counter ---
      initCharChunkCounter();

      // --- Init draggable sections ---
      initSortableLayout();
    });

    // --- UI Settings Functions ---
    function saveUISettings() {
      let settingsToSave = Object.assign({}, uiSettings);
      // Don't persist blob URLs (they're session-only)
      if (settingsToSave.soundURL && settingsToSave.soundURL.startsWith('blob:')) {
        settingsToSave.soundURL = '';
      }
      localStorage.setItem("meshtastic_ui_settings", JSON.stringify(settingsToSave));
    }
    function loadUISettings() {
      try {
        let s = localStorage.getItem("meshtastic_ui_settings");
        if (s) {
          let parsed = JSON.parse(s);
          Object.assign(uiSettings, parsed);
        }
      } catch (e) {}
    }
    function applyThemeColor(color) {
      document.documentElement.style.setProperty('--theme-color', color);
    }
    function applySectionColors() {
      const r = document.documentElement.style;
      r.setProperty('--color-map', uiSettings.colorMap || uiSettings.themeColor);
      r.setProperty('--color-send', uiSettings.colorSend || uiSettings.themeColor);
      r.setProperty('--color-dm', uiSettings.colorDm || uiSettings.themeColor);
      r.setProperty('--color-channel', uiSettings.colorChannel || uiSettings.themeColor);
      r.setProperty('--color-nodes', uiSettings.colorNodes || uiSettings.themeColor);
      r.setProperty('--color-discord', uiSettings.colorDiscord || uiSettings.themeColor);
    }
    function startHueRotate(speed) {
      stopHueRotate();
      hueRotateInterval = setInterval(function() {
        currentHue = (currentHue + 1) % 360;
        const sortable = document.getElementById('sortableContainer');
        if (sortable) sortable.style.filter = `hue-rotate(${currentHue}deg)`;
      }, Math.max(5, 1000 / Math.max(1, speed)));
    }
    function stopHueRotate() {
      if (hueRotateInterval) clearInterval(hueRotateInterval);
      hueRotateInterval = null;
      const sortable = document.getElementById('sortableContainer');
      if (sortable) sortable.style.filter = '';
      currentHue = 0;
    }

    // ------------------------------------------------------------------
    // v0.7.2.5: Mouse-reactive animated "mesh" grid background
    // ------------------------------------------------------------------
    // A field of points laid out on a loose grid drifts continuously and is
    // attracted toward the mouse, with lines drawn between nearby points to
    // form a warping mesh. Fully toggleable / speed- and color-adjustable from
    // the UI Settings panel.
    let meshBg = {
      canvas: null, ctx: null, raf: null, points: [], w: 0, h: 0,
      mouseX: -9999, mouseY: -9999, targetX: -9999, targetY: -9999,
      running: false, dpr: 1, lastT: 0, spacing: 55
    };
    function _meshHexToRgb(hex) {
      let h = (hex || '#ffa500').replace('#', '');
      if (h.length === 3) h = h.split('').map(c => c + c).join('');
      const n = parseInt(h, 16);
      return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
    }
    function _meshInitPoints() {
      const spacing = meshBg.spacing; // px between grid points (denser = smaller)
      const cols = Math.ceil(meshBg.w / spacing) + 2;
      const rows = Math.ceil(meshBg.h / spacing) + 2;
      meshBg.cols = cols;
      meshBg.points = [];
      for (let yi = 0; yi < rows; yi++) {
        for (let xi = 0; xi < cols; xi++) {
          const bx = xi * spacing - spacing;
          const by = yi * spacing - spacing;
          meshBg.points.push({
            bx, by,                       // anchor (home) position
            x: bx, y: by,                 // current position
            vx: (Math.random() - 0.5) * 0.3,
            vy: (Math.random() - 0.5) * 0.3,
            ph: Math.random() * Math.PI * 2 // drift phase
          });
        }
      }
    }
    function _meshResize() {
      if (!meshBg.canvas) return;
      meshBg.dpr = window.devicePixelRatio || 1;
      meshBg.w = window.innerWidth;
      meshBg.h = window.innerHeight;
      meshBg.canvas.width = Math.round(meshBg.w * meshBg.dpr);
      meshBg.canvas.height = Math.round(meshBg.h * meshBg.dpr);
      meshBg.ctx.setTransform(meshBg.dpr, 0, 0, meshBg.dpr, 0, 0);
      _meshInitPoints();
    }
    function _meshFrame(t) {
      if (!meshBg.running) return;
      const ctx = meshBg.ctx;
      const speed = Math.max(0.1, Number(uiSettings.bgMeshSpeed) || 1);
      // Smoothly ease the attractor toward the latest mouse position.
      meshBg.targetX += (meshBg.mouseX - meshBg.targetX) * 0.08;
      meshBg.targetY += (meshBg.mouseY - meshBg.targetY) * 0.08;
      const time = t * 0.0006 * speed;
      ctx.clearRect(0, 0, meshBg.w, meshBg.h);
      const col = _meshHexToRgb(uiSettings.bgMeshColor);
      const pts = meshBg.points;
      const influence = 170;       // mouse influence radius
      const maxLink = meshBg.spacing * 1.7;  // max distance to draw a link (scales with density)
      const maxLink2 = maxLink * maxLink;
      const lineW = Math.max(0.5, Number(uiSettings.bgMeshThickness) || 2);
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        // gentle continuous drift around the anchor
        const driftX = Math.cos(time + p.ph) * 10;
        const driftY = Math.sin(time * 1.1 + p.ph) * 10;
        let hx = p.bx + driftX;
        let hy = p.by + driftY;
        // mouse attraction/warp
        const dx = meshBg.targetX - p.x;
        const dy = meshBg.targetY - p.y;
        const dist = Math.hypot(dx, dy);
        if (dist < influence && dist > 0.01) {
          const pull = (1 - dist / influence) * 18 * speed;
          hx += (dx / dist) * pull;
          hy += (dy / dist) * pull;
        }
        // ease current position toward the target home
        p.x += (hx - p.x) * 0.08 * speed;
        p.y += (hy - p.y) * 0.08 * speed;
      }
      // draw links
      const cols = meshBg.cols || (Math.ceil(meshBg.w / meshBg.spacing) + 2);
      ctx.lineWidth = lineW;
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        // link to right + down neighbours (grid adjacency) for a clean mesh
        const right = ((i + 1) % cols !== 0) ? pts[i + 1] : null;
        const down = pts[i + cols];
        for (const q of [right, down]) {
          if (!q) continue;
          const ddx = p.x - q.x, ddy = p.y - q.y;
          const d2 = ddx * ddx + ddy * ddy;
          if (d2 > maxLink2) continue;
          // brighter near the mouse for a more pronounced warp; denser + thicker overall
          const md = Math.min(Math.hypot(meshBg.targetX - p.x, meshBg.targetY - p.y),
                              Math.hypot(meshBg.targetX - q.x, meshBg.targetY - q.y));
          const nearBoost = md < influence ? (1 - md / influence) * 0.45 : 0;
          const a = Math.min(0.95, (1 - Math.sqrt(d2) / maxLink) * 0.85 + nearBoost);
          ctx.strokeStyle = 'rgba(' + col.r + ',' + col.g + ',' + col.b + ',' + a.toFixed(3) + ')';
          ctx.beginPath();
          ctx.moveTo(p.x, p.y);
          ctx.lineTo(q.x, q.y);
          ctx.stroke();
        }
      }
      // draw points (brighter near the mouse)
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        const dm = Math.hypot(meshBg.targetX - p.x, meshBg.targetY - p.y);
        const near = dm < influence ? (1 - dm / influence) : 0;
        const r = (lineW * 0.7) + 0.8 + near * 2.4;
        const a = 0.5 + near * 0.5;
        ctx.fillStyle = 'rgba(' + col.r + ',' + col.g + ',' + col.b + ',' + a.toFixed(3) + ')';
        ctx.beginPath();
        ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
        ctx.fill();
      }
      meshBg.raf = requestAnimationFrame(_meshFrame);
    }
    function startMeshBg() {
      const canvas = document.getElementById('meshBgCanvas');
      if (!canvas) return;
      if (meshBg.running) return;
      meshBg.canvas = canvas;
      meshBg.ctx = canvas.getContext('2d');
      canvas.style.display = 'block';
      _meshResize();
      meshBg.running = true;
      if (!meshBg._wired) {
        window.addEventListener('resize', function() { if (meshBg.running) _meshResize(); });
        window.addEventListener('mousemove', function(e) { meshBg.mouseX = e.clientX; meshBg.mouseY = e.clientY; });
        window.addEventListener('mouseout', function() { meshBg.mouseX = -9999; meshBg.mouseY = -9999; });
        window.addEventListener('touchmove', function(e) {
          if (e.touches && e.touches[0]) { meshBg.mouseX = e.touches[0].clientX; meshBg.mouseY = e.touches[0].clientY; }
        }, { passive: true });
        meshBg._wired = true;
      }
      meshBg.raf = requestAnimationFrame(_meshFrame);
    }
    function stopMeshBg() {
      meshBg.running = false;
      if (meshBg.raf) cancelAnimationFrame(meshBg.raf);
      meshBg.raf = null;
      if (meshBg.ctx && meshBg.canvas) meshBg.ctx.clearRect(0, 0, meshBg.w, meshBg.h);
      const canvas = document.getElementById('meshBgCanvas');
      if (canvas) canvas.style.display = 'none';
    }
    function applyMeshBg() {
      if (uiSettings.bgMeshEnabled === false) stopMeshBg();
      else startMeshBg();
    }
    // v0.7.2.5: panel translucency so the mesh grid shows through the UI boxes.
    function applyPanelOpacity() {
      let op = Number(uiSettings.bgPanelOpacity);
      if (isNaN(op)) op = 0.65;
      op = Math.max(0.1, Math.min(1, op));
      // base panel color is #111 (17,17,17)
      document.documentElement.style.setProperty('--bg-panel-glass', 'rgba(17,17,17,' + op.toFixed(2) + ')');
    }
    // Per-node sound management
    function renderNodeSoundEntries() {
      const container = document.getElementById('nodeSoundEntries');
      if (!container) return;
      container.innerHTML = '';
      const ns = uiSettings.nodeSounds || {};
      Object.keys(ns).forEach(nodeId => {
        addNodeSoundRow(container, nodeId, ns[nodeId]);
      });
    }
    function addNodeSoundRow(container, nodeId, soundType) {
      const row = document.createElement('div');
      row.className = 'node-sound-row';
      row.style.cssText = 'display:flex;gap:6px;align-items:center;margin-bottom:4px;';
      const inp = document.createElement('select');
      inp.className = 'node-sound-id';
      inp.style.cssText = 'flex:1;background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px 6px;font-size:0.85em;';
      // Blank default option
      const blankOpt = document.createElement('option');
      blankOpt.value = ''; blankOpt.textContent = '-- Select Node --';
      inp.appendChild(blankOpt);
      // Populate from allNodes
      (allNodes || []).forEach(n => {
        const o = document.createElement('option');
        o.value = n.id;
        o.textContent = (n.shortName || '') + ' (' + n.id + ')';
        if (String(n.id) === String(nodeId)) o.selected = true;
        inp.appendChild(o);
      });
      // If nodeId is set but not in allNodes, add it as an option
      if (nodeId && !Array.from(inp.options).some(o => o.value === String(nodeId))) {
        const o = document.createElement('option');
        o.value = nodeId; o.textContent = nodeId; o.selected = true;
        inp.appendChild(o);
      }
      const sel = document.createElement('select');
      sel.className = 'node-sound-type';
      sel.style.cssText = 'background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;font-size:0.85em;';
      getSoundOptionsList().forEach(v => {
        const o = document.createElement('option'); o.value = v.value;
        o.textContent = v.label;
        if (v.value === soundType) o.selected = true;
        sel.appendChild(o);
      });
      const testBtn = document.createElement('button');
      testBtn.textContent = '▶'; testBtn.title = 'Test';
      testBtn.style.cssText = 'background:#333;color:#fff;border:1px solid #555;border-radius:4px;padding:2px 8px;cursor:pointer;font-size:0.85em;';
      testBtn.onclick = () => { const vol = parseFloat(document.getElementById('soundVolume').value)||0.7; playSoundByType(sel.value, vol); };
      const delBtn = document.createElement('button');
      delBtn.textContent = '✕'; delBtn.title = 'Remove';
      delBtn.style.cssText = 'background:#611;color:#fff;border:1px solid #933;border-radius:4px;padding:2px 8px;cursor:pointer;font-size:0.85em;';
      delBtn.onclick = () => row.remove();
      row.appendChild(inp); row.appendChild(sel); row.appendChild(testBtn); row.appendChild(delBtn);
      container.appendChild(row);
    }
    function collectNodeSoundEntries() {
      const result = {};
      document.querySelectorAll('#nodeSoundEntries .node-sound-row').forEach(row => {
        const id = row.querySelector('.node-sound-id').value.trim();
        const type = row.querySelector('.node-sound-type').value;
        if (id) result[id] = type;
      });
      return result;
    }
    function toggleHueRotate(enabled, speed) {
      uiSettings.hueRotateEnabled = enabled;
      uiSettings.hueRotateSpeed = speed;
      saveUISettings();
      if (enabled) startHueRotate(speed);
      else stopHueRotate();
    }
    function setIncomingSound(url) {
      let audio = document.getElementById('incomingSound');
      audio.src = url || "";
      uiSettings.soundURL = url;
      saveUISettings();
    }

    // --- Draggable section layout ---
    function initSortableLayout() {
      const container = document.getElementById('sortableContainer');
      if (!container || typeof Sortable === 'undefined') return;
      Sortable.create(container, {
        handle: '.drag-handle',
        animation: 150,
        ghostClass: 'sortable-ghost',
        chosenClass: 'sortable-chosen',
        filter: '.col-drag',
        onEnd: function() {
          saveSectionOrder();
        }
      });
      loadSectionOrder();
      // Also make the three columns sortable
      const colContainer = document.getElementById('threeColContainer');
      if (colContainer) {
        Sortable.create(colContainer, {
          handle: '.col-drag',
          animation: 150,
          ghostClass: 'sortable-ghost',
          chosenClass: 'sortable-chosen',
          onEnd: function() {
            saveColumnOrder();
          }
        });
        loadColumnOrder();
      }
      // Init map since it's shown by default
      initNodeMapOnLoad();
      // Apply hidden sections from saved state
      applyHiddenSections();
      updateSectionVisibilityCheckboxes();
    }
    const mapTileProviders = {
      'osm': { name: 'OpenStreetMap', url: 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', attr: '&copy; OpenStreetMap contributors', maxZoom: 19 },
      'carto-light': { name: 'Carto Positron (Light)', url: 'https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png', attr: '&copy; CARTO &copy; OpenStreetMap', maxZoom: 20 },
      'carto-dark': { name: 'Carto Dark Matter', url: 'https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png', attr: '&copy; CARTO &copy; OpenStreetMap', maxZoom: 20 },
      'carto-voyager': { name: 'Carto Voyager', url: 'https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png', attr: '&copy; CARTO &copy; OpenStreetMap', maxZoom: 20 },
      'carto-light-nolabels': { name: 'Carto Light (No Labels)', url: 'https://{s}.basemaps.cartocdn.com/light_nolabels/{z}/{x}/{y}{r}.png', attr: '&copy; CARTO &copy; OpenStreetMap', maxZoom: 20 },
      'carto-dark-nolabels': { name: 'Carto Dark (No Labels)', url: 'https://{s}.basemaps.cartocdn.com/dark_nolabels/{z}/{x}/{y}{r}.png', attr: '&copy; CARTO &copy; OpenStreetMap', maxZoom: 20 },
      'osm-topo': { name: 'OpenTopoMap', url: 'https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', attr: '&copy; OpenTopoMap &copy; OpenStreetMap', maxZoom: 17 },
      'esri-world': { name: 'Esri World Street Map', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 19, noSub: true },
      'esri-satellite': { name: 'Esri World Imagery', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 18, noSub: true },
      'esri-topo': { name: 'Esri World Topo', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 19, noSub: true },
      'esri-natgeo': { name: 'Esri National Geographic', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/NatGeo_World_Map/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri &copy; National Geographic', maxZoom: 16, noSub: true },
      'esri-gray': { name: 'Esri Light Gray Canvas', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 16, noSub: true },
      'esri-darkgray': { name: 'Esri Dark Gray Canvas', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 16, noSub: true },
      'esri-ocean': { name: 'Esri Ocean Basemap', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Ocean/World_Ocean_Base/MapServer/tile/{z}/{y}/{x}', attr: '&copy; Esri', maxZoom: 13, noSub: true },
      'stamen-terrain': { name: 'Stadia Stamen Terrain', url: 'https://tiles.stadiamaps.com/tiles/stamen_terrain/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; Stamen Design &copy; OpenStreetMap', maxZoom: 18, noSub: true },
      'stamen-toner': { name: 'Stadia Stamen Toner', url: 'https://tiles.stadiamaps.com/tiles/stamen_toner/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; Stamen Design &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'stamen-toner-lite': { name: 'Stadia Stamen Toner Lite', url: 'https://tiles.stadiamaps.com/tiles/stamen_toner_lite/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; Stamen Design &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'stamen-watercolor': { name: 'Stadia Stamen Watercolor', url: 'https://tiles.stadiamaps.com/tiles/stamen_watercolor/{z}/{x}/{y}.jpg', attr: '&copy; Stadia Maps &copy; Stamen Design &copy; OpenStreetMap', maxZoom: 16, noSub: true },
      'stadia-alidade': { name: 'Stadia Alidade Smooth', url: 'https://tiles.stadiamaps.com/tiles/alidade_smooth/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'stadia-alidade-dark': { name: 'Stadia Alidade Dark', url: 'https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'stadia-outdoors': { name: 'Stadia Outdoors', url: 'https://tiles.stadiamaps.com/tiles/outdoors/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'stadia-osm-bright': { name: 'Stadia OSM Bright', url: 'https://tiles.stadiamaps.com/tiles/osm_bright/{z}/{x}/{y}{r}.png', attr: '&copy; Stadia Maps &copy; OpenStreetMap', maxZoom: 20, noSub: true },
      'osm-humanitarian': { name: 'Humanitarian OSM', url: 'https://{s}.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png', attr: '&copy; OpenStreetMap contributors, HOT', maxZoom: 19 },
      'osm-cycle': { name: 'CyclOSM (Cycling)', url: 'https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png', attr: '&copy; CyclOSM &copy; OpenStreetMap', maxZoom: 20 },
      'osm-opnv': { name: 'OPNVKarte (Transport)', url: 'https://tileserver.memomaps.de/tilegen/{z}/{x}/{y}.png', attr: '&copy; OpenStreetMap &copy; memomaps.de', maxZoom: 18, noSub: true },
      'offline-image': { name: '📴 Offline Image', offline: true }
    };
    function getMapTileConfig() {
      const style = uiSettings.mapStyle || 'carto-light';
      return mapTileProviders[style] || mapTileProviders['carto-light'];
    }
    let currentTileLayer = null;
    let currentOfflineOverlay = null;
    function applyMapTileLayer() {
      if (!nodeMapInstance) return;
      const cfg = getMapTileConfig();
      if (currentTileLayer) { nodeMapInstance.removeLayer(currentTileLayer); currentTileLayer = null; }
      if (currentOfflineOverlay) { nodeMapInstance.removeLayer(currentOfflineOverlay); currentOfflineOverlay = null; }
      if (cfg.offline) {
        // Offline image overlay mode
        const offData = getOfflineMapData();
        if (offData && offData.image && offData.bounds) {
          const b = offData.bounds;
          const imgBounds = [[b.south, b.west], [b.north, b.east]];
          currentOfflineOverlay = L.imageOverlay(offData.image, imgBounds).addTo(nodeMapInstance);
          nodeMapInstance.fitBounds(imgBounds);
        } else {
          alert('No offline map image configured. Upload one in Settings > Offline Map Image.');
          // Fallback to default
          uiSettings.mapStyle = 'carto-light';
          applyMapTileLayer();
          return;
        }
      } else {
        const tileOpts = { attribution: cfg.attr, maxZoom: cfg.maxZoom || 19, errorTileUrl: '' };
        if (!cfg.noSub) tileOpts.subdomains = 'abc';
        currentTileLayer = L.tileLayer(cfg.url, tileOpts).addTo(nodeMapInstance);
      }
      updateMapOfflineNotice();
    }
    function getOfflineMapData() {
      try { return JSON.parse(localStorage.getItem('meshapi_offline_map') || 'null'); } catch(e) { return null; }
    }
    function uploadOfflineMapImage() {
      const fileInput = document.getElementById('offlineMapUpload');
      const north = parseFloat(document.getElementById('offlineMapNorth').value);
      const south = parseFloat(document.getElementById('offlineMapSouth').value);
      const west = parseFloat(document.getElementById('offlineMapWest').value);
      const east = parseFloat(document.getElementById('offlineMapEast').value);
      if (!fileInput || !fileInput.files.length) { alert('Select a map image file first.'); return; }
      if (isNaN(north) || isNaN(south) || isNaN(west) || isNaN(east)) { alert('Please fill in all four lat/lon bounds.'); return; }
      if (north <= south) { alert('North latitude must be greater than South.'); return; }
      if (east <= west) { alert('East longitude must be greater than West.'); return; }
      const reader = new FileReader();
      reader.onload = function(e) {
        const data = { image: e.target.result, bounds: { north, south, west, east } };
        try {
          localStorage.setItem('meshapi_offline_map', JSON.stringify(data));
          alert('Offline map image saved! Select "Offline Image" in Map Style to use it.');
          fileInput.value = '';
        } catch(err) {
          alert('Failed to save — image may be too large for localStorage. Try a smaller/compressed image.');
        }
      };
      reader.readAsDataURL(fileInput.files[0]);
    }
    function clearOfflineMapImage() {
      localStorage.removeItem('meshapi_offline_map');
      document.getElementById('offlineMapNorth').value = '';
      document.getElementById('offlineMapSouth').value = '';
      document.getElementById('offlineMapWest').value = '';
      document.getElementById('offlineMapEast').value = '';
      if (uiSettings.mapStyle === 'offline-image') {
        uiSettings.mapStyle = 'carto-light';
        if (nodeMapInstance) applyMapTileLayer();
      }
      alert('Offline map image cleared.');
    }
    function updateMapOfflineNotice() {
      let notice = document.getElementById('mapOfflineNotice');
      if (!navigator.onLine) {
        if (!notice) {
          notice = document.createElement('div');
          notice.id = 'mapOfflineNotice';
          notice.style.cssText = 'position:absolute;top:10px;left:50%;transform:translateX(-50%);z-index:1000;background:rgba(0,0,0,0.85);color:#ffa500;padding:8px 16px;border-radius:6px;border:1px solid #ffa500;font-size:0.85em;pointer-events:none;';
          notice.textContent = '📡 Offline — Map tiles unavailable. Node positions still shown.';
          const mapEl = document.getElementById('nodeMap');
          if (mapEl) mapEl.style.position = 'relative';
          if (mapEl) mapEl.appendChild(notice);
        }
        notice.style.display = 'block';
      } else if (notice) {
        notice.style.display = 'none';
      }
    }
    window.addEventListener('online', function() { updateMapOfflineNotice(); if (nodeMapInstance) applyMapTileLayer(); });
    window.addEventListener('offline', updateMapOfflineNotice);
    function initNodeMapOnLoad() {
      const filterEl = document.getElementById('mapNetFilter');
      if (filterEl) filterEl.value = getMapFilter();
      const panel = document.getElementById('nodeMapPanel');
      if (panel && !panel.classList.contains('collapsed')) {
        setTimeout(function() {
          if (!nodeMapInstance) {
            nodeMapInstance = L.map('nodeMap').setView([0, 0], 2);
            nodeMapInstance.on('zoomstart dragstart', function() { mapUserInteracted = true; });
            applyMapTileLayer();
          }
          nodeMapInstance.invalidateSize();
          updateNodeMap();
          // Second invalidateSize after flex layout fully settles
          setTimeout(function() {
            if (nodeMapInstance) nodeMapInstance.invalidateSize();
          }, 500);
        }, 300);
      }
    }
    function saveSectionOrder() {
      const container = document.getElementById('sortableContainer');
      if (!container) return;
      const order = Array.from(container.children)
        .map(el => el.getAttribute('data-section'))
        .filter(Boolean);
      localStorage.setItem('meshtastic_layout_order', JSON.stringify(order));
    }
    function loadSectionOrder() {
      try {
        const saved = localStorage.getItem('meshtastic_layout_order');
        if (!saved) return;
        const order = JSON.parse(saved);
        const container = document.getElementById('sortableContainer');
        if (!container || !Array.isArray(order)) return;
        order.forEach(sectionId => {
          const el = container.querySelector('[data-section="' + sectionId + '"]');
          if (el) container.appendChild(el);
        });
        // v0.7.2.3: the Traffic Monitor defaults to the top. If the saved order
        // predates it (i.e. the user never explicitly placed it), keep it first.
        if (order.indexOf('trafficMonitor') === -1) {
          const tm = container.querySelector('[data-section="trafficMonitor"]');
          if (tm && container.firstElementChild !== tm) container.insertBefore(tm, container.firstElementChild);
        }
      } catch (e) { console.warn('Failed to load layout:', e); }
    }
    function saveColumnOrder() {
      const container = document.getElementById('threeColContainer');
      if (!container) return;
      const order = Array.from(container.children)
        .map(el => el.getAttribute('data-col'))
        .filter(Boolean);
      localStorage.setItem('meshtastic_col_order', JSON.stringify(order));
    }
    function loadColumnOrder() {
      try {
        const saved = localStorage.getItem('meshtastic_col_order');
        if (!saved) return;
        const order = JSON.parse(saved);
        const container = document.getElementById('threeColContainer');
        if (!container || !Array.isArray(order)) return;
        order.forEach(colId => {
          const el = container.querySelector('[data-col="' + colId + '"]');
          if (el) container.appendChild(el);
        });
      } catch (e) { console.warn('Failed to load col order:', e); }
    }

    function scrollToSend() {
      const sf = document.getElementById('sendForm');
      if (sf) sf.scrollIntoView({ behavior: 'smooth', block: 'center' });
      setTimeout(function() { const mb = document.getElementById('messageBox'); if (mb) mb.focus(); }, 400);
    }

    // --- Section Hide/Show ---
    function getHiddenSections() {
      try {
        let saved = localStorage.getItem('meshtastic_hidden_sections');
        return saved ? JSON.parse(saved) : [];
      } catch(e) { return []; }
    }
    function saveHiddenSections(arr) {
      localStorage.setItem('meshtastic_hidden_sections', JSON.stringify(arr));
    }
    function hideSection(sectionId) {
      let el = document.querySelector('#sortableContainer [data-section="' + sectionId + '"]');
      if (el) el.style.display = 'none';
      let hidden = getHiddenSections();
      if (!hidden.includes(sectionId)) hidden.push(sectionId);
      saveHiddenSections(hidden);
      updateSectionVisibilityCheckboxes();
    }
    function showSection(sectionId) {
      let el = document.querySelector('#sortableContainer [data-section="' + sectionId + '"]');
      if (el) {
        el.style.display = '';
        // Special case: discord is hidden by default
        if (sectionId === 'discordSection') {
          let inner = el.querySelector('#discordSection');
          if (inner) inner.style.display = 'block';
        }
      }
      let hidden = getHiddenSections();
      hidden = hidden.filter(s => s !== sectionId);
      saveHiddenSections(hidden);
      // Re-init map if showing map panel
      if (sectionId === 'nodeMapPanel') {
        setTimeout(function() { initNodeMapOnLoad(); }, 200);
      }
      updateSectionVisibilityCheckboxes();
    }
    function applyHiddenSections() {
      let hidden = getHiddenSections();
      hidden.forEach(function(sectionId) {
        let el = document.querySelector('#sortableContainer [data-section="' + sectionId + '"]');
        if (el) el.style.display = 'none';
      });
    }
    const SECTION_LABELS = {
      trafficMonitor: '📊 Traffic Monitor',
      nodeMapPanel: '🗺️ Node Map',
      sendForm: '✉️ Send a Message',
      threeCol: '💬 Message Panels',
      discordSection: '🎮 Discord Messages'
    };
    function updateSectionVisibilityCheckboxes() {
      let container = document.getElementById('sectionVisibilityList');
      if (!container) return;
      container.innerHTML = '';
      let hidden = getHiddenSections();
      Object.keys(SECTION_LABELS).forEach(function(sid) {
        let row = document.createElement('div');
        row.style.cssText = 'display:flex;align-items:center;gap:8px;margin-bottom:4px;';
        let cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = !hidden.includes(sid);
        cb.onchange = function() {
          if (this.checked) showSection(sid);
          else hideSection(sid);
        };
        let lbl = document.createElement('label');
        lbl.textContent = SECTION_LABELS[sid];
        lbl.style.color = '#fff';
        row.appendChild(cb);
        row.appendChild(lbl);
        container.appendChild(row);
      });
    }

    function replyToMessage(mode, target) {
      toggleMode(mode);
      if (mode === 'direct') {
        const dest = document.getElementById('destNode');
        dest.value = target;
        const name = dest.selectedOptions[0] ? dest.selectedOptions[0].text.split(' (')[0] : '';
        document.getElementById('messageBox').value = '@' + name + ': ';
      } else {
        selectBroadcastChannel(target);
        document.getElementById('messageBox').value = '';
      }
      updateCharCounter();
      scrollToSend();
    }

    function dmToNode(nodeId, shortName, replyToTs) {
      toggleMode('direct');
      document.getElementById('destNode').value = nodeId;
      if (replyToTs) {
        let threadMsg = allMessages.find(m => m.timestamp === replyToTs);
        let quoted = threadMsg ? `> ${threadMsg.message}\n` : '';
        document.getElementById('messageBox').value = quoted + '@' + shortName + ': ';
      } else {
        document.getElementById('messageBox').value = '@' + shortName + ': ';
      }
      updateCharCounter();
      scrollToSend();
    }

    function replyToLastDM() {
      if (lastDMTarget !== null) {
        const opt = document.querySelector(`#destNode option[value="${lastDMTarget}"]`);
        const shortName = opt ? opt.text.split(' (')[0] : '';
        dmToNode(lastDMTarget, shortName);
      } else {
        alert("No direct message target available.");
      }
    }

    function replyToLastChannel() {
      if (lastChannelTarget !== null) {
        toggleMode('broadcast');
        selectBroadcastChannel(lastChannelTarget, lastChannelNetwork);
        document.getElementById('messageBox').value = '';
        updateCharCounter();
        scrollToSend();
      } else {
        alert("No broadcast channel target available.");
      }
    }

    // --- Extensions Modal ---
    let extensionsData = { loaded: {}, available: {} };
    let activeExtConfigSlug = null;

    function openExtensionsModal() {
      document.getElementById('extensionsModal').style.display = 'flex';
      loadExtensionsStatus();
    }
    function closeExtensionsModal() {
      document.getElementById('extensionsModal').style.display = 'none';
      activeExtConfigSlug = null;
    }
    async function loadExtensionsStatus() {
      try {
        const r = await fetch('/extensions/status');
        extensionsData = await r.json();
        renderExtensionsList();
      } catch (e) { console.error('Failed to load extensions:', e); }
    }
    function renderExtensionsList() {
      const container = document.getElementById('extensionsListBody');
      container.innerHTML = '';
      const allSlugs = Object.keys(extensionsData.available || {});
      if (allSlugs.length === 0) {
        container.innerHTML = '<div style="color:#ccc;padding:10px;">No extensions found.</div>';
        return;
      }
      allSlugs.sort().forEach(slug => {
        const info = extensionsData.available[slug];
        const isLoaded = slug in (extensionsData.loaded || {});
        const row = document.createElement('div');
        row.className = 'ext-row ext-grid';
        row.style.cssText = 'border-bottom:1px solid #333;';

        const statusDot = document.createElement('span');
        statusDot.className = 'ext-dot';
        statusDot.style.cssText = 'width:12px; height:12px; border-radius:50%; display:inline-block;';
        statusDot.style.background = isLoaded ? '#0f0' : (info.enabled ? '#ff0' : '#666');
        statusDot.title = isLoaded ? 'Active' : (info.enabled ? 'Enabled (not loaded)' : 'Disabled');
        row.appendChild(statusDot);

        const nameSpan = document.createElement('span');
        nameSpan.className = 'ext-name';
        nameSpan.style.cssText = 'font-weight:bold; color:var(--theme-color);';
        nameSpan.textContent = info.name + ' v' + info.version;
        row.appendChild(nameSpan);

        const statusLabel = document.createElement('span');
        statusLabel.className = 'ext-status';
        statusLabel.style.cssText = 'font-size:0.85em; color:#aaa;';
        statusLabel.textContent = isLoaded ? 'Active' : (info.enabled ? 'Enabled' : 'Disabled');
        row.appendChild(statusLabel);

        // Always add the commands cell (empty when there are none) so the grid stays aligned.
        const cmds = document.createElement('span');
        cmds.className = 'ext-cmds';
        cmds.style.cssText = 'font-size:0.85em; color:#0ff;';
        cmds.textContent = (info.commands && info.commands.length > 0) ? info.commands.join(', ') : '';
        row.appendChild(cmds);

        const btnGroup = document.createElement('span');
        btnGroup.className = 'ext-actions';

        const toggleBtn = document.createElement('button');
        toggleBtn.className = 'reply-btn';
        toggleBtn.textContent = info.enabled ? 'Disable' : 'Enable';
        toggleBtn.style.fontSize = '0.85em';
        toggleBtn.onclick = async () => {
          try {
            const r = await fetch('/extensions/toggle/' + slug, { method:'POST' });
            const j = await r.json();
            if (r.ok) { loadExtensionsStatus(); }
            else { alert(j.message || 'Toggle failed'); }
          } catch (e) { alert('Error: ' + e.message); }
        };
        btnGroup.appendChild(toggleBtn);

        const cfgBtn = document.createElement('button');
        cfgBtn.className = 'reply-btn';
        cfgBtn.textContent = 'Config';
        cfgBtn.style.fontSize = '0.85em';
        cfgBtn.onclick = () => openExtensionConfig(slug, info.name);
        btnGroup.appendChild(cfgBtn);

        row.appendChild(btnGroup);
        container.appendChild(row);
      });
    }

    async function openExtensionConfig(slug, name) {
      activeExtConfigSlug = slug;
      document.getElementById('extConfigTitle').textContent = name + ' Configuration';
      document.getElementById('extConfigSlug').textContent = slug;
      document.getElementById('extConfigPanel').style.display = 'block';
      document.getElementById('extConfigEditor').value = 'Loading...';
      try {
        const r = await fetch('/extensions/config/' + slug);
        if (!r.ok) throw new Error('Failed to load config');
        const data = await r.json();
        document.getElementById('extConfigEditor').value = JSON.stringify(data, null, 2);
      } catch (e) {
        document.getElementById('extConfigEditor').value = '// Error loading config: ' + e.message;
      }
    }
    async function saveExtensionConfig() {
      if (!activeExtConfigSlug) return;
      const text = document.getElementById('extConfigEditor').value;
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch (e) {
        alert('Invalid JSON: ' + e.message);
        return;
      }
      try {
        const r = await fetch('/extensions/config/' + activeExtConfigSlug, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(parsed)
        });
        const j = await r.json();
        if (!r.ok) throw new Error(j.message || 'Save failed');
        alert('Config saved. Changes may require a reload or restart.');
        document.getElementById('extConfigEditor').value = JSON.stringify(parsed, null, 2);
        loadExtensionsStatus();
      } catch (e) { alert('Error saving: ' + e.message); }
    }
    async function reloadExtensions() {
      if (!confirm('Hot-reload all extensions? Active connections may be briefly interrupted.')) return;
      try {
        const r = await fetch('/extensions/reload', { method:'POST' });
        const j = await r.json();
        if (!r.ok) throw new Error(j.message || 'Reload failed');
        alert('Extensions reloaded successfully.');
        loadExtensionsStatus();
      } catch (e) { alert('Reload failed: ' + e.message); }
    }

    // --- v0.7.2: Channel Agents (per-channel AI provider / extension routing) ---
    let channelAgents = {};
    let channelAgentMeta = { providers: [], endpoints: [], extensions: [], channel_names: {}, current_provider: '' };

    async function refreshChannelAgents() {
      try {
        const r = await fetch('/api/channel_agents');
        const d = await r.json();
        channelAgents = d.channel_agents || {};
        channelAgentMeta = {
          providers: d.providers || [],
          endpoints: d.endpoints || [],
          extensions: d.extensions || [],
          channel_names: d.channel_names || {},
          current_provider: d.current_provider || ''
        };
        const modal = document.getElementById('channelAgentsModal');
        if (modal && modal.style.display === 'flex') renderChannelAgentsEditor();
      } catch (e) { /* non-fatal */ }
    }

    function openChannelAgentsModal() {
      document.getElementById('channelAgentsModal').style.display = 'flex';
      renderChannelAgentsEditor();
      refreshChannelAgents();
      refreshAiEndpoints();
    }
    function closeChannelAgentsModal() {
      document.getElementById('channelAgentsModal').style.display = 'none';
    }

    function _agentChannelRows() {
      const keys = new Set();
      Object.keys(channelAgentMeta.channel_names || {}).forEach(k => keys.add(String(k)));
      Object.keys(channelAgents || {}).forEach(k => keys.add(String(k)));
      for (let i = 0; i < 8; i++) keys.add(String(i));
      return Array.from(keys).sort((a, b) => Number(a) - Number(b));
    }

    function renderChannelAgentsEditor() {
      const body = document.getElementById('channelAgentsBody');
      if (!body) return;
      const provs = channelAgentMeta.providers || [];
      const endpoints = channelAgentMeta.endpoints || [];
      const exts = channelAgentMeta.extensions || [];
      const names = channelAgentMeta.channel_names || {};
      let html = '';
      _agentChannelRows().forEach(ch => {
        const a = channelAgents[ch] || null;
        const type = a ? (a.agent || 'ai') : 'none';
        const legacy = a && a.legacy;
        const chName = names[ch] || ('Channel ' + ch);
        // Built-in providers, then any named AI endpoints (value "endpoint:<name>").
        let provOpts = provs.map(p =>
          '<option value="' + p + '"' + (a && type === 'ai' && !a.endpoint && a.provider === p ? ' selected' : '') + '>' + p + '</option>'
        ).join('');
        if (endpoints.length) {
          provOpts += '<optgroup label="Named Endpoints">' + endpoints.map(n =>
            '<option value="endpoint:' + n + '"' + (a && type === 'ai' && a.endpoint === n ? ' selected' : '') + '>🔌 ' + n + '</option>'
          ).join('') + '</optgroup>';
        }
        const extOpts = exts.length
          ? exts.map(e => '<option value="' + e.slug + '"' + (a && type === 'extension' && a.slug === e.slug ? ' selected' : '') + '>' + e.name + ' (' + e.slug + ')</option>').join('')
          : '<option value="">(no extensions loaded)</option>';
        html += '<div class="ca-row ca-grid" data-ch="' + ch + '" style="border-bottom:1px solid #333;">'
          + '<span class="ca-ch" style="font-weight:bold;color:var(--theme-color);">📻 ' + ch + ' – ' + chName
          + (legacy ? '<br><span style="font-size:0.78em;font-weight:normal;color:#e6a;">(from Home Assistant config)</span>' : '')
          + '</span>'
          + '<span class="ca-typecell"><select class="ca-type" onchange="_caTypeChanged(this)">'
          + '<option value="none"' + (type === 'none' ? ' selected' : '') + '>— None —</option>'
          + '<option value="ai"' + (type === 'ai' ? ' selected' : '') + '>AI Provider</option>'
          + '<option value="extension"' + (type === 'extension' ? ' selected' : '') + '>Extension</option>'
          + '</select></span>'
          + '<span class="ca-provcell">'
          + '<select class="ca-prov" style="width:100%;display:' + (type === 'ai' ? 'inline-block' : 'none') + ';">' + provOpts + '</select>'
          + '<select class="ca-ext" style="width:100%;display:' + (type === 'extension' ? 'inline-block' : 'none') + ';">' + extOpts + '</select>'
          + '</span>'
          + '<label class="ca-pincell" style="font-size:0.85em;color:#ccc;"><input type="checkbox" class="ca-pin"' + (a && a.require_pin ? ' checked' : '') + '> 🔒 PIN</label>'
          + '</div>';
      });
      body.innerHTML = html;
    }

    function _caTypeChanged(sel) {
      const row = sel.closest('.ca-row');
      const t = sel.value;
      row.querySelector('.ca-prov').style.display = (t === 'ai') ? 'inline-block' : 'none';
      row.querySelector('.ca-ext').style.display = (t === 'extension') ? 'inline-block' : 'none';
    }

    async function saveChannelAgents() {
      const out = {};
      document.querySelectorAll('#channelAgentsBody .ca-row').forEach(row => {
        const ch = row.getAttribute('data-ch');
        const t = row.querySelector('.ca-type').value;
        if (t === 'ai') {
          const p = row.querySelector('.ca-prov').value;
          if (p && p.indexOf('endpoint:') === 0) {
            out[ch] = { agent: 'ai', endpoint: p.slice('endpoint:'.length) };
          } else if (p) {
            out[ch] = { agent: 'ai', provider: p };
          }
        } else if (t === 'extension') {
          const s = row.querySelector('.ca-ext').value;
          if (s) out[ch] = { agent: 'extension', slug: s };
        }
        if (out[ch] && row.querySelector('.ca-pin').checked) out[ch].require_pin = true;
      });
      try {
        const r = await fetch('/api/channel_agents', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ channel_agents: out })
        });
        const j = await r.json();
        if (!r.ok) throw new Error(j.message || 'Save failed');
        channelAgents = j.channel_agents || out;
        alert('Channel agents saved and applied live.');
        renderChannelAgentsEditor();
        if (typeof fetchMessagesAndNodes === 'function') fetchMessagesAndNodes();
      } catch (e) { alert('Error saving: ' + e.message); }
    }

    // --- v0.7.3.1: Named AI Endpoints manager (define multiple OpenAI-compatible
    // targets, each with its own name + type + URL/key/model). ---
    let aiEndpoints = {};      // name -> {type,url,model,timeout,has_key}
    let aiEndpointTypes = [];
    let aiEndpointTypeUrls = {};
    let aiEndpointHealth = {}; // v0.7.3.6: name -> {ok,state,status,latency_ms,detail,ts}
    let aiEndpointHealthTimer = null;

    async function refreshAiEndpoints() {
      try {
        const r = await fetch('/api/ai_endpoints');
        const d = await r.json();
        aiEndpoints = d.endpoints || {};
        aiEndpointTypes = d.types || [];
        aiEndpointTypeUrls = d.type_urls || {};
        // keep the agent editor's endpoint list in sync
        channelAgentMeta.endpoints = Object.keys(aiEndpoints).sort();
        const panel = document.getElementById('aiEndpointsPanel');
        if (panel && panel.style.display !== 'none') renderAiEndpointsEditor();
      } catch (e) { /* non-fatal */ }
    }

    // v0.7.3.6: token-free heartbeat — fetch per-endpoint connection status and
    // paint the status dots without re-rendering the (editable) rows.
    async function refreshAiEndpointHealth(force) {
      try {
        const r = await fetch('/api/ai_endpoints/health' + (force ? '?check=1' : ''));
        const d = await r.json();
        aiEndpointHealth = d.health || {};
        paintAiEndpointHealth();
      } catch (e) { /* non-fatal */ }
    }

    function _epStatusMeta(h) {
      if (!h) return { color: '#666', label: 'checking…', title: 'No status yet' };
      const lat = (h.latency_ms != null) ? (' · ' + h.latency_ms + 'ms') : '';
      switch (h.state) {
        case 'online':    return { color: '#3fd07a', label: 'online' + lat,    title: 'Reachable — ' + (h.detail || 'HTTP 200') + lat };
        case 'reachable': return { color: '#e0c341', label: 'reachable' + lat, title: 'Server responded — ' + (h.detail || '') + lat };
        case 'auth':      return { color: '#e0a341', label: 'auth?' + lat,     title: 'Reachable but key/permission issue — ' + (h.detail || '') + lat };
        case 'unconfigured': return { color: '#666', label: 'no URL',          title: 'No URL configured for this endpoint' };
        default:          return { color: '#e0554b', label: 'offline',         title: 'Unreachable — ' + (h.detail || 'connection failed') };
      }
    }

    function paintAiEndpointHealth() {
      document.querySelectorAll('#aiEndpointsBody .ep-row').forEach(row => {
        const name = (row.dataset.epName || '').trim();
        const dot = row.querySelector('.ep-status-dot');
        const lbl = row.querySelector('.ep-status-label');
        if (!dot || !lbl) return;
        const meta = _epStatusMeta(name ? aiEndpointHealth[name] : null);
        dot.style.background = meta.color;
        dot.style.boxShadow = '0 0 6px ' + meta.color;
        lbl.textContent = meta.label;
        lbl.title = meta.title;
        dot.title = meta.title;
      });
    }

    function startAiEndpointHealthPolling() {
      stopAiEndpointHealthPolling();
      refreshAiEndpointHealth(false);
      aiEndpointHealthTimer = setInterval(() => {
        const panel = document.getElementById('aiEndpointsPanel');
        if (panel && panel.style.display !== 'none') refreshAiEndpointHealth(false);
        else stopAiEndpointHealthPolling();
      }, 30000);
    }

    function stopAiEndpointHealthPolling() {
      if (aiEndpointHealthTimer) { clearInterval(aiEndpointHealthTimer); aiEndpointHealthTimer = null; }
    }

    function toggleAiEndpointsPanel() {
      const panel = document.getElementById('aiEndpointsPanel');
      if (!panel) return;
      const show = panel.style.display === 'none' || !panel.style.display;
      panel.style.display = show ? 'block' : 'none';
      if (show) { refreshAiEndpoints(); renderAiEndpointsEditor(); startAiEndpointHealthPolling(); }
      else { stopAiEndpointHealthPolling(); }
    }

    function _aiEndpointRow(name, ep) {
      ep = ep || { type: 'openai_compatible', url: '', model: '', timeout: 60, has_key: false };
      const row = document.createElement('div');
      row.className = 'ep-row';
      row.dataset.epName = name || '';
      row.style.cssText = 'border:1px solid #333;border-radius:8px;padding:10px;margin-bottom:8px;background:#0d0d0d;';
      const typeOpts = (aiEndpointTypes.length ? aiEndpointTypes : ['openai_compatible']).map(t =>
        '<option value="' + t + '"' + (ep.type === t ? ' selected' : '') + '>' + t + '</option>').join('');
      row.innerHTML =
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">'
        + '<span style="display:inline-flex;align-items:center;gap:6px;font-size:0.8em;color:#aaa;">'
        + '<span class="ep-status-dot" style="width:10px;height:10px;border-radius:50%;background:#666;display:inline-block;"></span>'
        + '<span class="ep-status-label">checking…</span></span>'
        + '<button type="button" class="reply-btn ep-check-btn" style="font-size:0.72em;padding:2px 8px;">Check now</button>'
        + '</div>'
        + '<div style="display:grid;grid-template-columns:auto 1fr;gap:6px 10px;align-items:center;">'
        + '<label style="color:#ccc;font-size:0.85em;">Name</label>'
        + '<input type="text" class="ep-name" value="' + (name || '').replace(/"/g, "&quot;") + '" placeholder="my-endpoint" style="background:#222;color:#0ff;border:1px solid #555;border-radius:4px;padding:4px;">'
        + '<label style="color:#ccc;font-size:0.85em;">Type</label>'
        + '<select class="ep-type" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;">' + typeOpts + '</select>'
        + '<label style="color:#ccc;font-size:0.85em;">API URL</label>'
        + '<input type="text" class="ep-url" value="' + (ep.url || '').replace(/"/g, "&quot;") + '" placeholder="(blank = default for type)" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;">'
        + '<label style="color:#ccc;font-size:0.85em;">API Key</label>'
        + '<input type="password" class="ep-key" placeholder="' + (ep.has_key ? '•••••• (stored — leave blank to keep)' : 'API key') + '" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;">'
        + '<label style="color:#ccc;font-size:0.85em;">Model</label>'
        + '<input type="text" class="ep-model" value="' + (ep.model || '').replace(/"/g, "&quot;") + '" placeholder="gpt-4.1-mini" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;">'
        + '<label style="color:#ccc;font-size:0.85em;">Timeout (s)</label>'
        + '<input type="number" class="ep-timeout" value="' + (ep.timeout || 60) + '" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;width:90px;">'
        + '</div>'
        + '<div style="margin-top:6px;text-align:right;"><button type="button" class="reply-btn ep-remove-btn" style="font-size:0.8em;border-color:#844;color:#f88;">Remove</button></div>';
      row.querySelector('.ep-remove-btn').addEventListener('click', () => row.remove());
      row.querySelector('.ep-check-btn').addEventListener('click', () => refreshAiEndpointHealth(true));
      row.querySelector('.ep-name').addEventListener('input', (e) => {
        row.dataset.epName = (e.target.value || '').trim();
        paintAiEndpointHealth();
      });
      return row;
    }

    function renderAiEndpointsEditor() {
      const body = document.getElementById('aiEndpointsBody');
      if (!body) return;
      body.innerHTML = '';
      const names = Object.keys(aiEndpoints).sort();
      if (!names.length) {
        body.innerHTML = '<div style="color:#888;font-size:0.85em;padding:4px 0;">No named endpoints yet. Add one to point a channel at a dedicated AI target.</div>';
        return;
      }
      names.forEach(n => body.appendChild(_aiEndpointRow(n, aiEndpoints[n])));
      paintAiEndpointHealth();
    }

    function addAiEndpointRow() {
      const body = document.getElementById('aiEndpointsBody');
      if (!body) return;
      if (body.querySelector('div[style*="No named endpoints"]')) body.innerHTML = '';
      body.appendChild(_aiEndpointRow('', null));
    }

    async function saveAiEndpoints() {
      const out = {};
      let bad = false;
      document.querySelectorAll('#aiEndpointsBody .ep-row').forEach(row => {
        const name = row.querySelector('.ep-name').value.trim();
        if (!name) { return; }
        if (out[name]) { bad = true; }
        const ep = {
          type: row.querySelector('.ep-type').value,
          url: row.querySelector('.ep-url').value.trim(),
          model: row.querySelector('.ep-model').value.trim(),
          timeout: parseInt(row.querySelector('.ep-timeout').value, 10) || 60
        };
        const key = row.querySelector('.ep-key').value;
        if (key) ep.api_key = key;   // blank keeps stored key server-side
        out[name] = ep;
      });
      if (bad) { alert('Endpoint names must be unique.'); return; }
      try {
        const r = await fetch('/api/ai_endpoints', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ endpoints: out })
        });
        const j = await r.json();
        if (!r.ok) throw new Error(j.message || 'Save failed');
        aiEndpoints = j.endpoints || {};
        channelAgentMeta.endpoints = Object.keys(aiEndpoints).sort();
        alert('AI endpoints saved and applied live.');
        renderAiEndpointsEditor();
        renderChannelAgentsEditor();
        refreshAiEndpointHealth(true);
      } catch (e) { alert('Error saving: ' + e.message); }
    }

    // --- v0.7.3: Cross-network Channel Bridge (Meshtastic <-> MeshCore) ---
    let channelBridge = { enabled: false, links: [], tag_mt: '[MT]', tag_mc: '[MC]',
                          mt_channel_names: {}, mc_channels: [], both_active: false,
                          meshtastic_active: false, meshcore_active: false };

    async function refreshChannelBridge() {
      try {
        const r = await fetch('/api/channel_bridge');
        const d = await r.json();
        channelBridge = Object.assign(channelBridge, d);
        // Show the toolbar Bridge button only when both radios are in play.
        const btn = document.getElementById('bridgeBtn');
        if (btn) btn.style.display = (d.meshcore_active || d.meshtastic_active) ? '' : 'none';
        const modal = document.getElementById('channelBridgeModal');
        if (modal && modal.style.display === 'flex') renderChannelBridgeEditor();
      } catch (e) { /* non-fatal */ }
    }

    function openChannelBridgeModal() {
      document.getElementById('channelBridgeModal').style.display = 'flex';
      renderChannelBridgeEditor();
      refreshChannelBridge();
    }
    function closeChannelBridgeModal() {
      document.getElementById('channelBridgeModal').style.display = 'none';
    }

    function _mtChannelLabel(idx) {
      const names = channelBridge.mt_channel_names || {};
      return names[String(idx)] || ('Channel ' + idx);
    }
    function _mcChannelLabel(idx) {
      const chs = channelBridge.mc_channels || [];
      const hit = chs.find(c => String(c.index) === String(idx) || String(c.channel_idx) === String(idx));
      if (hit && (hit.name || hit.channel_name)) return (hit.name || hit.channel_name);
      return 'Channel ' + idx;
    }

    function _bridgeRow(link) {
      const row = document.createElement('div');
      row.className = 'br-row';
      row.style.cssText = 'display:flex;align-items:center;gap:14px;padding:8px 12px;border-bottom:1px solid #333;flex-wrap:wrap;';
      // Meshtastic channel number
      const mtWrap = document.createElement('span');
      mtWrap.style.cssText = 'flex:1;min-width:120px;display:flex;align-items:center;gap:6px;';
      const mtIn = document.createElement('input');
      mtIn.type = 'number'; mtIn.min = '0'; mtIn.max = '255'; mtIn.className = 'br-mt';
      mtIn.value = (link && link.mt != null) ? link.mt : 0;
      mtIn.style.cssText = 'width:64px;background:#222;color:#7ec3ff;border:1px solid #555;border-radius:4px;padding:4px 6px;';
      const mtLbl = document.createElement('span');
      mtLbl.className = 'br-mt-lbl';
      mtLbl.style.cssText = 'font-size:0.8em;color:#9cf;';
      mtLbl.textContent = _mtChannelLabel(mtIn.value);
      mtIn.addEventListener('input', () => { mtLbl.textContent = _mtChannelLabel(mtIn.value); });
      mtWrap.appendChild(mtIn); mtWrap.appendChild(mtLbl);
      // Direction
      const dirSel = document.createElement('select');
      dirSel.className = 'br-dir';
      dirSel.style.cssText = 'min-width:120px;background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;';
      [['both', '⇄ Both'], ['mt_to_mc', '→ MT to MC'], ['mc_to_mt', '← MC to MT']].forEach(([v, t]) => {
        const o = document.createElement('option'); o.value = v; o.textContent = t;
        if (link && link.dir === v) o.selected = true;
        dirSel.appendChild(o);
      });
      // MeshCore channel number
      const mcWrap = document.createElement('span');
      mcWrap.style.cssText = 'flex:1;min-width:120px;display:flex;align-items:center;gap:6px;';
      const mcIn = document.createElement('input');
      mcIn.type = 'number'; mcIn.min = '0'; mcIn.max = '255'; mcIn.className = 'br-mc';
      mcIn.value = (link && link.mc != null) ? link.mc : 0;
      mcIn.style.cssText = 'width:64px;background:#222;color:#c5a3ff;border:1px solid #555;border-radius:4px;padding:4px 6px;';
      const mcLbl = document.createElement('span');
      mcLbl.className = 'br-mc-lbl';
      mcLbl.style.cssText = 'font-size:0.8em;color:#c5a3ff;';
      mcLbl.textContent = _mcChannelLabel(mcIn.value);
      mcIn.addEventListener('input', () => { mcLbl.textContent = _mcChannelLabel(mcIn.value); });
      mcWrap.appendChild(mcIn); mcWrap.appendChild(mcLbl);
      // Remove
      const del = document.createElement('button');
      del.textContent = '✕'; del.title = 'Remove link';
      del.style.cssText = 'width:30px;background:none;border:1px solid #844;color:#f88;border-radius:4px;cursor:pointer;';
      del.addEventListener('click', () => row.remove());
      row.appendChild(mtWrap); row.appendChild(dirSel); row.appendChild(mcWrap); row.appendChild(del);
      return row;
    }

    function addBridgeLinkRow(link) {
      const body = document.getElementById('bridgeLinksBody');
      if (body) body.appendChild(_bridgeRow(link || { mt: 0, mc: 0, dir: 'both' }));
    }

    function renderChannelBridgeEditor() {
      const body = document.getElementById('bridgeLinksBody');
      if (!body) return;
      document.getElementById('bridgeEnabled').checked = !!channelBridge.enabled;
      document.getElementById('bridgeTagMt').value = channelBridge.tag_mt || '[MT]';
      document.getElementById('bridgeTagMc').value = channelBridge.tag_mc || '[MC]';
      const note = document.getElementById('bridgeStatusNote');
      if (note) {
        if (channelBridge.both_active) {
          note.innerHTML = '<span style="color:#5dd55d;">● Both radios connected — bridging is active.</span>';
        } else {
          const parts = [];
          parts.push('📡 Meshtastic ' + (channelBridge.meshtastic_active ? '🟢' : '🔴'));
          parts.push('🟣 MeshCore ' + (channelBridge.meshcore_active ? '🟢' : '🔴'));
          note.innerHTML = '<span style="color:#e0a030;">⚠ Bridging needs BOTH radios connected. Current: ' + parts.join(' · ') + '. Settings still save.</span>';
        }
      }
      body.innerHTML = '';
      const links = (channelBridge.links && channelBridge.links.length) ? channelBridge.links : [{ mt: 0, mc: 0, dir: 'both' }];
      links.forEach(l => body.appendChild(_bridgeRow(l)));
    }

    async function saveChannelBridge() {
      const links = [];
      document.querySelectorAll('#bridgeLinksBody .br-row').forEach(row => {
        const mt = parseInt(row.querySelector('.br-mt').value, 10);
        const mc = parseInt(row.querySelector('.br-mc').value, 10);
        const dir = row.querySelector('.br-dir').value;
        if (!isNaN(mt) && !isNaN(mc)) links.push({ mt, mc, dir });
      });
      const payload = {
        enabled: document.getElementById('bridgeEnabled').checked,
        links,
        tag_mt: document.getElementById('bridgeTagMt').value || '[MT]',
        tag_mc: document.getElementById('bridgeTagMc').value || '[MC]'
      };
      try {
        const r = await fetch('/api/channel_bridge', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const j = await r.json();
        if (!r.ok) throw new Error(j.message || 'Save failed');
        alert('Channel bridge saved and applied live.');
        refreshChannelBridge();
      } catch (e) { alert('Error saving: ' + e.message); }
    }

    // Data fetch & UI updates
    let CHANNEL_NAMES = """ + json.dumps(channel_names) + """;
    // Override with UI-renamed channels from settings
    function getChannelName(ch) {
      if (uiSettings.channelNames && uiSettings.channelNames[String(ch)]) return uiSettings.channelNames[String(ch)];
      return CHANNEL_NAMES[String(ch)] || 'Channel ' + ch;
    }
    // Pull channel names from the connected node
    async function fetchNodeChannels() {
      try {
        const r = await fetch('/api/channels');
        if (!r.ok) return;
        const data = await r.json();
        if (data && Object.keys(data).length > 0) {
          Object.keys(data).forEach(k => {
            if (data[k] && !CHANNEL_NAMES[k]) CHANNEL_NAMES[k] = data[k];
            else if (data[k] && CHANNEL_NAMES[k] === 'Channel ' + k) CHANNEL_NAMES[k] = data[k];
          });
        }
      } catch(e) { console.log('Could not fetch node channels:', e); }
    }
    fetchNodeChannels();

    function populateChannelNamesList() {
      const container = document.getElementById('channelNamesList');
      if (!container) return;
      container.innerHTML = '';
      // Show channels 0-7 (standard Meshtastic range)
      for (let i = 0; i <= 7; i++) {
        const label = document.createElement('label');
        label.textContent = 'Ch ' + i;
        label.style.cssText = 'color:#ccc;font-size:0.9em;';
        const input = document.createElement('input');
        input.type = 'text';
        input.setAttribute('data-ch', String(i));
        input.placeholder = CHANNEL_NAMES[i] || ('Channel ' + i);
        input.value = uiSettings.channelNames && uiSettings.channelNames[String(i)] ? uiSettings.channelNames[String(i)] : '';
        input.style.cssText = 'background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;box-sizing:border-box;';
        container.appendChild(label);
        container.appendChild(input);
      }
    }

    function getNowUTC() {
      return new Date(new Date().toISOString().slice(0, 19) + "Z");
    }

    function getTZAdjusted(tsStr) {
      // tsStr is "YYYY-MM-DD HH:MM:SS UTC"
      let tz = getTimezoneOffset();
      if (!tsStr) return "";
      let dt = new Date(tsStr.replace(" UTC", "Z"));
      if (isNaN(dt.getTime())) return tsStr;
      dt.setHours(dt.getHours() + tz);
      let pad = n => n < 10 ? "0" + n : n;
      return dt.getFullYear() + "-" + pad(dt.getMonth()+1) + "-" + pad(dt.getDate()) + " " +
             pad(dt.getHours()) + ":" + pad(dt.getMinutes()) + ":" + pad(dt.getSeconds()) +
             (tz === 0 ? " UTC" : (tz > 0 ? " UTC+" + tz : " UTC" + tz));
    }

    function isRecent(tsStr, minutes) {
      if (!tsStr) return false;
      let now = getNowUTC();
      let msgTime = new Date(tsStr.replace(" UTC", "Z"));
      return (now - msgTime) < minutes * 60 * 1000;
    }

    async function fetchMessagesAndNodes() {
      try {
        let msgs = await (await fetch("/messages")).json();
        allMessages = msgs;
        let nodes = await (await fetch("/nodes")).json();
        allNodes = nodes;
        mergeLiveNodeGPS();
        checkForNewMessages(msgs);
        updateMessagesUI(msgs);
        updateNodesUI(nodes, false);
        updateNodesUI(nodes, true);
        updateDirectMessagesUI(msgs, nodes);
        highlightRecentNodes(nodes);
        showLatestMessageTicker(msgs);
        updateDiscordMessagesUI(msgs);
        updateNodeMap();
        refreshEmergencyAlerts();
      } catch (e) { console.error(e); }
    }

    // --- Commands Modal ---
    async function openCommandsModal() {
      try {
        const res = await fetch('/commands_info');
        const data = await res.json();
        const tbody = document.getElementById('commandsTableBody');
        tbody.innerHTML = '';
        data.forEach(item => {
          const tr = document.createElement('tr');
          const tdCmd = document.createElement('td');
          const tdDesc = document.createElement('td');
          tdCmd.innerHTML = `<code>${item.command}</code>`;
          tdDesc.textContent = item.description || '';
          tr.appendChild(tdCmd);
          tr.appendChild(tdDesc);
          tbody.appendChild(tr);
        });
        document.getElementById('commandsModal').style.display = 'flex';
      } catch (e) { console.error(e); }
    }
    function closeCommandsModal() {
      document.getElementById('commandsModal').style.display = 'none';
    }

    // --- Config Modal ---
    function openConfigModal() { document.getElementById('configModal').style.display = 'flex'; loadConfigFiles(); }
    function closeConfigModal() { document.getElementById('configModal').style.display = 'none'; }
    function showConfigTab(which){
      document.getElementById('cfgTab').style.display = (which==='cfg')?'block':'none';
      document.getElementById('cmdTab').style.display = (which==='cmd')?'block':'none';
      document.getElementById('motdTab').style.display = (which==='motd')?'block':'none';
      document.getElementById('cfgRawTab').style.display = (which==='cfgraw')?'block':'none';
    }
    // --- Commands Form Builder ---
    function addCommandRow(cmd) {
      const container = document.getElementById('cmdFormRows');
      const row = document.createElement('div');
      row.className = 'cmd-form-row';
      row.style.cssText = 'border:1px solid #333;border-radius:8px;padding:10px;margin-bottom:8px;background:#111;position:relative;';
      const isAI = cmd && cmd.ai_prompt;
      row.innerHTML = `
        <button type="button" onclick="this.parentElement.remove()" style="position:absolute;top:6px;right:8px;background:none;border:none;color:#f66;cursor:pointer;font-size:1.1em;" title="Remove command">&times;</button>
        <div style="display:grid;grid-template-columns:auto 1fr;gap:6px 10px;align-items:center;">
          <label style="color:#ccc;font-size:0.85em;">Command</label>
          <input type="text" class="cmd-trigger" value="${cmd ? cmd.command.replace(/"/g,'&quot;') : ''}" placeholder="/mycommand" style="background:#222;color:#0ff;border:1px solid #555;border-radius:4px;padding:4px;font-family:monospace;width:100%;box-sizing:border-box;">
          <label style="color:#ccc;font-size:0.85em;">Type</label>
          <select class="cmd-type" onchange="cmdTypeChanged(this)" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;">
            <option value="static" ${!isAI ? 'selected' : ''}>Static Response</option>
            <option value="ai" ${isAI ? 'selected' : ''}>AI Prompt</option>
          </select>
          <label style="color:#ccc;font-size:0.85em;" class="cmd-resp-label">${isAI ? 'AI Prompt' : 'Response'}</label>
          <textarea class="cmd-resp-value" rows="2" placeholder="${isAI ? 'Give me a fun fact about {user_input}' : 'Pong!'}" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;font-family:monospace;width:100%;box-sizing:border-box;resize:vertical;">${cmd ? (isAI ? cmd.ai_prompt : cmd.response || '').replace(/</g,'&lt;') : ''}</textarea>
          <label style="color:#ccc;font-size:0.85em;">Description</label>
          <input type="text" class="cmd-desc" value="${cmd ? (cmd.description || '').replace(/"/g,'&quot;') : ''}" placeholder="What does this command do?" style="background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:4px;width:100%;box-sizing:border-box;">
        </div>`;
      container.appendChild(row);
    }
    function cmdTypeChanged(sel) {
      const row = sel.closest('.cmd-form-row');
      const label = row.querySelector('.cmd-resp-label');
      const textarea = row.querySelector('.cmd-resp-value');
      if (sel.value === 'ai') {
        label.textContent = 'AI Prompt';
        textarea.placeholder = 'Give me a fun fact about {user_input}';
      } else {
        label.textContent = 'Response';
        textarea.placeholder = 'Pong!';
      }
    }
    function populateCommandForm(cmds) {
      const container = document.getElementById('cmdFormRows');
      container.innerHTML = '';
      if (cmds && cmds.length) {
        cmds.forEach(c => addCommandRow(c));
      }
    }
    function collectCommandForm() {
      const rows = document.querySelectorAll('#cmdFormRows .cmd-form-row');
      const commands = [];
      rows.forEach(row => {
        const trigger = row.querySelector('.cmd-trigger').value.trim();
        if (!trigger) return;
        const type = row.querySelector('.cmd-type').value;
        const value = row.querySelector('.cmd-resp-value').value;
        const desc = row.querySelector('.cmd-desc').value.trim();
        const obj = { command: trigger, description: desc };
        if (type === 'ai') obj.ai_prompt = value;
        else obj.response = value;
        commands.push(obj);
      });
      return { commands: commands };
    }

    let _loadedConfig = {};
    // Escape untrusted text before it goes into innerHTML / HTML popup strings.
    // Node shortName/longName are attacker-controllable over the air (Meshtastic
    // NodeInfo), so interpolating them raw is stored XSS in this dashboard.
    function escapeHtml(s) {
      if (s == null) return '';
      return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }
    function cfgVal(id) { const el = document.getElementById(id); if (!el) return undefined; if (el.type === 'checkbox') return el.checked; if (el.type === 'number') { const v = el.value; return v === '' ? undefined : Number(v); } return el.value; }
    function setCfgVal(id, val) { const el = document.getElementById(id); if (!el) return; if (el.type === 'checkbox') el.checked = !!val; else el.value = (val == null) ? '' : val; }
    function showProviderFields() {
      document.querySelectorAll('.ai-provider-section').forEach(s => s.style.display = 'none');
      const p = document.getElementById('cfg_ai_provider').value;
      const sec = document.getElementById('ai_sec_' + p);
      if (sec) sec.style.display = 'block';
    }
    const WEBUI_DEFAULT_EXEMPT_PATHS = """ + json.dumps(WEBUI_DEFAULT_EXEMPT_PATHS) + """;
    function populateConfigForm(cfg) {
      _loadedConfig = cfg;
      // Connection
      setCfgVal('cfg_use_mesh_interface', cfg.use_mesh_interface);
      setCfgVal('cfg_use_wifi', cfg.use_wifi);
      setCfgVal('cfg_wifi_host', cfg.wifi_host);
      setCfgVal('cfg_wifi_port', cfg.wifi_port);
      setCfgVal('cfg_use_bluetooth', cfg.use_bluetooth);
      setCfgVal('cfg_ble_address', cfg.ble_address);
      setCfgVal('cfg_serial_port', cfg.serial_port);
      setCfgVal('cfg_serial_baud', cfg.serial_baud);
      setCfgVal('cfg_debug', cfg.debug);
      // AI Provider
      const provVal = (cfg.ai_provider || '').split(',')[0].trim();
      const provSelect = document.getElementById('cfg_ai_provider');
      if (provSelect) { for (let o of provSelect.options) { if (o.value === provVal) { provSelect.value = provVal; break; } } }
      showProviderFields();
      // Per-provider fields
      const providers = ['lmstudio','openai','ollama','claude','gemini','grok','openrouter','groq','deepseek','mistral','openai_compatible'];
      providers.forEach(p => {
        if (p === 'lmstudio') { setCfgVal('cfg_lmstudio_url', cfg.lmstudio_url); setCfgVal('cfg_lmstudio_chat_model', cfg.lmstudio_chat_model); setCfgVal('cfg_lmstudio_embedding_model', cfg.lmstudio_embedding_model); setCfgVal('cfg_lmstudio_timeout', cfg.lmstudio_timeout); }
        else if (p === 'ollama') { setCfgVal('cfg_ollama_url', cfg.ollama_url); setCfgVal('cfg_ollama_model', cfg.ollama_model); setCfgVal('cfg_ollama_timeout', cfg.ollama_timeout); setCfgVal('cfg_ollama_keep_alive', cfg.ollama_keep_alive); setCfgVal('cfg_ollama_max_parallel', cfg.ollama_max_parallel); }
        else if (p === 'openai_compatible') { setCfgVal('cfg_openai_compatible_url', cfg.openai_compatible_url); setCfgVal('cfg_openai_compatible_api_key', cfg.openai_compatible_api_key); setCfgVal('cfg_openai_compatible_model', cfg.openai_compatible_model); setCfgVal('cfg_openai_compatible_timeout', cfg.openai_compatible_timeout); }
        else { setCfgVal('cfg_'+p+'_api_key', cfg[p+'_api_key']); setCfgVal('cfg_'+p+'_model', cfg[p+'_model']); setCfgVal('cfg_'+p+'_timeout', cfg[p+'_timeout']); }
      });
      // Home Assistant AI provider
      setCfgVal('cfg_home_assistant_url', cfg.home_assistant_url);
      setCfgVal('cfg_home_assistant_token', cfg.home_assistant_token);
      setCfgVal('cfg_home_assistant_timeout', cfg.home_assistant_timeout);
      setCfgVal('cfg_home_assistant_enable_pin', cfg.home_assistant_enable_pin);
      setCfgVal('cfg_home_assistant_secure_pin', cfg.home_assistant_secure_pin);
      setCfgVal('cfg_home_assistant_channel_index', cfg.home_assistant_channel_index);
      setCfgVal('cfg_home_assistant_agent_id', cfg.home_assistant_agent_id);
      setCfgVal('cfg_home_assistant_language', cfg.home_assistant_language);
      // Behavior
      setCfgVal('cfg_system_prompt', cfg.system_prompt);
      setCfgVal('cfg_ai_command', cfg.ai_command);
      setCfgVal('cfg_reply_in_channels', cfg.reply_in_channels);
      setCfgVal('cfg_reply_in_directs', cfg.reply_in_directs);
      setCfgVal('cfg_ai_respond_on_longfast', cfg.ai_respond_on_longfast);
      setCfgVal('cfg_respond_to_mqtt_messages', cfg.respond_to_mqtt_messages);
      // Chunking
      setCfgVal('cfg_chunk_size', cfg.chunk_size);
      setCfgVal('cfg_max_ai_chunks', cfg.max_ai_chunks);
      setCfgVal('cfg_chunk_delay', cfg.chunk_delay);
      // Node Identity
      setCfgVal('cfg_ai_node_name', cfg.ai_node_name);
      setCfgVal('cfg_local_location_string', cfg.local_location_string);
      setCfgVal('cfg_force_node_num', cfg.force_node_num);
      setCfgVal('cfg_nodes_online_window_sec', cfg.nodes_online_window_sec);
      setCfgVal('cfg_max_message_log', cfg.max_message_log);
      // Channels
      const chNames = cfg.channel_names || {};
      for (let i = 0; i <= 9; i++) setCfgVal('cfg_ch_' + i, chNames[String(i)] || '');
      // Alerts
      setCfgVal('cfg_enable_twilio', cfg.enable_twilio);
      setCfgVal('cfg_twilio_sid', cfg.twilio_sid);
      setCfgVal('cfg_twilio_auth_token', cfg.twilio_auth_token);
      setCfgVal('cfg_twilio_from_number', cfg.twilio_from_number);
      setCfgVal('cfg_alert_phone_number', cfg.alert_phone_number);
      setCfgVal('cfg_twilio_inbound_target', cfg.twilio_inbound_target);
      setCfgVal('cfg_twilio_inbound_channel_index', cfg.twilio_inbound_channel_index);
      setCfgVal('cfg_twilio_inbound_node', cfg.twilio_inbound_node);
      setCfgVal('cfg_enable_smtp', cfg.enable_smtp);
      setCfgVal('cfg_smtp_host', cfg.smtp_host);
      setCfgVal('cfg_smtp_port', cfg.smtp_port);
      setCfgVal('cfg_smtp_user', cfg.smtp_user);
      setCfgVal('cfg_smtp_pass', cfg.smtp_pass);
      setCfgVal('cfg_alert_email_to', cfg.alert_email_to);
      // Multi-Radio (v0.7.0)
      setCfgVal('cfg_meshtastic_enabled', cfg.meshtastic_enabled !== false);
      const _dsn = document.getElementById('cfg_default_send_network');
      if (_dsn) _dsn.value = cfg.default_send_network || 'auto';
      setCfgVal('cfg_meshtastic_connect_timeout_sec', cfg.meshtastic_connect_timeout_sec);
      // MeshCore (v0.7.0)
      const mc = cfg.meshcore || {};
      setCfgVal('cfg_mc_enabled', mc.enabled);
      const _mct = document.getElementById('cfg_mc_connection_type');
      if (_mct) _mct.value = mc.connection_type || 'serial';
      setCfgVal('cfg_mc_serial_port', mc.serial_port);
      setCfgVal('cfg_mc_serial_baud', mc.serial_baud);
      setCfgVal('cfg_mc_tcp_host', mc.tcp_host);
      setCfgVal('cfg_mc_tcp_port', mc.tcp_port);
      setCfgVal('cfg_mc_ble_address', mc.ble_address);
      setCfgVal('cfg_mc_ble_pin', mc.ble_pin);
      setCfgVal('cfg_mc_ble_adapter', mc.ble_adapter);
      setCfgVal('cfg_mc_bridge_enabled', mc.bridge_enabled);
      setCfgVal('cfg_mc_send_adverts', mc.send_adverts !== false);
      setCfgVal('cfg_mc_advert_interval_sec', mc.advert_interval_sec);
      // MCP Server (v0.7.0)
      const mcp = cfg.mcp || {};
      setCfgVal('cfg_mcp_enabled', mcp.enabled);
      setCfgVal('cfg_mcp_require_auth', mcp.require_auth !== false);
      setCfgVal('cfg_mcp_auth_token', mcp.auth_token);
      setCfgVal('cfg_mcp_allow_emergency', mcp.allow_emergency);
      setCfgVal('cfg_mcp_rate_limit_per_min', mcp.rate_limit_per_min);
      // Web search tool calling. Scope flags default the same way the code does:
      // direct messages on, channels off, progress note on. Reading them with
      // !== / === rather than plain truthiness is what makes an absent key show the
      // documented default in the form instead of an empty box that would save as
      // false and quietly narrow the feature.
      const wt = cfg.web_tools || {};
      setCfgVal('cfg_web_tools_enabled', wt.enabled === true);
      setCfgVal('cfg_web_tools_allow_dms', wt.allow_dms !== false);
      setCfgVal('cfg_web_tools_allow_channels', wt.allow_channels === true);
      setCfgVal('cfg_web_tools_progress_notice', wt.progress_notice !== false);
      // WebUI access control (v0.7.6.0)
      const wu = cfg.webui || {};
      const wa = wu.auth || {};
      setCfgVal('cfg_webui_auth_enabled', wa.enabled);
      setCfgVal('cfg_webui_auth_username', wa.username);
      setCfgVal('cfg_webui_auth_password', wa.password);
      setCfgVal('cfg_webui_auth_api_token', wa.api_token);
      setCfgVal('cfg_webui_auth_protect_api', wa.protect_api !== false);
      // No list saved yet = the built-in defaults; show them so saving keeps them.
      setCfgVal('cfg_webui_auth_exempt_paths',
        (Array.isArray(wa.exempt_paths) ? wa.exempt_paths : WEBUI_DEFAULT_EXEMPT_PATHS).join(', '));
      setCfgVal('cfg_webui_host', wu.host);
      setCfgVal('cfg_webui_redact_secrets', wu.redact_secrets !== false);
      // Firmware (v0.7.0)
      const fw = cfg.firmware || {};
      setCfgVal('cfg_fw_auto_check', fw.auto_check !== false);
      setCfgVal('cfg_fw_check_interval_sec', fw.check_interval_sec);
      setCfgVal('cfg_fw_allow_flashing', fw.allow_flashing);
      setCfgVal('cfg_fw_auto_update', fw.auto_update);
    }
    function collectConfigForm() {
      const cfg = Object.assign({}, _loadedConfig);
      cfg.debug = cfgVal('cfg_debug');
      cfg.use_mesh_interface = cfgVal('cfg_use_mesh_interface');
      cfg.use_wifi = cfgVal('cfg_use_wifi');
      cfg.wifi_host = cfgVal('cfg_wifi_host');
      cfg.wifi_port = cfgVal('cfg_wifi_port');
      cfg.use_bluetooth = cfgVal('cfg_use_bluetooth');
      cfg.ble_address = cfgVal('cfg_ble_address');
      cfg.serial_port = cfgVal('cfg_serial_port');
      cfg.serial_baud = cfgVal('cfg_serial_baud');
      cfg.ai_provider = cfgVal('cfg_ai_provider');
      // Per-provider
      const providers = ['lmstudio','openai','ollama','claude','gemini','grok','openrouter','groq','deepseek','mistral','openai_compatible'];
      providers.forEach(p => {
        if (p === 'lmstudio') { cfg.lmstudio_url = cfgVal('cfg_lmstudio_url'); cfg.lmstudio_chat_model = cfgVal('cfg_lmstudio_chat_model'); cfg.lmstudio_embedding_model = cfgVal('cfg_lmstudio_embedding_model'); cfg.lmstudio_timeout = cfgVal('cfg_lmstudio_timeout'); }
        else if (p === 'ollama') { cfg.ollama_url = cfgVal('cfg_ollama_url'); cfg.ollama_model = cfgVal('cfg_ollama_model'); cfg.ollama_timeout = cfgVal('cfg_ollama_timeout'); cfg.ollama_keep_alive = cfgVal('cfg_ollama_keep_alive'); cfg.ollama_max_parallel = cfgVal('cfg_ollama_max_parallel'); }
        else if (p === 'openai_compatible') { cfg.openai_compatible_url = cfgVal('cfg_openai_compatible_url'); cfg.openai_compatible_api_key = cfgVal('cfg_openai_compatible_api_key'); cfg.openai_compatible_model = cfgVal('cfg_openai_compatible_model'); cfg.openai_compatible_timeout = cfgVal('cfg_openai_compatible_timeout'); }
        else { cfg[p+'_api_key'] = cfgVal('cfg_'+p+'_api_key'); cfg[p+'_model'] = cfgVal('cfg_'+p+'_model'); cfg[p+'_timeout'] = cfgVal('cfg_'+p+'_timeout'); }
      });
      // Home Assistant
      cfg.home_assistant_url = cfgVal('cfg_home_assistant_url');
      cfg.home_assistant_token = cfgVal('cfg_home_assistant_token');
      cfg.home_assistant_timeout = cfgVal('cfg_home_assistant_timeout');
      cfg.home_assistant_enable_pin = cfgVal('cfg_home_assistant_enable_pin');
      cfg.home_assistant_secure_pin = cfgVal('cfg_home_assistant_secure_pin');
      cfg.home_assistant_channel_index = cfgVal('cfg_home_assistant_channel_index');
      cfg.home_assistant_agent_id = cfgVal('cfg_home_assistant_agent_id');
      cfg.home_assistant_language = cfgVal('cfg_home_assistant_language');
      cfg.system_prompt = cfgVal('cfg_system_prompt');
      cfg.ai_command = cfgVal('cfg_ai_command');
      cfg.reply_in_channels = cfgVal('cfg_reply_in_channels');
      cfg.reply_in_directs = cfgVal('cfg_reply_in_directs');
      cfg.ai_respond_on_longfast = cfgVal('cfg_ai_respond_on_longfast');
      cfg.respond_to_mqtt_messages = cfgVal('cfg_respond_to_mqtt_messages');
      cfg.chunk_size = cfgVal('cfg_chunk_size');
      cfg.max_ai_chunks = cfgVal('cfg_max_ai_chunks');
      cfg.chunk_delay = cfgVal('cfg_chunk_delay');
      cfg.ai_node_name = cfgVal('cfg_ai_node_name');
      cfg.local_location_string = cfgVal('cfg_local_location_string');
      cfg.force_node_num = cfgVal('cfg_force_node_num');
      cfg.nodes_online_window_sec = cfgVal('cfg_nodes_online_window_sec');
      cfg.max_message_log = cfgVal('cfg_max_message_log');
      const chNames = {};
      for (let i = 0; i <= 9; i++) chNames[String(i)] = cfgVal('cfg_ch_' + i) || ('Channel ' + i);
      cfg.channel_names = chNames;
      cfg.enable_twilio = cfgVal('cfg_enable_twilio');
      cfg.twilio_sid = cfgVal('cfg_twilio_sid');
      cfg.twilio_auth_token = cfgVal('cfg_twilio_auth_token');
      cfg.twilio_from_number = cfgVal('cfg_twilio_from_number');
      cfg.alert_phone_number = cfgVal('cfg_alert_phone_number');
      cfg.twilio_inbound_target = cfgVal('cfg_twilio_inbound_target');
      cfg.twilio_inbound_channel_index = cfgVal('cfg_twilio_inbound_channel_index');
      cfg.twilio_inbound_node = cfgVal('cfg_twilio_inbound_node');
      cfg.enable_smtp = cfgVal('cfg_enable_smtp');
      cfg.smtp_host = cfgVal('cfg_smtp_host');
      cfg.smtp_port = cfgVal('cfg_smtp_port');
      cfg.smtp_user = cfgVal('cfg_smtp_user');
      cfg.smtp_pass = cfgVal('cfg_smtp_pass');
      cfg.alert_email_to = cfgVal('cfg_alert_email_to');
      // Multi-Radio (v0.7.0)
      cfg.meshtastic_enabled = cfgVal('cfg_meshtastic_enabled');
      cfg.default_send_network = cfgVal('cfg_default_send_network');
      cfg.meshtastic_connect_timeout_sec = cfgVal('cfg_meshtastic_connect_timeout_sec');
      // MeshCore (v0.7.0) — merge to preserve advanced sub-keys (bridge maps, etc.)
      cfg.meshcore = Object.assign({}, (_loadedConfig && _loadedConfig.meshcore) || {}, {
        enabled: cfgVal('cfg_mc_enabled'),
        connection_type: cfgVal('cfg_mc_connection_type'),
        serial_port: cfgVal('cfg_mc_serial_port'),
        serial_baud: cfgVal('cfg_mc_serial_baud'),
        tcp_host: cfgVal('cfg_mc_tcp_host'),
        tcp_port: cfgVal('cfg_mc_tcp_port'),
        ble_address: cfgVal('cfg_mc_ble_address'),
        ble_pin: cfgVal('cfg_mc_ble_pin'),
        ble_adapter: cfgVal('cfg_mc_ble_adapter'),
        bridge_enabled: cfgVal('cfg_mc_bridge_enabled'),
        send_adverts: cfgVal('cfg_mc_send_adverts'),
        advert_interval_sec: cfgVal('cfg_mc_advert_interval_sec')
      });
      // MCP Server (v0.7.0)
      cfg.mcp = Object.assign({}, (_loadedConfig && _loadedConfig.mcp) || {}, {
        enabled: cfgVal('cfg_mcp_enabled'),
        require_auth: cfgVal('cfg_mcp_require_auth'),
        auth_token: cfgVal('cfg_mcp_auth_token'),
        allow_emergency: cfgVal('cfg_mcp_allow_emergency'),
        rate_limit_per_min: cfgVal('cfg_mcp_rate_limit_per_min')
      });
      // Web search tool calling. The Object.assign copy keeps the tuning keys that
      // have no field here (backend, region, endpoints, rate limits, deadlines):
      // a form that rebuilds the block from its own inputs alone would delete them
      // the first time anyone pressed Save.
      cfg.web_tools = Object.assign({}, (_loadedConfig && _loadedConfig.web_tools) || {}, {
        enabled: cfgVal('cfg_web_tools_enabled'),
        allow_dms: cfgVal('cfg_web_tools_allow_dms'),
        allow_channels: cfgVal('cfg_web_tools_allow_channels'),
        progress_notice: cfgVal('cfg_web_tools_progress_notice')
      });
      // WebUI access control (v0.7.6.0)
      const _wu = (_loadedConfig && _loadedConfig.webui) || {};
      cfg.webui = Object.assign({}, _wu, {
        host: cfgVal('cfg_webui_host') || '0.0.0.0',
        redact_secrets: cfgVal('cfg_webui_redact_secrets'),
        auth: Object.assign({}, _wu.auth || {}, {
          enabled: cfgVal('cfg_webui_auth_enabled'),
          username: cfgVal('cfg_webui_auth_username') || 'admin',
          password: cfgVal('cfg_webui_auth_password'),
          api_token: cfgVal('cfg_webui_auth_api_token'),
          protect_api: cfgVal('cfg_webui_auth_protect_api'),
          exempt_paths: (cfgVal('cfg_webui_auth_exempt_paths') || '').split(',').map(p => p.trim()).filter(p => p)
        })
      });
      // Firmware (v0.7.0)
      cfg.firmware = Object.assign({}, (_loadedConfig && _loadedConfig.firmware) || {}, {
        auto_check: cfgVal('cfg_fw_auto_check'),
        check_interval_sec: cfgVal('cfg_fw_check_interval_sec'),
        allow_flashing: cfgVal('cfg_fw_allow_flashing'),
        auto_update: cfgVal('cfg_fw_auto_update')
      });
      return cfg;
    }
    async function loadConfigFiles(){
      try{
        const r = await fetch('/config_editor/load');
        if(!r.ok){ throw new Error('Load failed'); }
        const data = await r.json();
        populateConfigForm(data.config || {});
        document.getElementById('cfgRawEditor').value = JSON.stringify(data.config || {}, null, 2);
        // Populate commands form + hidden textarea fallback
        const cmdData = data.commands_config || {};
        populateCommandForm(cmdData.commands || []);
        document.getElementById('cmdEditor').value = JSON.stringify(cmdData, null, 2);
        // MOTD: strip surrounding quotes if server sends JSON-encoded string
        let motdVal = data.motd || '';
        if (typeof motdVal === 'string' && motdVal.startsWith('"') && motdVal.endsWith('"')) {
          try { motdVal = JSON.parse(motdVal); } catch(e) {}
        }
        document.getElementById('motdEditor').value = motdVal;
      }catch(e){ alert('Error loading config files: '+e.message); }
    }
    async function saveConfigFiles(){
      try{
        let activeTab = document.getElementById('cfgTab').style.display !== 'none' ? 'form' : (document.getElementById('cfgRawTab').style.display !== 'none' ? 'raw' : 'form');
        let cfgJson;
        if (activeTab === 'raw') {
          let cfgText = document.getElementById('cfgRawEditor').value;
          try{ cfgJson = JSON.parse(cfgText); } catch(e){ return alert('config.json is not valid JSON: '+e.message); }
        } else {
          cfgJson = collectConfigForm();
        }
        // Collect commands from form
        let cmdJson = collectCommandForm();
        let motdText = document.getElementById('motdEditor').value;
        const r = await fetch('/config_editor/save', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ config: cfgJson, commands_config: cmdJson, motd: motdText }) });
        const res = await r.json();
        if(!r.ok){ throw new Error(res.message||'Save failed'); }
        alert('Saved. Some changes require restarting the service to take effect.');
        loadConfigFiles();
      }catch(e){ alert('Error saving: '+e.message); }
    }

    function updateMessagesUI(messages) {
      // Reverse the order to show the newest messages first
      const groups = {};
      messages.slice().reverse().forEach(m => {
        if (!m.direct && m.channel_idx != null) {
          (groups[m.channel_idx] = groups[m.channel_idx] || []).push(m);
        }
      });

      const channelDiv = document.getElementById("channelDiv");
      channelDiv.innerHTML = "";
      // Track collapsed state per channel
      if (!window._channelCollapsed) window._channelCollapsed = {};
      // Sort channels numerically (so 2 comes before 10). Render each channel in
      // its own try/catch so one malformed message can never blank the whole panel.
      Object.keys(groups).sort((a, b) => Number(a) - Number(b)).forEach(ch => {
       try {
        const name = getChannelName(ch);
        const unreadCount = groups[ch].filter(m => !isChannelMsgRead(m.timestamp, ch)).length;

        // Collapsible channel group container
        const groupDiv = document.createElement("div");
        groupDiv.className = "channel-group";

        // Channel group header (clickable to collapse)
        const headerWrap = document.createElement("div");
        headerWrap.className = "channel-group-header";
        const toggleIcon = document.createElement("span");
        toggleIcon.className = "ch-toggle" + (window._channelCollapsed[ch] ? " collapsed" : "");
        toggleIcon.textContent = "▼";
        headerWrap.appendChild(toggleIcon);
        const header = document.createElement("h3");
        header.innerHTML = `📻 ${ch} – ${name}` + (unreadCount > 0 ? ` <span style="background:var(--theme-color);color:#000;border-radius:10px;padding:1px 7px;font-size:0.8em;margin-left:6px;">${unreadCount}</span>` : '');
        headerWrap.appendChild(header);

        // v0.7.2: badge the channel with its assigned Channel Agent (if any)
        const _chAgent = (channelAgents && typeof channelAgents === 'object') ? channelAgents[String(ch)] : null;
        if (_chAgent) {
          const ab = document.createElement("span");
          ab.style.cssText = "margin-left:8px;font-size:0.72em;font-weight:bold;padding:1px 7px;border-radius:10px;background:#5b2a86;color:#fff;white-space:nowrap;";
          let lbl, tip;
          if ((_chAgent.agent || "ai") === "extension") {
            lbl = "🧩 " + (_chAgent.slug || "ext");
            tip = "This channel is routed to extension: " + (_chAgent.slug || "");
          } else {
            lbl = "🤖 " + (_chAgent.provider || "ai");
            tip = "This channel is routed to AI provider: " + (_chAgent.provider || "");
          }
          if (_chAgent.require_pin) { lbl += " 🔒"; tip += " (PIN required)"; }
          if (_chAgent.legacy) { tip += " (from Home Assistant config)"; }
          ab.textContent = lbl;
          ab.title = tip;
          header.appendChild(ab);
        }

        // Add reply button for channel
        const replyBtn = document.createElement("button");
        replyBtn.textContent = "Send";
        replyBtn.className = "reply-btn";
        replyBtn.onclick = function(e) { e.stopPropagation(); replyToMessage('broadcast', ch); };
        headerWrap.appendChild(replyBtn);

        // PING button for channel
        const chPingBtn = document.createElement("button");
        chPingBtn.textContent = "📡 PING";
        chPingBtn.className = "reply-btn";
        chPingBtn.title = "Send /PING to this channel";
        chPingBtn.onclick = function(e) { e.stopPropagation(); sendPingToChannel(ch); };
        headerWrap.appendChild(chPingBtn);

        // PONG button for channel
        const chPongBtn = document.createElement("button");
        chPongBtn.textContent = "🏓 PONG";
        chPongBtn.className = "reply-btn";
        chPongBtn.title = "Send /PONG to this channel";
        chPongBtn.onclick = function(e) { e.stopPropagation(); sendPongToChannel(ch); };
        headerWrap.appendChild(chPongBtn);

        // Mark all as read for this channel
        const markAllBtn = document.createElement("button");
        markAllBtn.textContent = "Mark all read";
        markAllBtn.className = "mark-all-read-btn";
        markAllBtn.onclick = function(e) { e.stopPropagation(); markChannelAsRead(ch); };
        headerWrap.appendChild(markAllBtn);

        // Toggle collapse on header click
        headerWrap.onclick = function() {
          window._channelCollapsed[ch] = !window._channelCollapsed[ch];
          bodyDiv.classList.toggle('collapsed');
          toggleIcon.classList.toggle('collapsed');
        };
        groupDiv.appendChild(headerWrap);

        // Channel body (messages)
        const bodyDiv = document.createElement("div");
        bodyDiv.className = "channel-group-body" + (window._channelCollapsed[ch] ? " collapsed" : "");

        groups[ch].forEach(m => {
         try {
          if (isChannelMsgRead(m.timestamp, ch)) return;
          const wrap = document.createElement("div");
          wrap.className = "message";
          if (isRecent(m.timestamp, 60)) wrap.classList.add("newMessage");
          const ts = document.createElement("div");
          ts.className = "timestamp";
          ts.textContent = `📢 ${getTZAdjusted(m.timestamp)} | ${m.node}`;
          if (m.network) {
            const isMC = (m.network === 'meshcore');
            const nb = document.createElement('span');
            nb.textContent = isMC ? 'MC' : (m.network === 'both' ? 'BOTH' : 'MT');
            nb.title = isMC ? 'MeshCore' : (m.network === 'both' ? 'Both networks' : 'Meshtastic');
            nb.style.cssText = 'margin-left:6px;font-size:0.7em;font-weight:bold;padding:1px 5px;border-radius:8px;' +
              (isMC ? 'background:#6a3df0;color:#fff;' : (m.network === 'both' ? 'background:#ff9800;color:#000;' : 'background:#1e88e5;color:#fff;'));
            ts.appendChild(nb);
          }
          const body = document.createElement("div");
          body.textContent = m.message;
          wrap.append(ts, body);

          const markBtn = document.createElement("button");
          markBtn.textContent = "Mark as read";
          markBtn.className = "mark-read-btn";
          markBtn.onclick = function() {
            if (!readChannels[ch]) readChannels[ch] = [];
            if (!readChannels[ch].includes(m.timestamp)) {
              readChannels[ch].push(m.timestamp);
              saveReadChannels();
              fetchMessagesAndNodes();
            }
          };
          wrap.appendChild(markBtn);

          const reactBtn = document.createElement('button');
          reactBtn.type = 'button';
          reactBtn.textContent = 'React';
          reactBtn.className = 'react-btn';
          const picker = document.createElement('div');
          picker.className = 'emoji-picker';
          renderEmojiPicker(picker, (emoji) => handleReactSend(reactBtn, picker, () => sendEmojiChannel(ch, emoji)));
          reactBtn.onclick = function() {
            if (reactBtn.disabled) return;
            picker.style.display = (picker.style.display === 'flex') ? 'none' : 'flex';
          };
          wrap.appendChild(reactBtn);
          wrap.appendChild(picker);

          bodyDiv.appendChild(wrap);
         } catch (err) { console.warn('channel msg render skipped:', err); }
        });
        groupDiv.appendChild(bodyDiv);
        channelDiv.appendChild(groupDiv);
       } catch (chErr) { console.warn('channel group render skipped for ch ' + ch + ':', chErr); }
      });

      // Update global reply targets
      lastDMTarget = null;
      lastChannelTarget = null;
      lastChannelNetwork = null;
      for (const m of messages) {
        if (m.direct && m.node_id != null && lastDMTarget === null) {
          lastDMTarget = m.node_id;
        }
        if (!m.direct && m.channel_idx != null && lastChannelTarget === null) {
          lastChannelTarget = m.channel_idx;
          lastChannelNetwork = m.network || null;
        }
        if (lastDMTarget != null && lastChannelTarget != null) break;
      }
    }

    // --- DM Threaded UI ---
    function updateDirectMessagesUI(messages, nodes) {
      // Group DMs by node_id, then by thread (reply_to)
      const dmDiv = document.getElementById("dmMessagesDiv");
      dmDiv.innerHTML = "";

      // Only direct messages, newest first
      let dms = messages.filter(m => m.direct && !isDMRead(m.timestamp)).slice().reverse();

      // Group by node_id
      let threads = {};
      dms.forEach(m => {
        if (!threads[m.node_id]) threads[m.node_id] = [];
        threads[m.node_id].push(m);
      });

      // Mark all as read button for DMs
      if (dms.length > 0) {
        const markAllBtn = document.createElement("button");
        markAllBtn.textContent = "Mark all as read";
        markAllBtn.className = "mark-all-read-btn";
        markAllBtn.onclick = function() {
          markAllDMsAsRead();
        };
        dmDiv.appendChild(markAllBtn);
      }

      Object.keys(threads).forEach(nodeId => {
        const node = allNodes.find(n => n.id == nodeId);
        const shortName = node ? (node.shortName || node.longName || nodeId) : nodeId;
        const threadDiv = document.createElement("div");
        threadDiv.className = "dm-thread";

        // Find root messages (no reply_to)
        let rootMsgs = threads[nodeId].filter(m => !m.reply_to);

        rootMsgs.forEach(rootMsg => {
          const wrap = document.createElement("div");
          wrap.className = "message";
          if (isRecent(rootMsg.timestamp, 60)) wrap.classList.add("newMessage");
          const ts = document.createElement("div");
          ts.className = "timestamp";
          ts.textContent = `📩 ${getTZAdjusted(rootMsg.timestamp)} | ${rootMsg.node}`;
          const body = document.createElement("div");
          body.textContent = rootMsg.message;
          wrap.append(ts, body);

          // Add reply button for root
          const replyBtn = document.createElement("button");
          replyBtn.textContent = "Reply";
          replyBtn.className = "reply-btn";
          replyBtn.onclick = function() {
            dmToNode(nodeId, shortName, rootMsg.timestamp);
          };
          wrap.appendChild(replyBtn);

          // Mark as read button for root
          const markBtn = document.createElement("button");
          markBtn.textContent = "Mark as read";
          markBtn.className = "mark-read-btn";
          markBtn.onclick = function() {
            markDMAsRead(rootMsg.timestamp);
          };
          wrap.appendChild(markBtn);

          // React button and picker for root DM
          const reactBtn = document.createElement('button');
          reactBtn.type = 'button';
          reactBtn.textContent = 'React';
          reactBtn.className = 'react-btn';
          const picker = document.createElement('div');
          picker.className = 'emoji-picker';
          renderEmojiPicker(picker, (emoji) => handleReactSend(reactBtn, picker, () => sendEmojiDirect(nodeId, emoji)));
          reactBtn.onclick = function() {
            if (reactBtn.disabled) return;
            picker.style.display = (picker.style.display === 'flex') ? 'none' : 'flex';
          };
          wrap.appendChild(reactBtn);
          wrap.appendChild(picker);

          threadDiv.appendChild(wrap);

          // Find replies to this root
          let replies = threads[nodeId].filter(m => m.reply_to === rootMsg.timestamp);
          if (replies.length) {
            const repliesDiv = document.createElement("div");
            repliesDiv.className = "thread-replies";
            replies.forEach(replyMsg => {
              const replyWrap = document.createElement("div");
              replyWrap.className = "message";
              if (isRecent(replyMsg.timestamp, 60)) replyWrap.classList.add("newMessage");
              const rts = document.createElement("div");
              rts.className = "timestamp";
              rts.textContent = `↪️ ${getTZAdjusted(replyMsg.timestamp)} | ${replyMsg.node}`;
              const rbody = document.createElement("div");
              rbody.textContent = replyMsg.message;
              replyWrap.append(rts, rbody);

              // Reply to reply (threaded)
              const replyBtn2 = document.createElement("button");
              replyBtn2.textContent = "Reply";
              replyBtn2.className = "reply-btn";
              replyBtn2.onclick = function() {
                dmToNode(nodeId, shortName, replyMsg.timestamp);
              };
              replyWrap.appendChild(replyBtn2);

              // Mark as read button for reply
              const markBtn2 = document.createElement("button");
              markBtn2.textContent = "Mark as read";
              markBtn2.className = "mark-read-btn";
              markBtn2.onclick = function() {
                markDMAsRead(replyMsg.timestamp);
              };
              replyWrap.appendChild(markBtn2);

              // React for reply
              const reactBtn2 = document.createElement('button');
              reactBtn2.type = 'button';
              reactBtn2.textContent = 'React';
              reactBtn2.className = 'react-btn';
              const picker2 = document.createElement('div');
              picker2.className = 'emoji-picker';
              renderEmojiPicker(picker2, (emoji) => handleReactSend(reactBtn2, picker2, () => sendEmojiDirect(nodeId, emoji)));
              reactBtn2.onclick = function() {
                if (reactBtn2.disabled) return;
                picker2.style.display = (picker2.style.display === 'flex') ? 'none' : 'flex';
              };
              replyWrap.appendChild(reactBtn2);
              replyWrap.appendChild(picker2);

              repliesDiv.appendChild(replyWrap);
            });
            threadDiv.appendChild(repliesDiv);
          }
        });

        dmDiv.appendChild(threadDiv);
      });
    }

    // v0.7.4.1: "Previously Seen" support. Nodes not heard from within the
    // configured window move out of the main list/map/dropdowns (unless
    // favorited), into a collapsible "Previously Seen" section where they can
    // still be favorited / DM'd / unhidden.
    const STALE_HOURS_KEY = 'meshapi_stale_hours';
    function getStaleHours() {
      const v = parseFloat(localStorage.getItem(STALE_HOURS_KEY));
      return (isNaN(v) || v < 0) ? 24 : v; // default 24h; 0 disables hiding
    }
    function setStaleHours(val) {
      let v = parseFloat(val);
      if (isNaN(v) || v < 0) v = 0;
      localStorage.setItem(STALE_HOURS_KEY, String(v));
      updateNodesUI(allNodes, false);
      try { updateNodeMap(); } catch (e) {}
      try { updateNodesUI(allNodes, true); } catch (e) {}
    }
    // Most recent time (ms) we have evidence this node was heard, from GPS
    // beacon/lastHeard data or the latest message in the feed. null = unknown.
    //
    // MeshCore nodes are handled differently from Meshtastic on purpose. A
    // Meshtastic node beacons continuously, so its lastHeard/beacon time is a
    // reliable "still on the air" signal. MeshCore nodes do NOT beacon like
    // that — they advert only occasionally and live in a persistent contact
    // book, so an old advert does NOT mean the node is gone. For MeshCore we
    // therefore consider ONLY genuine message activity (the per-node last_msg
    // epoch + the message feed) and deliberately ignore advert / last_heard so
    // that addressable contacts are never wrongly buried in "Previously Seen".
    function getNodeLastHeardMs(nodeId) {
      let best = null;
      const consider = t => {
        if (!t) return;
        const ms = Date.parse(String(t).replace(' UTC', 'Z'));
        if (!isNaN(ms)) best = (best === null) ? ms : Math.max(best, ms);
      };
      // Unix epoch seconds (MeshCore last_advert / last_heard from /nodes).
      const considerEpoch = ep => {
        if (ep == null) return;
        const n = Number(ep);
        if (!isNaN(n) && n > 0) { const ms = n * 1000; best = (best === null) ? ms : Math.max(best, ms); }
      };
      const isMeshCore = String(nodeId).startsWith('!mc-');
      const node = (window.allNodes || []).find(x => String(x.id) === String(nodeId));
      if (isMeshCore) {
        // Message activity only — advert age is not a presence signal here.
        if (node) considerEpoch(node.last_msg);
      } else {
        const gps = nodeGPSInfo[String(nodeId)];
        if (gps) { consider(gps.lastHeard); consider(gps.beacon_time); }
        if (node) { considerEpoch(node.last_heard); considerEpoch(node.last_advert); }
      }
      const msg = allMessages.slice().reverse().find(m => m.node_id == nodeId);
      if (msg) consider(msg.timestamp);
      return best;
    }
    // A node is "stale" (-> Previously Seen) when it's NOT favorited and we have
    // a concrete last-heard time older than the threshold. Nodes with no known
    // last-heard time are left visible (we can't prove they're gone).
    function isNodeStale(nodeId) {
      if (isFavoriteNode(nodeId)) return false;
      const hrs = getStaleHours();
      if (!hrs || hrs <= 0) return false; // hiding disabled
      const ms = getNodeLastHeardMs(nodeId);
      if (ms === null) return false;
      return (getNowUTC() - ms) > hrs * 3600 * 1000;
    }
    function togglePreviouslySeen() {
      window._prevSeenOpen = !window._prevSeenOpen;
      const listDiv = document.getElementById('previouslySeenListDiv');
      const icon = document.getElementById('prevSeenToggleIcon');
      if (listDiv) listDiv.style.display = window._prevSeenOpen ? 'block' : 'none';
      if (icon) icon.textContent = window._prevSeenOpen ? '▼' : '▶';
    }
    function renderPreviouslySeen(staleNodes) {
      const wrap = document.getElementById('previouslySeenWrap');
      const listDiv = document.getElementById('previouslySeenListDiv');
      const countEl = document.getElementById('prevSeenCount');
      const icon = document.getElementById('prevSeenToggleIcon');
      if (!wrap || !listDiv) return;
      if (!staleNodes || !staleNodes.length) {
        wrap.style.display = 'none';
        listDiv.innerHTML = '';
        return;
      }
      wrap.style.display = 'block';
      if (countEl) countEl.textContent = '(' + staleNodes.length + ')';
      const open = !!window._prevSeenOpen;
      if (icon) icon.textContent = open ? '▼' : '▶';
      listDiv.style.display = open ? 'block' : 'none';
      // Most recently heard first.
      staleNodes.sort((a, b) => (getNodeLastHeardMs(b.id) || 0) - (getNodeLastHeardMs(a.id) || 0));
      listDiv.innerHTML = '';
      staleNodes.forEach(n => {
        const d = buildNodeRow(n);
        d.style.opacity = '0.7';
        listDiv.appendChild(d);
      });
    }

    // Build a single node row/card element (shared by the active list and the
    // "Previously Seen" list).
    function buildNodeRow(n) {
      const d = document.createElement("div");
      d.className = "nodeItem";
      if (isRecentNode(n.id)) d.classList.add("recentNode");

      // Main line: Star (favorite) + custom name or short name + ID
      const mainLine = document.createElement("div");
      mainLine.className = "nodeMainLine";
      const isFav = isFavoriteNode(n.id);
      const customName = getCustomNodeName(n.id);

      const starBtn = document.createElement("span");
      starBtn.textContent = isFav ? '⭐' : '☆';
      starBtn.title = isFav ? 'Remove from favorites' : 'Add to favorites';
      starBtn.style.cssText = 'cursor:pointer;margin-right:4px;font-size:1.1em;';
      starBtn.onclick = (e) => { e.stopPropagation(); toggleFavoriteNode(n.id); };
      mainLine.appendChild(starBtn);

      if (customName) {
        const cName = document.createElement('span');
        cName.textContent = customName;
        cName.style.cssText = 'color:#0ff;font-weight:bold;';
        mainLine.appendChild(cName);
        const origName = document.createElement('span');
        origName.innerHTML = ` <span style="color:#888;font-size:0.85em;">(${escapeHtml(n.shortName || '')})</span> <span style="color:#ffa500;">(${escapeHtml(n.id)})</span>`;
        mainLine.appendChild(origName);
      } else {
        const nameSpan = document.createElement('span');
        nameSpan.innerHTML = `${escapeHtml(n.shortName || '')} <span style="color:#ffa500;">(${escapeHtml(n.id)})</span>`;
        mainLine.appendChild(nameSpan);
      }

      // v0.7.0: network badge (Meshtastic vs MeshCore) so both are distinguishable
      const netBadge = document.createElement('span');
      const isMC = (n.network === 'meshcore');
      netBadge.textContent = isMC ? 'MC' : 'MT';
      netBadge.title = isMC ? 'MeshCore' : 'Meshtastic';
      netBadge.style.cssText = 'margin-left:6px;font-size:0.7em;font-weight:bold;padding:1px 5px;border-radius:8px;vertical-align:middle;' +
        (isMC ? 'background:#6a3df0;color:#fff;' : 'background:#1e88e5;color:#fff;');
      mainLine.appendChild(netBadge);

      // v0.7.2.4: MQTT badge — node is being heard over MQTT (vs direct RF)
      if (n.via_mqtt) {
        const mqttBadge = document.createElement('span');
        mqttBadge.textContent = '☁ MQTT';
        mqttBadge.title = 'Heard via MQTT (not direct RF)';
        mqttBadge.style.cssText = 'margin-left:6px;font-size:0.7em;font-weight:bold;padding:1px 5px;border-radius:8px;vertical-align:middle;background:#00897b;color:#fff;';
        mainLine.appendChild(mqttBadge);
      }

      const editNameBtn = document.createElement('span');
      editNameBtn.textContent = '✏️';
      editNameBtn.title = 'Set custom name';
      editNameBtn.style.cssText = 'cursor:pointer;margin-left:6px;font-size:0.85em;opacity:0.6;';
      editNameBtn.onmouseenter = () => editNameBtn.style.opacity = '1';
      editNameBtn.onmouseleave = () => editNameBtn.style.opacity = '0.6';
      editNameBtn.onclick = (e) => { e.stopPropagation(); promptCustomNodeName(n.id, customName); };
      mainLine.appendChild(editNameBtn);

      d.appendChild(mainLine);

      // Long name (if present)
      if (n.longName && n.longName !== n.shortName) {
        const longName = document.createElement("div");
        longName.className = "nodeLongName";
        longName.textContent = n.longName;
        d.appendChild(longName);
      }

      // Info line 1: DM button (always), GPS/map, distance
      const infoLine1 = document.createElement("div");
      infoLine1.className = "nodeInfoLine";
      let gps = nodeGPSInfo[String(n.id)];

      // DM button - always available for all nodes
      const dmBtn = document.createElement("button");
      dmBtn.textContent = "💬 DM";
      dmBtn.className = "reply-btn";
      dmBtn.onclick = () => dmToNode(n.id, n.shortName || n.longName || n.id);
      infoLine1.appendChild(dmBtn);

      // PING button
      const pingBtn = document.createElement("button");
      pingBtn.textContent = "📡 PING";
      pingBtn.className = "reply-btn";
      pingBtn.title = "Send /PING to this node";
      pingBtn.onclick = () => sendPingToNode(n.id, n.shortName || n.longName || n.id);
      infoLine1.appendChild(pingBtn);

      // PONG button
      const pongBtn = document.createElement("button");
      pongBtn.textContent = "🏓 PONG";
      pongBtn.className = "reply-btn";
      pongBtn.title = "Send /PONG to this node";
      pongBtn.onclick = () => sendPongToNode(n.id, n.shortName || n.longName || n.id);
      infoLine1.appendChild(pongBtn);

      if (gps && gps.lat != null && gps.lon != null) {
        // Map buttons container - keep Show on Map and Google Maps on same line
        const mapBtns = document.createElement("span");
        mapBtns.style.cssText = "display:inline-flex;gap:6px;align-items:center;";

        // Show on Map button - fly to node on the Leaflet map
        const showMapBtn = document.createElement("button");
        showMapBtn.textContent = "📍 Show on Map";
        showMapBtn.className = "reply-btn";
        showMapBtn.title = "Highlight this node on the map";
        showMapBtn.onclick = () => flyToNode(n.id);
        mapBtns.appendChild(showMapBtn);

        // Google Maps link
        const mapA = document.createElement("a");
        mapA.href = `https://www.google.com/maps/search/?api=1&query=${gps.lat},${gps.lon}`;
        mapA.target = "_blank";
        mapA.className = "nodeMapBtn";
        mapA.title = "Open in Google Maps";
        mapA.innerHTML = "🗺️ Google Maps";
        mapBtns.appendChild(mapA);

        infoLine1.appendChild(mapBtns);

        // Distance
        let effectiveGPS = getEffectiveMyGPS();
        if (effectiveGPS && effectiveGPS.lat != null && effectiveGPS.lon != null) {
          let dist = calcDistance(effectiveGPS.lat, effectiveGPS.lon, gps.lat, gps.lon);
          if (dist < 99999) {
            const distSpan = document.createElement("span");
            distSpan.className = "nodeGPS";
            distSpan.title = "Approximate distance";
            distSpan.innerHTML = `📏 ${dist.toFixed(2)} km`;
            infoLine1.appendChild(distSpan);
          }
        }
      }
      d.appendChild(infoLine1);

      // Info line 2: Hops
      const infoLine3 = document.createElement("div");
      infoLine3.className = "nodeInfoLine";
      // Only show hops if available and not null/undefined/""
      if (gps && gps.hops != null && gps.hops !== "" && gps.hops !== undefined) {
        const hops = document.createElement("span");
        hops.className = "nodeHops";
        hops.title = "Hops from this node";
        hops.innerHTML = `⛓️ ${gps.hops} hop${gps.hops==1?"":"s"}`;
        infoLine3.appendChild(hops);
        d.appendChild(infoLine3);
      }
      // If hops is not available, do not show this section at all

      // Info line 3 (last): Beacon/reporting time and last heard
      const infoLine2 = document.createElement("div");
      infoLine2.className = "nodeInfoLine";
      if (gps && gps.lastHeard) {
        const lastHeard = document.createElement("span");
        lastHeard.className = "nodeBeacon";
        lastHeard.title = "Last heard from this node";
        lastHeard.innerHTML = `📡 Last heard: ${getTZAdjusted(gps.lastHeard)}`;
        infoLine2.appendChild(lastHeard);
      }
      if (gps && gps.beacon_time) {
        const beacon = document.createElement("span");
        beacon.className = "nodeBeacon";
        beacon.title = "Last beacon/reporting time";
        beacon.innerHTML = `🕒 Beacon: ${getTZAdjusted(gps.beacon_time)}`;
        infoLine2.appendChild(beacon);
      }
      d.appendChild(infoLine2);
      return d;
    }

    function updateNodesUI(nodes, isDest) {
      // isDest: false = available nodes panel, true = destination node dropdown
      if (!isDest) {
        const list = document.getElementById("nodeListDiv");
        let filter = document.getElementById('nodeSearch').value.toLowerCase();
        const netFilterEl = document.getElementById('nodeNetFilter');
        const netFilter = netFilterEl ? netFilterEl.value : 'all';
        list.innerHTML = "";
        let filtered = nodes.filter(n =>
          (netFilter === 'all' || (n.network || 'meshtastic') === netFilter) && (
          (n.shortName && n.shortName.toLowerCase().includes(filter)) ||
          (n.longName && n.longName.toLowerCase().includes(filter)) ||
          String(n.id).toLowerCase().includes(filter))
        );
        // v0.7.4.1: split nodes not heard from recently (and not favorited) into
        // a separate "Previously Seen" section; keep the rest in the main list.
        const activeNodes = filtered.filter(n => !isNodeStale(n.id));
        const staleNodes  = filtered.filter(n => isNodeStale(n.id));
        // Sort: group by network (Meshtastic first, then MeshCore), each
        // group internally ordered by the chosen sort. This yields separate
        // on-screen sections per network.
        const netRank = n => ((n.network || 'meshtastic') === 'meshcore' ? 1 : 0);
        activeNodes.sort((a, b) => {
          const r = netRank(a) - netRank(b);
          if (r !== 0) return r;
          return compareNodes(a, b);
        });

        // Section header helper
        let lastNet = null;
        if (!window._nodeNetCollapsed) window._nodeNetCollapsed = {};
        function addNetSection(net) {
          const isMC = (net === 'meshcore');
          const collapsed = !!window._nodeNetCollapsed[net];
          const hdr = document.createElement('div');
          hdr.className = 'nodeNetSection';
          hdr.dataset.net = net;
          const count = activeNodes.filter(x => (x.network || 'meshtastic') === net).length;
          hdr.innerHTML = `<span class="nodeNetToggle" style="display:inline-block;width:14px;">${collapsed ? '▶' : '▼'}</span>` +
            `<span style="font-size:1.05em;">${isMC ? '🟣 MeshCore' : '📡 Meshtastic'}</span>` +
            ` <span style="opacity:0.7;font-size:0.85em;">(${count})</span>`;
          hdr.style.cssText = 'margin:10px 0 4px;padding:4px 8px;font-weight:bold;border-radius:6px;cursor:pointer;user-select:none;' +
            'border-left:4px solid ' + (isMC ? '#6a3df0' : '#1e88e5') + ';' +
            'background:' + (isMC ? 'rgba(106,61,240,0.12)' : 'rgba(30,136,229,0.12)') + ';color:#fff;';
          hdr.title = 'Click to collapse/expand this network';
          hdr.onclick = function() {
            window._nodeNetCollapsed[net] = !window._nodeNetCollapsed[net];
            updateNodesUI(allNodes, false);
          };
          list.appendChild(hdr);
        }

        activeNodes.forEach(n => {
          const thisNet = (n.network || 'meshtastic');
          if (thisNet !== lastNet) { addNetSection(thisNet); lastNet = thisNet; }
          if (window._nodeNetCollapsed[thisNet]) return; // section collapsed
          const d = buildNodeRow(n);
          list.appendChild(d);
        });

        // Render the "Previously Seen" section (stale, non-favorited nodes).
        renderPreviouslySeen(staleNodes);
      } else {
        const sel  = document.getElementById("destNode");
        const prevNode = sel.value;
        sel.innerHTML  = "<option value=''>--Select Node--</option>";
        let filter = document.getElementById('destNodeSearch').value.toLowerCase();
        let filtered = nodes.filter(n =>
          !isNodeStale(n.id) && (
          (n.shortName && n.shortName.toLowerCase().includes(filter)) ||
          (n.longName && n.longName.toLowerCase().includes(filter)) ||
          String(n.id).toLowerCase().includes(filter))
        );
        filtered.forEach(n => {
          const opt = document.createElement("option");
          opt.value = n.id;
          const tag = (n.network === 'meshcore') ? '🟣' : '📡';
          opt.innerHTML = `${tag} ${n.shortName} (${n.id})`;
          sel.append(opt);
        });
        sel.value = prevNode;
      }
    }

    function filterNodes(val, isDest) {
      updateNodesUI(allNodes, isDest);
    }

    // --- Node Map (Leaflet) ---
    let nodeMapInstance = null;
    let nodeMapMarkers = [];
    let mapUserInteracted = false;
    let mapLastNodeCount = 0;
    function toggleNodeMap(btn) {
      const panel = document.getElementById('nodeMapPanel');
      const isCollapsed = panel.classList.toggle('collapsed');
      btn.textContent = isCollapsed ? 'Show Map' : 'Hide Map';
      if (!isCollapsed) {
        setTimeout(function() {
          if (!nodeMapInstance) {
            nodeMapInstance = L.map('nodeMap').setView([0, 0], 2);
            nodeMapInstance.on('zoomstart dragstart', function() { mapUserInteracted = true; });
            applyMapTileLayer();
          }
          nodeMapInstance.invalidateSize();
          updateNodeMap();
        }, 100);
      }
    }
    // Map DM mini-box state
    let mapDmTargetId = null;
    let mapDmTargetName = '';
    function openMapDm(nodeId, shortName) {
      mapDmTargetId = nodeId;
      mapDmTargetName = shortName;
      document.getElementById('mapDmTo').textContent = '💬 DM to ' + shortName;
      document.getElementById('mapDmMsg').value = '@' + shortName + ': ';
      document.getElementById('mapDmBox').style.display = 'block';
      document.getElementById('mapDmMsg').focus();
    }
    function closeMapDm() {
      document.getElementById('mapDmBox').style.display = 'none';
      mapDmTargetId = null;
    }
    function sendMapDm() {
      let msg = document.getElementById('mapDmMsg').value.trim();
      if (!msg || !mapDmTargetId) return;
      fetch('/ui_send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'message=' + encodeURIComponent(msg) + '&destination_node=' + encodeURIComponent(mapDmTargetId)
      }).then(r => { if (r.ok) { closeMapDm(); } else { alert('Send failed'); } }).catch(e => alert('Error: ' + e));
    }

    function sendPingToNode(nodeId, shortName) {
      if (!nodeId) return;
      fetch('/ui_send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'message=' + encodeURIComponent('/PING') + '&destination_node=' + encodeURIComponent(nodeId)
      }).then(r => {
        if (r.ok) { alert('PING sent to ' + (shortName || nodeId)); }
        else { alert('PING failed'); }
      }).catch(e => alert('Error: ' + e));
    }

    function sendPongToNode(nodeId, shortName) {
      if (!nodeId) return;
      fetch('/ui_send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'message=' + encodeURIComponent('/PONG') + '&destination_node=' + encodeURIComponent(nodeId)
      }).then(r => {
        if (r.ok) { alert('PONG sent to ' + (shortName || nodeId)); }
        else { alert('PONG failed'); }
      }).catch(e => alert('Error: ' + e));
    }

    // Wrapper functions for mapDmBox inline handlers
    function sendMapPing() { sendPingToNode(mapDmTargetId, mapDmTargetName); }
    function sendMapPong() { sendPongToNode(mapDmTargetId, mapDmTargetName); }

    function sendPingToChannel(channelIdx) {
      fetch('/ui_send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'message=' + encodeURIComponent('/PING') + '&channel_index=' + encodeURIComponent(channelIdx)
      }).then(r => {
        if (r.ok) { alert('PING sent to channel ' + channelIdx); }
        else { alert('PING failed'); }
      }).catch(e => alert('Error: ' + e));
    }

    function sendPongToChannel(channelIdx) {
      fetch('/ui_send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'message=' + encodeURIComponent('/PONG') + '&channel_index=' + encodeURIComponent(channelIdx)
      }).then(r => {
        if (r.ok) { alert('PONG sent to channel ' + channelIdx); }
        else { alert('PONG failed'); }
      }).catch(e => alert('Error: ' + e));
    }

    // Node-to-marker lookup for fly-to from Available Nodes list
    let nodeMarkerLookup = {};

    function flyToNode(nodeId) {
      let marker = nodeMarkerLookup[String(nodeId)];
      if (!marker || !nodeMapInstance) return;
      // Ensure map panel is visible (uncollapse if needed)
      let panel = document.getElementById('nodeMapPanel');
      if (panel && panel.classList.contains('collapsed')) {
        panel.classList.remove('collapsed');
        setTimeout(function() {
          if (nodeMapInstance) nodeMapInstance.invalidateSize();
          updateNodeMap();
        }, 100);
      }
      // Scroll map into view
      panel.scrollIntoView({ behavior: 'smooth', block: 'center' });
      setTimeout(function() {
        nodeMapInstance.invalidateSize();
        nodeMapInstance.flyTo(marker.getLatLng(), 15, { duration: 1 });
        setTimeout(function() { marker.openPopup(); }, 600);
      }, 300);
    }

    function getMapFilter() {
      try { return localStorage.getItem('meshapi_map_filter') || 'all'; } catch(e) { return 'all'; }
    }
    function onMapFilterChange() {
      const el = document.getElementById('mapNetFilter');
      if (el) { try { localStorage.setItem('meshapi_map_filter', el.value); } catch(e){} }
      mapLastNodeCount = -1; // force a re-fit when the filter changes
      updateNodeMap();
    }
    // Merge live GPS from the /nodes poll (esp. MeshCore adv_lat/adv_lon) into
    // nodeGPSInfo. The server only renders nodeGPSInfo once at page load, so
    // positions discovered AFTER load (common for MeshCore contacts) were never
    // mapped until a manual refresh. This keeps the map live for both networks.
    function mergeLiveNodeGPS() {
      if (!Array.isArray(allNodes)) return;
      // Convert a unix epoch (seconds) to the "YYYY-MM-DD HH:MM:SS UTC" format
      // used elsewhere in nodeGPSInfo, so live MeshCore data displays/sorts the
      // same as the server-rendered Meshtastic data.
      const epochToUtc = ep => {
        const n = Number(ep);
        if (!ep || isNaN(n) || n <= 0) return null;
        return new Date(n * 1000).toISOString().replace('T', ' ').replace(/[.][0-9]+Z$/, ' UTC');
      };
      for (const n of allNodes) {
        if (n == null) continue;
        const key = String(n.id);
        const prev = nodeGPSInfo[key] || {};
        const merged = Object.assign({}, prev, {
          network: n.network || prev.network || 'meshtastic',
        });
        if (n.lat != null && n.lon != null) { merged.lat = n.lat; merged.lon = n.lon; }
        // MeshCore last-heard/advert epochs -> keep nodeGPSInfo fresh between reloads.
        const lh = epochToUtc(n.last_heard);
        if (lh) merged.lastHeard = lh;
        const adv = epochToUtc(n.last_advert);
        if (adv) merged.beacon_time = adv;
        nodeGPSInfo[key] = merged;
      }
    }
    function updateNodeMap() {
      if (!nodeMapInstance) return;
      mergeLiveNodeGPS();
      const mapFilter = getMapFilter();
      // Clear existing markers
      nodeMapMarkers.forEach(m => nodeMapInstance.removeLayer(m));
      nodeMapMarkers = [];
      nodeMarkerLookup = {};
      let bounds = [];
      let shownCount = 0;
      // Add markers for all nodes with GPS
      for (let nid in nodeGPSInfo) {
        let gps = nodeGPSInfo[nid];
        if (gps && gps.lat != null && gps.lon != null) {
          let node = allNodes.find(n => String(n.id) === nid);
          let isMC = (gps.network === 'meshcore') || (node && node.network === 'meshcore');
          let isFav = isFavoriteNode(nid);
          // Apply the map filter (All / Favorites / Meshtastic / MeshCore)
          if (mapFilter === 'favorites' && !isFav) continue;
          if (mapFilter === 'meshtastic' && isMC) continue;
          if (mapFilter === 'meshcore' && !isMC) continue;
          // v0.7.4.1: hide "Previously Seen" (stale, non-favorited) nodes from the map.
          if (isNodeStale(nid)) continue;
          let name = node ? (node.shortName || nid) : nid;
          let longName = node && node.longName ? node.longName : '';
          let cName = getCustomNodeName(nid);
          let favStar = isFavoriteNode(nid) ? '⭐ ' : '';
          // Build popup with DM + Google Maps buttons. Node names are
          // attacker-controllable over the air, so escape before interpolating.
          let displayName = cName ? `${escapeHtml(cName)} <span style="color:#888;font-size:0.85em;">(${escapeHtml(name)})</span>` : escapeHtml(name);
          // For the onclick handlers below: JSON.stringify produces a correctly
          // escaped JS string literal (quotes, backslashes, control chars), and
          // escapeHtml then makes it safe inside the double-quoted attribute.
          // Note: JSON.stringify supplies its own surrounding quotes.
          let nameJs = escapeHtml(JSON.stringify(name == null ? '' : String(name)));
          let nidJs = escapeHtml(JSON.stringify(nid == null ? '' : String(nid)));
          let popup = `<b>${favStar}${displayName}</b>`;
          if (longName) popup += `<br>${escapeHtml(longName)}`;
          popup += `<br>ID: ${escapeHtml(nid)}`;
          popup += `<br>📍 ${gps.lat.toFixed(5)}, ${gps.lon.toFixed(5)}`;
          if (gps.lastHeard) popup += `<br>Last heard: ${gps.lastHeard}`;
          if (gps.hops != null) popup += `<br>Hops: ${gps.hops}`;
          popup += `<br><div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;align-items:center;">`;
          popup += `<button onclick="openMapDm(${nidJs},${nameJs})" style="background:var(--theme-color);color:#000;border:none;padding:4px 8px;border-radius:5px;cursor:pointer;font-weight:bold;font-size:0.85em;">💬 DM</button>`;
          popup += `<button onclick="sendPingToNode(${nidJs},${nameJs})" style="background:#2196f3;color:#fff;border:none;padding:4px 8px;border-radius:5px;cursor:pointer;font-weight:bold;font-size:0.85em;">📡 PING</button>`;
          popup += `<button onclick="sendPongToNode(${nidJs},${nameJs})" style="background:#9c27b0;color:#fff;border:none;padding:4px 8px;border-radius:5px;cursor:pointer;font-weight:bold;font-size:0.85em;">🏓 PONG</button>`;
          popup += `<a href='https://www.google.com/maps/search/?api=1&query=${gps.lat},${gps.lon}' target='_blank' style='background:#34a853;color:#fff;border:none;padding:4px 8px;border-radius:5px;text-decoration:none;font-weight:bold;font-size:0.85em;'>🗺️ Maps</a>`;
          popup += `</div>`;
          // v0.7.0: distinguish networks on the map. MeshCore = purple dot, Meshtastic = default blue pin.
          let netName = isMC ? 'MeshCore' : 'Meshtastic';
          // v0.7.2.4: flag nodes heard via MQTT (not direct RF).
          let viaMqtt = !!(node && node.via_mqtt) || !!gps.via_mqtt;
          if (viaMqtt) popup += `<br><span style="color:#26a69a;font-weight:bold;">☁ Heard via MQTT</span>`;
          let netHdr = (isMC ? '🟣 MeshCore' : '🔵 Meshtastic') + (viaMqtt ? ' · ☁ MQTT' : '');
          popup = `<div style="font-size:0.75em;font-weight:bold;color:${isMC ? '#a98bff' : '#7ec3ff'};margin-bottom:2px;">${netHdr}</div>` + popup;
          // Create marker with permanent shortname tooltip
          let marker;
          if (isMC) {
            marker = L.circleMarker([gps.lat, gps.lon], {
              radius: 8, color: '#6a3df0', fillColor: '#a98bff', fillOpacity: 0.9, weight: 2
            }).bindPopup(popup, {maxWidth: 400});
          } else if (viaMqtt) {
            // MQTT-heard Meshtastic node = teal circle marker (vs direct-RF blue pin)
            marker = L.circleMarker([gps.lat, gps.lon], {
              radius: 8, color: '#00897b', fillColor: '#4db6ac', fillOpacity: 0.9, weight: 2
            }).bindPopup(popup, {maxWidth: 400});
          } else {
            marker = L.marker([gps.lat, gps.lon]).bindPopup(popup, {maxWidth: 400});
          }
          marker.bindTooltip(escapeHtml(cName || name) + (isMC ? ' [MC]' : ' [MT]') + (viaMqtt ? ' ☁' : ''), { permanent: true, direction: 'right', offset: [12, 0], className: 'leaflet-marker-label' });
          marker.addTo(nodeMapInstance);
          nodeMapMarkers.push(marker);
          nodeMarkerLookup[nid] = marker;
          bounds.push([gps.lat, gps.lon]);
          shownCount++;
        }
      }
      // Add connected node marker (your own radio). Shown for All / Meshtastic
      // filters; hidden when filtering to MeshCore-only or Favorites-only.
      let effGPS = getEffectiveMyGPS();
      if (effGPS && effGPS.lat != null && effGPS.lon != null && (mapFilter === 'all' || mapFilter === 'meshtastic')) {
        let myMarker = L.circleMarker([effGPS.lat, effGPS.lon], {
          radius: 8, color: '#00ff00', fillColor: '#00ff00', fillOpacity: 0.8
        }).bindPopup('<b>Connected Node (You)</b><br>📍 ' + effGPS.lat.toFixed(5) + ', ' + effGPS.lon.toFixed(5));
        myMarker.bindTooltip('You', { permanent: true, direction: 'right', offset: [12, 0], className: 'leaflet-marker-label' });
        myMarker.addTo(nodeMapInstance);
        nodeMapMarkers.push(myMarker);
        bounds.push([effGPS.lat, effGPS.lon]);
      }
      const cntEl = document.getElementById('mapFilterCount');
      if (cntEl) cntEl.textContent = shownCount + (shownCount === 1 ? ' node' : ' nodes');
      if (bounds.length > 0 && (!mapUserInteracted || bounds.length !== mapLastNodeCount)) {
        nodeMapInstance.fitBounds(bounds, { padding: [30, 30], maxZoom: 14 });
        mapLastNodeCount = bounds.length;
      }
    }

    // Track recently discovered nodes (seen in last hour)
    function isRecentNode(nodeId) {
      // Find the latest message from this node
      let found = allMessages.slice().reverse().find(m => m.node_id == nodeId);
      if (!found) return false;
      return isRecent(found.timestamp, 60);
    }

    function highlightRecentNodes(nodes) {
      // Called after updateNodesUI
      // No-op: handled by .recentNode class in updateNodesUI
    }

    // Show latest inbound message in ticker, dismissable, timeout after 30s, and persist dismiss across refreshes
    function showLatestMessageTicker(messages) {
      // Show both channel and direct inbound messages, but not outgoing (WebUI, Discord, Twilio, DiscordPoll, AI_NODE_NAME)
      // and not AI responses (reply_to is not null)
      let inbound = messages.filter(m =>
        m.node !== "WebUI" &&
        m.node !== "Discord" &&
        m.node !== "Twilio" &&
        m.node !== "DiscordPoll" &&
        m.node !== """ + json.dumps(AI_NODE_NAME) + """ &&
        (!m.reply_to) && // Only show original messages, not replies (AI responses)
        (
          // For DMs: not marked as read
          (m.direct && !isDMRead(m.timestamp)) ||
          // For channel messages: not marked as read
          (!m.direct && m.channel_idx != null && !isChannelMsgRead(m.timestamp, m.channel_idx))
        )
      );
      if (!inbound.length) return hideTicker();
      let latest = inbound[inbound.length - 1];
      if (!latest || !latest.message) return hideTicker();

      // If dismissed, don't show
      if (isTickerDismissed(latest.timestamp)) return hideTicker();

      // Only show ticker if not already shown for this message
      if (tickerLastShownTimestamp === latest.timestamp) return;
      tickerLastShownTimestamp = latest.timestamp;

  let ticker = document.getElementById('ticker');
  let tContainer = document.getElementById('ticker-container');
      let tickerMsg = ticker.querySelector('p');
      tickerMsg.textContent = latest.message;
  if (tContainer) tContainer.style.display = 'flex';
  ticker.style.display = 'block';

      // Show dismiss button at far right, on top
      let dismissBtn = ticker.querySelector('.dismiss-btn');
      if (!dismissBtn) {
        dismissBtn = document.createElement('button');
        dismissBtn.textContent = "Dismiss";
        dismissBtn.className = "dismiss-btn";
        dismissBtn.onclick = function(e) {
          e.stopPropagation();
          ticker.style.display = 'none';
          if (tContainer) tContainer.style.display = 'none';
          setTickerDismissed(latest.timestamp);
          if (tickerTimeout) clearTimeout(tickerTimeout);
        };
        ticker.appendChild(dismissBtn);
      } else {
        // Always update dismiss button to dismiss this message
        dismissBtn.onclick = function(e) {
          e.stopPropagation();
          ticker.style.display = 'none';
          if (tContainer) tContainer.style.display = 'none';
          setTickerDismissed(latest.timestamp);
          if (tickerTimeout) clearTimeout(tickerTimeout);
        };
      }

      // Remove after 30s and persist dismiss (persist across refresh)
      if (tickerTimeout) clearTimeout(tickerTimeout);
      tickerTimeout = setTimeout(() => {
        ticker.style.display = 'none';
        if (tContainer) tContainer.style.display = 'none';
        setTickerDismissed(latest.timestamp);
        tickerLastShownTimestamp = null;
      }, 30000);
    }

    function hideTicker() {
      let ticker = document.getElementById('ticker');
      let tContainer = document.getElementById('ticker-container');
      ticker.style.display = 'none';
      if (tContainer) tContainer.style.display = 'none';
      tickerLastShownTimestamp = null;
      if (tickerTimeout) {
        clearTimeout(tickerTimeout);
        tickerTimeout = null;
      }
    }

    function pollStatus() {
      fetch("/connection_status")
        .then(r => r.json())
        .then(d => {
          const s = document.getElementById("connectionStatus");
          // Per-network status (v0.7.0): show Meshtastic and/or MeshCore distinctly.
          fetch("/api/networks").then(r => r.json()).then(net => {
            const parts = [];
            let anyConnected = false;
            let allConnected = true;
            const mt = net.meshtastic || {};
            const mc = net.meshcore || {};
            if (mt.enabled) {
              const ok = !!mt.connected;
              anyConnected = anyConnected || ok;
              allConnected = allConnected && ok;
              parts.push(`📡 Meshtastic: ${ok ? 'Connected' : (mt.error || 'Disconnected')} ${ok ? '🟢' : '🔴'}`);
            }
            if (mc.enabled || mc.connected) {
              const ok = !!mc.connected;
              anyConnected = anyConnected || ok;
              allConnected = allConnected && ok;
              let extra = ok && mc.contacts != null ? ` (${mc.contacts} contacts)` : '';
              // v0.7.5.0: when disconnected, surface *why* (signal/pin/adapter) so a
              // BLE bring-up doesn't require reading server logs. Data from meshcore.diag/ble.
              if (!ok) {
                const b = mc.ble || null, dg = mc.diag || null;
                const bits = [];
                if (b && b.found === true && b.rssi != null) bits.push(`signal ${b.rssi} dBm`);
                else if (b && b.found === false) bits.push('node not seen in scan');
                if (dg && dg.last_error_hint) bits.push(dg.last_error_hint);
                else if (dg && dg.last_error) bits.push(dg.last_error);
                if (bits.length) extra = ` — ${bits.join('; ')}`;
              }
              parts.push(`🟣 MeshCore: ${ok ? 'Connected' : 'Disconnected'}${extra} ${ok ? '🟢' : '🔴'}`);
            }
            if (!parts.length) {
              // Fallback to legacy single-status display.
              parts.push(d.status === 'Connected' ? 'Connected' : `Connection Error: ${d.error || 'Disconnected'}`);
              anyConnected = d.status === 'Connected';
              allConnected = anyConnected;
            }
            s.style.display = "block";
            s.style.minHeight = allConnected ? "20px" : "28px";
            s.style.background = allConnected ? "green" : (anyConnected ? "#b8860b" : "red");
            s.innerHTML = parts.join('&nbsp;&nbsp;|&nbsp;&nbsp;');
          }).catch(() => {
            // Network endpoint failed: legacy behavior.
            if (d.status !== "Connected") {
              s.style.display = "block"; s.style.background = "red"; s.style.minHeight = "28px";
              s.textContent = `Connection Error: ${d.error || 'Disconnected'}`;
            } else {
              s.style.display = "block"; s.style.background = "green"; s.style.minHeight = "20px";
              s.textContent = "Connected";
            }
          });
        })
        .catch(e => console.error(e));
    }
    setInterval(pollStatus, 5000);

    // v0.7.0: adapt the UI to whichever radios are present (Meshtastic / MeshCore / both)
    function adaptNetworksUI() {
      fetch("/api/networks")
        .then(r => r.json())
        .then(d => {
          const mtOn = !!(d.meshtastic && d.meshtastic.enabled);
          const mcOn = !!(d.meshcore && (d.meshcore.enabled || d.meshcore.connected));
          // v0.7.4.1: feed the unified "Broadcast to" selector. Rebuild its
          // options only when the set of active radios actually changes.
          if (_sendNetState.mt !== mtOn || _sendNetState.mc !== mcOn) {
            _sendNetState = { mt: mtOn, mc: mcOn };
            refreshBroadcastChannels();
          }
          const badge = document.getElementById('networksBadge');
          if (badge) {
            const parts = [];
            if (mtOn) parts.push('Meshtastic ' + (d.meshtastic.connected ? '🟢' : '🔴'));
            if (mcOn) parts.push('MeshCore ' + (d.meshcore.connected ? '🟢' : '🔴'));
            badge.textContent = parts.join('  ·  ');
            badge.style.display = parts.length ? 'inline-block' : 'none';
          }
        })
        .catch(e => console.error(e));
    }
    setInterval(adaptNetworksUI, 8000);
    adaptNetworksUI();

    // v0.7.0: software/firmware update notifications (Mesh-API / Meshtastic / MeshCore)
    let _updatesData = null;
    function refreshUpdatesBadge() {
      fetch('/api/firmware/status').then(r => r.json()).then(d => {
        if (!d || d.available === false) return;
        _updatesData = d;
        const badge = document.getElementById('updatesBadge');
        const n = d.updates_available || 0;
        if (badge) {
          if (n > 0) { badge.textContent = n; badge.style.display = 'inline-block'; }
          else { badge.style.display = 'none'; }
        }
        const modal = document.getElementById('updatesModal');
        if (modal && modal.style.display === 'flex') renderUpdates(d);
      }).catch(() => {});
    }
    setInterval(refreshUpdatesBadge, 60000);
    setTimeout(refreshUpdatesBadge, 4000);

    // v0.7.2: keep channel-agent badges/editor fresh (assignments rarely change)
    setTimeout(refreshChannelAgents, 1800);
    setInterval(refreshChannelAgents, 30000);

    // v0.7.3: show/refresh the cross-network Channel Bridge button + state
    setTimeout(refreshChannelBridge, 2200);
    setInterval(refreshChannelBridge, 30000);

    // v0.7.2.2: real-time mesh traffic monitor (green->red activity graph)
    function drawTraffic(d) {
      const canvas = document.getElementById('trafficCanvas');
      if (!canvas) return;
      const rxArr = d.rx || [], txArr = d.tx || [];
      const n = Math.max(rxArr.length, txArr.length, 1);
      // Crisp rendering: match the backing store to the displayed size.
      const cssW = canvas.clientWidth || 600;
      const cssH = canvas.clientHeight || 90;
      const dpr = window.devicePixelRatio || 1;
      if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
        canvas.width = Math.round(cssW * dpr);
        canvas.height = Math.round(cssH * dpr);
      }
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, cssW, cssH);
      const peak = Math.max(1, d.peak || 1);
      const slot = cssW / n;
      const barW = Math.max(1, slot * 0.7);
      // Color ramp green (low) -> yellow -> red (high) by intensity.
      function rampColor(frac) {
        frac = Math.max(0, Math.min(1, frac));
        let r, g;
        if (frac < 0.5) { r = Math.round(510 * frac); g = 200; }
        else { r = 255; g = Math.round(200 - 200 * (frac - 0.5) * 2); }
        return 'rgb(' + r + ',' + g + ',60)';
      }
      for (let i = 0; i < n; i++) {
        const rx = rxArr[i] || 0, tx = txArr[i] || 0;
        const total = rx + tx;
        if (total <= 0) continue;
        const frac = total / peak;
        const h = Math.max(2, frac * (cssH - 6));
        const x = i * slot + (slot - barW) / 2;
        ctx.fillStyle = rampColor(frac);
        ctx.fillRect(x, cssH - h, barW, h);
        // thin TX marker on top portion (amber) so direction is visible
        if (tx > 0) {
          const txh = Math.max(1, (tx / Math.max(total, 1)) * h);
          ctx.fillStyle = 'rgba(255,179,0,0.85)';
          ctx.fillRect(x, cssH - h, barW, Math.min(txh, 3));
        }
      }
      const stats = document.getElementById('trafficStats');
      const winSec = (d.seconds || trafficWindowSeconds());
      if (stats) stats.textContent = '▾' + (d.total_rx || 0) + ' rx  ▴' + (d.total_tx || 0) + ' tx (' + trafficWindowLabel(winSec) + ')';
    }
    function trafficWindowSeconds() {
      const sel = document.getElementById('trafficWindow');
      const v = sel ? parseInt(sel.value, 10) : 60;
      return (v && v > 0) ? v : 60;
    }
    function trafficWindowLabel(sec) {
      if (sec >= 3600) return (sec / 3600) + (sec === 3600 ? ' hour' : ' hours');
      if (sec >= 60) return (sec / 60) + ' min';
      return sec + 's';
    }
    function onTrafficWindowChange() {
      const sel = document.getElementById('trafficWindow');
      if (sel) localStorage.setItem('trafficWindow', sel.value);
      const lbl = document.getElementById('trafficWindowLabel');
      if (lbl) lbl.textContent = 'green = light · red = heavy traffic · last ' + trafficWindowLabel(trafficWindowSeconds());
      fetchTraffic();
    }
    function fetchTraffic() {
      const sec = document.querySelector('#sortableContainer [data-section="trafficMonitor"]');
      if (sec && sec.style.display === 'none') return; // skip when hidden
      const win = trafficWindowSeconds();
      fetch('/api/traffic?seconds=' + win + '&buckets=120').then(r => r.json()).then(drawTraffic).catch(() => {});
    }
    (function initTrafficWindow() {
      const saved = localStorage.getItem('trafficWindow');
      const sel = document.getElementById('trafficWindow');
      if (sel && saved) { sel.value = saved; }
      const lbl = document.getElementById('trafficWindowLabel');
      if (lbl) lbl.textContent = 'green = light · red = heavy traffic · last ' + trafficWindowLabel(trafficWindowSeconds());
    })();
    setTimeout(fetchTraffic, 1000);
    setInterval(fetchTraffic, 3000);
    window.addEventListener('resize', function() { setTimeout(fetchTraffic, 150); });

    // v0.7.2.2: emergency alert flashing box + modal (must be cleared by the user)
    function getClearedEmergencies() {
      try { return JSON.parse(localStorage.getItem('clearedEmergencies') || '[]'); }
      catch (e) { return []; }
    }
    function saveClearedEmergencies(arr) {
      localStorage.setItem('clearedEmergencies', JSON.stringify(arr.slice(-300)));
    }
    function activeEmergencies() {
      const cleared = getClearedEmergencies();
      return (allMessages || []).filter(m => m && m.emergency === true && !cleared.includes(m.timestamp));
    }
    function refreshEmergencyAlerts() {
      const box = document.getElementById('emergencyAlertBox');
      if (!box) return;
      const active = activeEmergencies();
      if (active.length > 0) {
        box.style.display = '';
        const cnt = document.getElementById('emergencyAlertCount');
        if (cnt) cnt.textContent = active.length > 1 ? ' (' + active.length + ')' : '';
        // Audible cue on a newly-seen emergency
        if (active.length > (window._lastEmergencyCount || 0)) {
          try { playIncomingSound(true, null); } catch (e) {}
        }
        // If the modal is open, refresh it live
        const modal = document.getElementById('emergencyModal');
        if (modal && modal.style.display === 'flex') renderEmergencyList(active);
      } else {
        box.style.display = 'none';
        const modal = document.getElementById('emergencyModal');
        if (modal && modal.style.display === 'flex') closeEmergencyModal();
      }
      window._lastEmergencyCount = active.length;
    }
    function renderEmergencyList(active) {
      const list = document.getElementById('emergencyList');
      if (!list) return;
      list.innerHTML = '';
      if (!active.length) {
        list.innerHTML = '<div style="color:#888;">No active emergency alerts.</div>';
        return;
      }
      active.slice().reverse().forEach(m => {
        const nid = m.node_id != null ? String(m.node_id) : '';
        const node = (allNodes || []).find(n => String(n.id) === nid);
        const card = document.createElement('div');
        card.style.cssText = 'border:1px solid #ff5252;border-radius:8px;padding:10px 12px;margin-bottom:10px;background:#1a0a0a;';

        const net = m.network ? (m.network === 'meshcore' ? 'MeshCore' : (m.network === 'both' ? 'Both' : 'Meshtastic')) : '';
        const hdr = document.createElement('div');
        hdr.style.cssText = 'font-weight:bold;color:#ff8a8a;';
        hdr.textContent = '🚨 ' + getTZAdjusted(m.timestamp) + (net ? ' · ' + net : '');
        card.appendChild(hdr);

        const body = document.createElement('div');
        body.style.cssText = 'margin:4px 0;color:#fff;font-size:1.05em;';
        const who = document.createElement('strong');
        who.textContent = m.node ? (m.node + ': ') : '';
        body.appendChild(who);
        body.appendChild(document.createTextNode(m.message || ''));
        card.appendChild(body);

        // Node information line
        const infoParts = [];
        if (node) {
          if (node.longName) infoParts.push('Name: ' + node.longName);
          if (node.shortName) infoParts.push('Short: ' + node.shortName);
        }
        if (nid) infoParts.push('ID: ' + nid);
        if (node && node.hops != null) infoParts.push('Hops: ' + node.hops);
        if (infoParts.length) {
          const info = document.createElement('div');
          info.style.cssText = 'color:#bbb;font-size:0.85em;';
          info.textContent = infoParts.join(' · ');
          card.appendChild(info);
        }

        // Action buttons (built with addEventListener — no inline-quote pitfalls)
        const btnRow = document.createElement('div');
        btnRow.style.cssText = 'margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;';
        if (nid) {
          const replyBtn = document.createElement('button');
          replyBtn.className = 'reply-btn';
          replyBtn.textContent = 'Reply';
          replyBtn.addEventListener('click', () => dmToNode(nid, (node && node.shortName) ? node.shortName : nid));
          btnRow.appendChild(replyBtn);
          const mapBtn = document.createElement('button');
          mapBtn.className = 'reply-btn';
          mapBtn.textContent = 'Show on Map';
          mapBtn.addEventListener('click', () => flyToNode(nid));
          btnRow.appendChild(mapBtn);
        }
        const clearBtn = document.createElement('button');
        clearBtn.className = 'mark-read-btn';
        clearBtn.textContent = '✓ Clear this alert';
        clearBtn.addEventListener('click', () => clearEmergency(m.timestamp));
        btnRow.appendChild(clearBtn);
        card.appendChild(btnRow);

        list.appendChild(card);
      });
    }
    function openEmergencyModal() {
      const modal = document.getElementById('emergencyModal');
      if (!modal) return;
      renderEmergencyList(activeEmergencies());
      modal.style.display = 'flex';
    }
    function closeEmergencyModal() {
      const modal = document.getElementById('emergencyModal');
      if (modal) modal.style.display = 'none';
    }
    function clearEmergency(ts) {
      const cleared = getClearedEmergencies();
      if (!cleared.includes(ts)) cleared.push(ts);
      saveClearedEmergencies(cleared);
      refreshEmergencyAlerts();
    }
    function clearAllEmergencies() {
      const cleared = getClearedEmergencies();
      activeEmergencies().forEach(m => { if (!cleared.includes(m.timestamp)) cleared.push(m.timestamp); });
      saveClearedEmergencies(cleared);
      refreshEmergencyAlerts();
      closeEmergencyModal();
    }

    function openUpdatesModal() {
      document.getElementById('updatesModal').style.display = 'flex';
      if (_updatesData) renderUpdates(_updatesData);
      else { document.getElementById('updatesList').innerHTML = '<div style="color:#888;">Loading…</div>'; refreshUpdatesBadge(); }
    }
    function closeUpdatesModal() { document.getElementById('updatesModal').style.display = 'none'; }

    function checkUpdatesNow() {
      const list = document.getElementById('updatesList');
      list.innerHTML = '<div style="color:#888;">Checking GitHub for the latest versions…</div>';
      fetch('/api/firmware/check', { method: 'POST' }).then(r => r.json()).then(res => {
        if (res.ok && res.status) { _updatesData = Object.assign(_updatesData || {}, res.status); renderUpdates(_updatesData); refreshUpdatesBadge(); }
        else { list.innerHTML = '<div style="color:#e53935;">Check failed: ' + (res.error || 'unknown') + '</div>'; }
      }).catch(e => { list.innerHTML = '<div style="color:#e53935;">Error: ' + e + '</div>'; });
    }

    function _updateRow(title, icon, cur, latest, available, url, extra) {
      const color = available ? '#ffb300' : '#4caf50';
      const status = available
        ? `<span style="color:#ffb300;font-weight:bold;">Update available → ${latest || '?'}</span>`
        : (latest ? `<span style="color:#4caf50;">Up to date</span>` : `<span style="color:#888;">Unknown</span>`);
      let html = `<div style="border-left:4px solid ${color};background:#161616;border-radius:6px;padding:10px 12px;margin-bottom:10px;">`;
      html += `<div style="font-weight:bold;font-size:1.05em;">${icon} ${title}</div>`;
      html += `<div style="color:#ccc;margin:4px 0;">Installed: <code>${cur || 'unknown'}</code> &nbsp; ${status}</div>`;
      if (extra) html += `<div style="color:#aaa;font-size:0.85em;">${extra}</div>`;
      if (available && url) html += `<a href="${url}" target="_blank" style="color:#4fc3f7;">View release ↗</a>`;
      html += `</div>`;
      return html;
    }

    function renderUpdates(d) {
      const list = document.getElementById('updatesList');
      const at = document.getElementById('updatesCheckedAt');
      if (at) at.textContent = d.checked_at ? ('Last checked: ' + d.checked_at) : '';
      const chans = d.channels || {};
      let html = '';
      const a = d.mesh_api || {};
      html += _updateRow('MESH-API', '🛰️', a.current, a.latest, a.update_available, a.url,
        a.update_available ? 'A newer MESH-API release is available. <code>git pull</code> or download from GitHub.' : '');
      const mt = d.meshtastic || {};
      const mtDev = (mt.device && (mt.device.hw_model || mt.device.pio_env)) ? `Device: ${mt.device.hw_model || ''} (${mt.device.pio_env || '?'})` : 'No Meshtastic device detected';
      html += _updateRow('Meshtastic firmware', '📡', mt.current, mt.latest, mt.update_available, mt.url, mtDev +
        _channelPicker('meshtastic', chans.meshtastic || 'stable') +
        (mt.update_available && d.allow_flashing ? ' <button class="reply-btn" onclick="flashMeshtastic()">⚡ Flash latest</button>' :
         (mt.update_available ? ' — flashing disabled (enable firmware.allow_flashing or use the web flasher)' : '')));
      const mc = d.meshcore || {};
      const mcDev = (mc.device && mc.device.model) ? `Device: ${mc.device.model}` : (mc.current ? '' : 'No MeshCore device detected');
      html += _updateRow('MeshCore firmware', '🟣', mc.current, mc.latest, mc.update_available, mc.url, (mcDev ||
        'MeshCore firmware updates use the vendor web flasher.') + _channelPicker('meshcore', chans.meshcore || 'stable'));
      const fl = d.flashing || {};
      if (fl.active) html += `<div style="color:#ffb300;">⚡ Flashing in progress: ${fl.progress || ''}</div>`;
      list.innerHTML = html;
    }

    function _channelPicker(which, current) {
      const opt = (v, label) => `<option value="${v}"${v === current ? ' selected' : ''}>${label}</option>`;
      return `<div style="margin-top:6px;">Release channel: ` +
        `<select onchange="setFirmwareChannel('${which}', this.value)" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:2px 6px;">` +
        opt('stable', '🟢 Stable') + opt('beta', '🟡 Beta') + opt('alpha', '🔴 Alpha') + `</select></div>`;
    }

    function setFirmwareChannel(which, channel) {
      const list = document.getElementById('updatesList');
      list.innerHTML = '<div style="color:#888;">Switching ' + which + ' to ' + channel + ' channel and re-checking…</div>';
      fetch('/api/firmware/channel', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({which: which, channel: channel}) })
        .then(r => r.json()).then(res => {
          if (res.ok && res.status) { _updatesData = Object.assign(_updatesData || {}, res.status); renderUpdates(_updatesData); refreshUpdatesBadge(); }
          else { list.innerHTML = '<div style="color:#e53935;">Failed: ' + (res.error || 'unknown') + '</div>'; }
        }).catch(e => { list.innerHTML = '<div style="color:#e53935;">Error: ' + e + '</div>'; });
    }

    function flashMeshtastic() {
      if (!confirm('Flash the latest Meshtastic firmware to the connected ESP32 device? The radio will be OFFLINE during flashing. Do not unplug it.')) return;
      const list = document.getElementById('updatesList');
      list.innerHTML = '<div style="color:#ffb300;">⚡ Flashing… do not unplug the device. This can take a few minutes.</div>';
      fetch('/api/firmware/flash', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({confirm: true}) })
        .then(r => r.json()).then(res => {
          if (res.ok) list.innerHTML = '<div style="color:#4caf50;">✅ Flash complete. The radio is reconnecting.</div>';
          else if (res.web_flasher) list.innerHTML = '<div style="color:#ffb300;">' + (res.message||'') + '</div><a href="' + res.web_flasher + '" target="_blank" style="color:#4fc3f7;">Open web flasher ↗</a>';
          else list.innerHTML = '<div style="color:#e53935;">' + (res.message || res.error || 'Flash failed') + '</div>';
          setTimeout(refreshUpdatesBadge, 3000);
        }).catch(e => { list.innerHTML = '<div style="color:#e53935;">Error: ' + e + '</div>'; });
    }

    // v0.7.4.1 (revamp): the Send box has a Broadcast / Direct mode and, in
    // Broadcast mode, an independent per-network picker. The user ticks any of
    // 📡 Meshtastic / 🟣 MeshCore / 🌉 Bridged and chooses a channel for each
    // ticked network; one Send fans the message out to every ticked target.
    let _mtChannels = null;            // snapshot of server-rendered Meshtastic channels
    let _mcChannelsCache = [];         // last-known MeshCore channels
    let _sendNetState = { mt: true, mc: false };
    let _sendMode = 'broadcast';
    function snapshotMtChannels() {
      if (_mtChannels) return;
      const chan = document.getElementById('mtChannelSel');
      if (!chan) return;
      _mtChannels = [...chan.querySelectorAll('option')].map(o => {
        const m = o.textContent.match(/([0-9]+) *- *(.+)$/);
        return { index: parseInt(o.value, 10), name: m ? m[2].trim() : ('Channel ' + o.value) };
      });
    }
    function setSendMode(mode) {
      _sendMode = (mode === 'direct') ? 'direct' : 'broadcast';
      const bcast = document.getElementById('broadcastPanel');
      const direct = document.getElementById('directPanel');
      const bBtn = document.getElementById('modeBtnBroadcast');
      const dBtn = document.getElementById('modeBtnDirect');
      if (bcast) bcast.style.display = (_sendMode === 'broadcast') ? 'block' : 'none';
      if (direct) direct.style.display = (_sendMode === 'direct') ? 'block' : 'none';
      const on = 'background:var(--theme-color); color:#000;';
      const off = 'background:transparent; color:var(--theme-color);';
      const base = 'flex:1; padding:8px; border-radius:8px; border:1px solid var(--theme-color); font-weight:bold; cursor:pointer;';
      if (bBtn) bBtn.style.cssText = base + (_sendMode === 'broadcast' ? on : off);
      if (dBtn) dBtn.style.cssText = base + (_sendMode === 'direct' ? on : off);
      if (_sendMode === 'direct') _updateDmNetHint(); else _updateBroadcastHint();
    }
    // Apply the active-radio state to the broadcast picker: show only the rows
    // for radios that exist, keep at least one network ticked, and reveal the
    // Bridged option only when BOTH radios are present.
    function applyBroadcastNetRows() {
      const mt = _sendNetState.mt, mc = _sendNetState.mc;
      const rowMt = document.getElementById('netRowMt');
      const rowMc = document.getElementById('netRowMc');
      const rowBr = document.getElementById('netRowBridge');
      const chkMt = document.getElementById('netChkMt');
      const chkMc = document.getElementById('netChkMc');
      const chkBr = document.getElementById('netChkBridge');
      if (rowMt) rowMt.style.display = mt ? 'flex' : 'none';
      if (rowMc) rowMc.style.display = mc ? 'flex' : 'none';
      if (rowBr) rowBr.style.display = (mt && mc) ? 'flex' : 'none';
      // Don't let a hidden network stay ticked.
      if (chkMt && !mt) chkMt.checked = false;
      if (chkMc && !mc) chkMc.checked = false;
      if (chkBr && !(mt && mc)) chkBr.checked = false;
      // Guarantee at least one ticked network so Send always has a target.
      if (chkMt && chkMc && chkBr &&
          !chkMt.checked && !chkMc.checked && !chkBr.checked) {
        if (mt) chkMt.checked = true; else if (mc) chkMc.checked = true;
      }
      onNetCheckChange();
    }
    function onNetCheckChange() {
      const chkMt = document.getElementById('netChkMt');
      const chkMc = document.getElementById('netChkMc');
      const chkBr = document.getElementById('netChkBridge');
      const selMt = document.getElementById('mtChannelSel');
      const selMc = document.getElementById('mcChannelSel');
      const selBr = document.getElementById('bridgeChannelSel');
      if (selMt) selMt.disabled = !(chkMt && chkMt.checked);
      if (selMc) selMc.disabled = !(chkMc && chkMc.checked);
      if (selBr) selBr.disabled = !(chkBr && chkBr.checked);
      [['netChkMt','mtChannelSel'],['netChkMc','mcChannelSel'],['netChkBridge','bridgeChannelSel']].forEach(([c,s]) => {
        const chk = document.getElementById(c), sel = document.getElementById(s);
        if (sel) sel.style.opacity = (chk && chk.checked) ? '1' : '0.45';
      });
      _updateBroadcastHint();
    }
    function _updateBroadcastHint() {
      const hint = document.getElementById('broadcastHint');
      if (!hint) return;
      const targets = collectBroadcastTargets();
      if (!targets.length) { hint.textContent = '⚠️ Tick at least one network to broadcast.'; hint.style.color = '#e53935'; return; }
      hint.style.color = '#888';
      const parts = targets.map(t => {
        if (t.net === 'meshtastic') return '📡 MT ch ' + t.idx;
        if (t.net === 'meshcore') return '🟣 MC ch ' + t.idx;
        return '🌉 both ch ' + t.idx;
      });
      hint.textContent = 'Will send to: ' + parts.join('  ·  ');
    }
    // Build the list of selected broadcast targets from the ticked networks.
    function collectBroadcastTargets() {
      const out = [];
      const chkMt = document.getElementById('netChkMt');
      const chkMc = document.getElementById('netChkMc');
      const chkBr = document.getElementById('netChkBridge');
      const selMt = document.getElementById('mtChannelSel');
      const selMc = document.getElementById('mcChannelSel');
      const selBr = document.getElementById('bridgeChannelSel');
      if (_sendNetState.mt && chkMt && chkMt.checked && selMt && selMt.value !== '')
        out.push({ net: 'meshtastic', idx: parseInt(selMt.value, 10) });
      if (_sendNetState.mc && chkMc && chkMc.checked && selMc && selMc.value !== '')
        out.push({ net: 'meshcore', idx: parseInt(selMc.value, 10) });
      if (_sendNetState.mt && _sendNetState.mc && chkBr && chkBr.checked && selBr && selBr.value !== '')
        out.push({ net: 'both', idx: parseInt(selBr.value, 10) });
      return out;
    }
    // (Re)populate the MeshCore channel dropdown from the radio, then refresh UI.
    function refreshBroadcastChannels(force) {
      snapshotMtChannels();
      if (_sendNetState.mc) {
        fetch('/api/meshcore/channels').then(r => r.json()).then(chs => {
          if (Array.isArray(chs)) _mcChannelsCache = chs;
          _renderMcChannelOptions();
          _renderBridgeChannelOptions();
          applyBroadcastNetRows();
        }).catch(() => { _renderMcChannelOptions(); _renderBridgeChannelOptions(); applyBroadcastNetRows(); });
      } else {
        _mcChannelsCache = [];
        _renderMcChannelOptions();
        _renderBridgeChannelOptions();
        applyBroadcastNetRows();
      }
    }
    function _renderMcChannelOptions() {
      const sel = document.getElementById('mcChannelSel');
      if (!sel) return;
      const prev = sel.value;
      const chs = _mcChannelsCache || [];
      sel.innerHTML = chs.length
        ? chs.map(c => `<option value="${c.index}">${c.index} - ${c.name}</option>`).join('')
        : '<option value="">(no MeshCore channels)</option>';
      if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
    }
    // The Bridged dropdown routes the SAME channel index to both networks, so
    // each option spells out BOTH destinations: the Meshtastic channel name and
    // the MeshCore channel name for that index (e.g. "2 → 📡 BOT_CHAT + 🟣 Channel 2").
    function _renderBridgeChannelOptions() {
      const sel = document.getElementById('bridgeChannelSel');
      if (!sel) return;
      snapshotMtChannels();
      const prev = sel.value;
      const mtCh = _mtChannels || [];
      const mcByIdx = {};
      (_mcChannelsCache || []).forEach(c => { mcByIdx[c.index] = c.name; });
      if (!mtCh.length) return; // keep server-rendered fallback if snapshot missing
      sel.innerHTML = mtCh.map(c => {
        const mcName = (mcByIdx[c.index] != null) ? mcByIdx[c.index] : ('Channel ' + c.index);
        return `<option value="${c.index}">${c.index} → 📡 ${c.name} + 🟣 ${mcName}</option>`;
      }).join('');
      if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
    }
    // Select a broadcast channel for a network (used by reply buttons). Ticks
    // that network, switches to broadcast mode, and sets its dropdown.
    function selectBroadcastChannel(idx, network) {
      setSendMode('broadcast');
      let chkId, selId;
      if (network === 'meshcore') { chkId = 'netChkMc'; selId = 'mcChannelSel'; }
      else if (network === 'both') { chkId = 'netChkBridge'; selId = 'bridgeChannelSel'; }
      else { chkId = 'netChkMt'; selId = 'mtChannelSel'; }
      const chk = document.getElementById(chkId);
      const sel = document.getElementById(selId);
      if (chk && chk.closest('.net-row') && chk.closest('.net-row').style.display !== 'none') chk.checked = true;
      if (sel && [...sel.options].some(o => o.value === String(idx))) sel.value = String(idx);
      onNetCheckChange();
    }
    function _updateDmNetHint() {
      const dest = document.getElementById('destNode');
      const hint = document.getElementById('dmNetHint');
      if (!dest || !hint) return;
      const v = dest.value || '';
      if (!v) { hint.textContent = ''; return; }
      hint.textContent = String(v).startsWith('!mc-') ? '🟣 Direct message via MeshCore.' : '📡 Direct message via Meshtastic.';
    }
    function showSendStatus(msg, isError) {
      const el = document.getElementById('sendStatus');
      if (!el) return;
      el.textContent = msg || '';
      el.style.color = isError ? '#e53935' : '#4caf50';
    }
    function submitSendForm(ev) {
      if (ev) ev.preventDefault();
      const msg = document.getElementById('messageBox').value.trim();
      if (!msg) { showSendStatus('Enter a message first.', true); return false; }
      let body;
      if (_sendMode === 'direct') {
        const dest = document.getElementById('destNode').value;
        if (!dest) { showSendStatus('Select a destination node.', true); return false; }
        body = 'message=' + encodeURIComponent(msg) + '&destination_node=' + encodeURIComponent(dest);
      } else {
        const targets = collectBroadcastTargets();
        if (!targets.length) { showSendStatus('Tick at least one network to broadcast.', true); return false; }
        // Encode as a comma-separated list of "<net>:<idx>" tokens (mt/mc/both).
        const tokens = targets.map(t => {
          const pfx = t.net === 'meshcore' ? 'mc' : t.net === 'both' ? 'both' : 'mt';
          return pfx + ':' + t.idx;
        });
        body = 'message=' + encodeURIComponent(msg) + '&targets=' + encodeURIComponent(tokens.join(','));
      }
      showSendStatus('Sending…', false);
      fetch('/ui_send', { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body })
        .then(r => {
          if (r.ok || r.redirected) {
            document.getElementById('messageBox').value = '';
            updateCharCounter();
            showSendStatus('✓ Sent', false);
            setTimeout(() => showSendStatus('', false), 2500);
            fetchMessagesAndNodes();
          } else { showSendStatus('Send failed (' + r.status + ')', true); }
        })
        .catch(e => showSendStatus('Error: ' + e, true));
      return false;
    }
    (function(){
      ['mtChannelSel','mcChannelSel','bridgeChannelSel'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('change', _updateBroadcastHint);
      });
      const dest = document.getElementById('destNode');
      if (dest) dest.addEventListener('change', _updateDmNetHint);
    })();

    function onPageLoad() {
      setInterval(fetchMessagesAndNodes, 10000);
      fetchMessagesAndNodes();
      setSendMode('broadcast'); // Set initial mode
      // Populate quick emoji bar
      const bar = document.getElementById('quickEmojiBar');
      if (bar) {
        bar.innerHTML = '';
        COMMON_EMOJIS.forEach(e => {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'emoji-btn';
          b.textContent = e;
          b.title = 'Insert emoji ' + e;
          b.setAttribute('aria-label', 'Insert emoji ' + e);
          b.onclick = () => quickSendEmojiFromForm(e);
          bar.appendChild(b);
        });
      }
      // Populate map DM emoji bar
      const mapBar = document.getElementById('mapDmEmojiBar');
      if (mapBar) {
        mapBar.innerHTML = '';
        COMMON_EMOJIS.forEach(e => {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'emoji-btn';
          b.textContent = e;
          b.title = 'Insert emoji ' + e;
          b.style.fontSize = '0.85em';
          b.style.padding = '2px 4px';
          b.onclick = () => {
            const ta = document.getElementById('mapDmMsg');
            if (!ta) return;
            const start = ta.selectionStart ?? ta.value.length;
            const end = ta.selectionEnd ?? ta.value.length;
            ta.value = ta.value.slice(0, start) + e + ' ' + ta.value.slice(end);
            ta.selectionStart = ta.selectionEnd = start + e.length + 1;
            ta.focus();
          };
          mapBar.appendChild(b);
        });
      }
      initCharChunkCounter();
      snapshotMtChannels();
      refreshBroadcastChannels();
      const _sh = document.getElementById('staleHoursInput');
      if (_sh) _sh.value = getStaleHours();
    }
  window.addEventListener("load", () => { onPageLoad(); pollStatus(); });

    // --- Discord Messages Section ---
    function updateDiscordMessagesUI(messages) {
      // Only show Discord messages if any exist
      let discordMsgs = messages.filter(m => m.node === "Discord" || m.node === "DiscordPoll");
      let discordSection = document.getElementById("discordSection");
      let discordDiv = document.getElementById("discordMessagesDiv");
      if (discordMsgs.length === 0) {
        discordSection.style.display = "none";
        discordDiv.innerHTML = "";
        return;
      }
      discordSection.style.display = "block";
      discordDiv.innerHTML = "";
      discordMsgs.forEach(m => {
        const wrap = document.createElement("div");
        wrap.className = "message";
        if (isRecent(m.timestamp, 60)) wrap.classList.add("newMessage");
        const ts = document.createElement("div");
        ts.className = "timestamp";
        ts.textContent = `💬 ${getTZAdjusted(m.timestamp)} | ${m.node}`;
        const body = document.createElement("div");
        body.textContent = m.message;
        wrap.append(ts, body);
        discordDiv.appendChild(wrap);
      });
    }
  </script>
  <script>
    // Char/Chunk counter for Send a Message
    const MAX_CHUNK_SIZE_JS = """ + str(MAX_CHUNK_SIZE) + """;
    const MAX_CHUNKS_JS = """ + str(MAX_CHUNKS) + """;
    function updateCharCounter() {
      const ta = document.getElementById('messageBox');
      if (!ta) return;
      const text = ta.value || '';
      const chars = text.length;
      const chunks = Math.min(MAX_CHUNKS_JS, Math.ceil(chars / MAX_CHUNK_SIZE_JS) || 0);
      const maxChars = MAX_CHUNK_SIZE_JS * MAX_CHUNKS_JS;
      const cc = document.getElementById('charCounter');
      if (cc) {
        cc.textContent = `Characters: ${chars}/${maxChars}, Chunks: ${chunks}/${MAX_CHUNKS_JS}`;
      }
    }
    function initCharChunkCounter() {
      const ta = document.getElementById('messageBox');
      if (!ta) return;
      if (!ta.dataset.counterBound) {
        ['input','change','keyup','paste'].forEach(evt => ta.addEventListener(evt, updateCharCounter));
        ta.dataset.counterBound = 'true';
      }
      updateCharCounter();
    }

    // Config backup and restart helpers
    function downloadConfigBackup() {
      // Navigate to endpoint to trigger browser download
      window.open('/config_editor/backup', '_blank');
    }
    async function restartMeshAI() {
      if (!confirm('Restart MESH-API now?')) return;
      // Ask for type of restart
      const hard = confirm('Click OK for a full (hard) restart or Cancel for a quick (soft) restart.');
      try {
        const r = await fetch('/restart', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: hard ? 'hard' : 'soft' }) });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.message || 'Failed');
        alert('Restart requested (' + (hard ? 'hard' : 'soft') + '). The connection may drop briefly.');
      } catch (e) {
        alert('Restart failed: ' + e.message);
      }
    }
  </script>
</head>
<body>

<canvas id="meshBgCanvas" aria-hidden="true"></canvas>

<div id="disclaimerOverlay">
  <div class="disclaimer-box" style="max-width:640px;">
    <!-- Step 1: Welcome -->
    <div id="wizStep1" class="wiz-step">
      <h2>🚀 Welcome to MESH-API</h2>
      <div class="disclaimer-text">
        <p>Thank you for using <strong>MESH-API</strong> — a powerful API and WebUI for <a href="https://meshtastic.org/" target="_blank" style="color:var(--theme-color);">Meshtastic</a> and <a href="https://meshcore.net/" target="_blank" style="color:var(--theme-color);">MeshCore</a> mesh networking devices.</p>
        <p style="color:#888;font-size:0.85em;">This is beta software under active development. It is <strong>NOT ASSOCIATED</strong> with the official Meshtastic or MeshCore projects. Use at your own risk.</p>
        <p>Let's get your node configured in a few quick steps.</p>
      </div>
      <div class="disclaimer-btns">
        <button class="btn-accept" onclick="wizNext(2)">Get Started →</button>
        <button class="btn-accept" style="background:#555;" onclick="acceptDisclaimer()">Skip Setup</button>
      </div>
    </div>
    <!-- Step 2: Connection -->
    <div id="wizStep2" class="wiz-step" style="display:none;">
      <h2>🔌 Step 1: Meshtastic Radio</h2>
      <div class="disclaimer-text" style="text-align:left;">
        <p>How is your <strong>Meshtastic</strong> device connected? (You can also run a <strong>MeshCore-only</strong> node — just uncheck the box below and configure MeshCore on the next step.)</p>
        <div style="display:flex;align-items:center;gap:6px;margin:10px 0;"><input type="checkbox" id="wiz_meshtastic_enabled" checked style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_meshtastic_enabled" style="color:#ccc;font-size:0.9em;">Enable Meshtastic radio (uncheck for a MeshCore-only node)</label></div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:12px 0;">
          <div><label style="color:#ccc;font-size:0.9em;">Serial Port</label><input type="text" id="wiz_serial_port" value="/dev/ttyUSB0" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div><label style="color:#ccc;font-size:0.9em;">Serial Baud</label><input type="number" id="wiz_serial_baud" value="460800" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
        <div style="margin:8px 0;color:#aaa;font-size:0.85em;">— or use Wi-Fi / Bluetooth —</div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
          <div style="display:flex;align-items:center;gap:6px;"><input type="checkbox" id="wiz_use_wifi" style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_use_wifi" style="color:#ccc;font-size:0.9em;">Use Wi-Fi</label></div>
          <div></div>
          <div><label style="color:#ccc;font-size:0.9em;">Wi-Fi Host</label><input type="text" id="wiz_wifi_host" placeholder="192.168.x.x" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div><label style="color:#ccc;font-size:0.9em;">Wi-Fi Port</label><input type="number" id="wiz_wifi_port" value="4403" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div style="display:flex;align-items:center;gap:6px;grid-column:1/-1;"><input type="checkbox" id="wiz_use_bluetooth" style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_use_bluetooth" style="color:#ccc;font-size:0.9em;">Use Bluetooth</label></div>
          <div style="grid-column:1/-1;"><label style="color:#ccc;font-size:0.9em;">BLE Address</label><input type="text" id="wiz_ble_address" placeholder="" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
      </div>
      <div class="disclaimer-btns"><button class="btn-accept" style="background:#555;" onclick="wizNext(1)">← Back</button><button class="btn-accept" onclick="wizNext(5)">Next →</button></div>
    </div>
    <!-- Step 2: MeshCore Radio -->
    <div id="wizStep5" class="wiz-step" style="display:none;">
      <h2>🟣 Step 2: MeshCore Radio</h2>
      <div class="disclaimer-text" style="text-align:left;">
        <p><a href="https://meshcore.net/" target="_blank" style="color:var(--theme-color);">MeshCore</a> is now a first-class radio. Enable it to run MeshCore alongside Meshtastic (or on its own). Leave it disabled if you only use Meshtastic.</p>
        <div style="display:flex;align-items:center;gap:6px;margin:10px 0;"><input type="checkbox" id="wiz_mc_enabled" style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_mc_enabled" style="color:#ccc;font-size:0.9em;">Enable MeshCore radio</label></div>
        <div style="margin:10px 0;"><label style="color:#ccc;font-size:0.9em;">Connection Type</label>
          <select id="wiz_mc_conn" onchange="wizMcShowConn()" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;">
            <option value="serial">Serial (USB)</option><option value="tcp">TCP / Wi-Fi</option><option value="ble">Bluetooth (BLE)</option>
          </select>
        </div>
        <div id="wiz_mc_serial_fields" style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:8px 0;">
          <div><label style="color:#ccc;font-size:0.9em;">Serial Port</label><input type="text" id="wiz_mc_serial_port" value="/dev/ttyUSB1" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div><label style="color:#ccc;font-size:0.9em;">Serial Baud</label><input type="number" id="wiz_mc_serial_baud" value="115200" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
        <div id="wiz_mc_tcp_fields" style="display:none;grid-template-columns:1fr 1fr;gap:10px;margin:8px 0;">
          <div><label style="color:#ccc;font-size:0.9em;">TCP Host</label><input type="text" id="wiz_mc_tcp_host" placeholder="192.168.1.100" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div><label style="color:#ccc;font-size:0.9em;">TCP Port</label><input type="number" id="wiz_mc_tcp_port" value="5000" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
        <div id="wiz_mc_ble_fields" style="display:none;margin:8px 0;">
          <div><label style="color:#ccc;font-size:0.9em;">BLE Address / Name</label><input type="text" id="wiz_mc_ble_address" placeholder="address, node name, or blank = auto-scan" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div style="margin-top:8px;"><label style="color:#ccc;font-size:0.9em;">BLE Pairing PIN</label><input type="text" id="wiz_mc_ble_pin" placeholder="6-digit passkey (if required)" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:8px 0;">
          <div style="display:flex;align-items:center;gap:6px;"><input type="checkbox" id="wiz_mc_send_adverts" checked style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_mc_send_adverts" style="color:#ccc;font-size:0.9em;">Send adverts</label></div>
          <div style="display:flex;align-items:center;gap:6px;"><input type="checkbox" id="wiz_mc_bridge" checked style="accent-color:var(--theme-color);width:18px;height:18px;"><label for="wiz_mc_bridge" style="color:#ccc;font-size:0.9em;">Bridge channels MT⇄MC</label></div>
        </div>
      </div>
      <div class="disclaimer-btns"><button class="btn-accept" style="background:#555;" onclick="wizNext(2)">← Back</button><button class="btn-accept" onclick="wizNext(3)">Next →</button></div>
    </div>
    <!-- Step 3: AI Provider -->
    <div id="wizStep3" class="wiz-step" style="display:none;">
      <h2>🤖 Step 3: AI Provider</h2>
      <div class="disclaimer-text" style="text-align:left;">
        <p>Select your AI backend (you can change this later in Settings).</p>
        <div style="margin:10px 0;"><label style="color:#ccc;font-size:0.9em;">Provider</label>
          <select id="wiz_ai_provider" onchange="wizShowProvider()" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;">
            <option value="">None / Skip</option>
            <option value="lmstudio">LM Studio</option><option value="openai">OpenAI</option><option value="ollama">Ollama</option>
            <option value="claude">Claude</option><option value="gemini">Gemini</option><option value="grok">Grok</option>
            <option value="openrouter">OpenRouter</option><option value="groq">Groq</option><option value="deepseek">DeepSeek</option>
            <option value="mistral">Mistral</option><option value="openai_compatible">OpenAI Compatible</option>
          </select>
        </div>
        <div id="wizProviderFields" style="display:grid;grid-template-columns:1fr;gap:8px;margin-top:10px;"></div>
      </div>
      <div class="disclaimer-btns"><button class="btn-accept" style="background:#555;" onclick="wizNext(5)">← Back</button><button class="btn-accept" onclick="wizNext(4)">Next →</button></div>
    </div>
    <!-- Step 4: Node Identity -->
    <div id="wizStep4" class="wiz-step" style="display:none;">
      <h2>📻 Step 4: Node Identity</h2>
      <div class="disclaimer-text" style="text-align:left;">
        <p>Give your node a name and location.</p>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:12px 0;">
          <div><label style="color:#ccc;font-size:0.9em;">Node Name</label><input type="text" id="wiz_node_name" placeholder="Mesh-API-Alpha" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
          <div><label style="color:#ccc;font-size:0.9em;">Location</label><input type="text" id="wiz_location" placeholder="@ My Location" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        </div>
        <div style="margin:10px 0;"><label style="color:#ccc;font-size:0.9em;">Channel 0 Name</label><input type="text" id="wiz_ch0" value="LongFast" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;"></div>
        <div style="margin:10px 0;"><label style="color:#ccc;font-size:0.9em;">Default Send Network</label>
          <select id="wiz_send_network" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;">
            <option value="auto">Auto (all active radios)</option><option value="meshtastic">Meshtastic only</option><option value="meshcore">MeshCore only</option><option value="both">Both</option>
          </select>
        </div>
      </div>
      <div class="disclaimer-btns"><button class="btn-accept" style="background:#555;" onclick="wizNext(3)">← Back</button><button class="btn-accept" onclick="wizFinish()">Finish Setup ✓</button></div>
    </div>
  </div>
</div>
<div id="disclaimerDeclined" style="display:none;"></div>
<script>
  const wizProviderMeta = {
    lmstudio: [{id:'wiz_lmstudio_url',label:'URL',ph:'http://localhost:1234/v1/chat/completions'},{id:'wiz_lmstudio_model',label:'Model',ph:'model-identifier'}],
    openai: [{id:'wiz_openai_api_key',label:'API Key',ph:'sk-...',pw:true},{id:'wiz_openai_model',label:'Model',ph:'gpt-4.1-mini'}],
    ollama: [{id:'wiz_ollama_url',label:'URL',ph:'http://localhost:11434/api/generate'},{id:'wiz_ollama_model',label:'Model',ph:'llama3'}],
    claude: [{id:'wiz_claude_api_key',label:'API Key',ph:'sk-ant-...',pw:true},{id:'wiz_claude_model',label:'Model',ph:'claude-sonnet-4-20250514'}],
    gemini: [{id:'wiz_gemini_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_gemini_model',label:'Model',ph:'gemini-2.0-flash'}],
    grok: [{id:'wiz_grok_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_grok_model',label:'Model',ph:'grok-3'}],
    openrouter: [{id:'wiz_openrouter_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_openrouter_model',label:'Model',ph:'openai/gpt-4.1-mini'}],
    groq: [{id:'wiz_groq_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_groq_model',label:'Model',ph:'llama-3.3-70b-versatile'}],
    deepseek: [{id:'wiz_deepseek_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_deepseek_model',label:'Model',ph:'deepseek-chat'}],
    mistral: [{id:'wiz_mistral_api_key',label:'API Key',ph:'',pw:true},{id:'wiz_mistral_model',label:'Model',ph:'mistral-small-latest'}],
    openai_compatible: [{id:'wiz_oc_url',label:'URL',ph:''},{id:'wiz_oc_key',label:'API Key',ph:'',pw:true},{id:'wiz_oc_model',label:'Model',ph:''}],
  };
  function wizShowProvider() {
    const p = document.getElementById('wiz_ai_provider').value;
    const c = document.getElementById('wizProviderFields');
    c.innerHTML = '';
    if (!p || !wizProviderMeta[p]) return;
    wizProviderMeta[p].forEach(f => {
      const d = document.createElement('div');
      d.innerHTML = `<label style="color:#ccc;font-size:0.9em;">${f.label}</label><input type="${f.pw?'password':'text'}" id="${f.id}" placeholder="${f.ph}" style="width:100%;background:#222;color:#eee;border:1px solid #555;border-radius:4px;padding:6px;box-sizing:border-box;">`;
      c.appendChild(d);
    });
  }
  function wizMcShowConn() {
    const t = (document.getElementById('wiz_mc_conn')||{}).value || 'serial';
    const set = (id, show, disp) => { const el = document.getElementById(id); if (el) el.style.display = show ? (disp||'grid') : 'none'; };
    set('wiz_mc_serial_fields', t === 'serial', 'grid');
    set('wiz_mc_tcp_fields', t === 'tcp', 'grid');
    set('wiz_mc_ble_fields', t === 'ble', 'block');
  }
  function wizNext(step) {
    document.querySelectorAll('.wiz-step').forEach(s => s.style.display = 'none');
    document.getElementById('wizStep' + step).style.display = '';
  }
  async function wizFinish() {
    try {
      const r = await fetch('/config_editor/load');
      if (!r.ok) throw new Error('Load failed');
      const data = await r.json();
      const cfg = data.config || {};
      // Connection
      const gv = (id) => { const el = document.getElementById(id); return el ? el.value : ''; };
      const gb = (id) => { const el = document.getElementById(id); return el ? el.checked : false; };
      cfg.serial_port = gv('wiz_serial_port') || cfg.serial_port;
      cfg.serial_baud = parseInt(gv('wiz_serial_baud')) || cfg.serial_baud;
      cfg.use_wifi = gb('wiz_use_wifi');
      cfg.wifi_host = gv('wiz_wifi_host') || cfg.wifi_host;
      cfg.wifi_port = parseInt(gv('wiz_wifi_port')) || cfg.wifi_port;
      cfg.use_bluetooth = gb('wiz_use_bluetooth');
      cfg.ble_address = gv('wiz_ble_address') || cfg.ble_address;
      cfg.meshtastic_enabled = gb('wiz_meshtastic_enabled');
      // MeshCore radio
      cfg.meshcore = Object.assign({}, cfg.meshcore || {});
      cfg.meshcore.enabled = gb('wiz_mc_enabled');
      const mcConn = gv('wiz_mc_conn'); if (mcConn) cfg.meshcore.connection_type = mcConn;
      cfg.meshcore.serial_port = gv('wiz_mc_serial_port') || cfg.meshcore.serial_port;
      cfg.meshcore.serial_baud = parseInt(gv('wiz_mc_serial_baud')) || cfg.meshcore.serial_baud;
      cfg.meshcore.tcp_host = gv('wiz_mc_tcp_host') || cfg.meshcore.tcp_host;
      cfg.meshcore.tcp_port = parseInt(gv('wiz_mc_tcp_port')) || cfg.meshcore.tcp_port;
      cfg.meshcore.ble_address = gv('wiz_mc_ble_address') || cfg.meshcore.ble_address;
      { const _p = gv('wiz_mc_ble_pin'); if (_p) cfg.meshcore.ble_pin = _p; }
      cfg.meshcore.send_adverts = gb('wiz_mc_send_adverts');
      cfg.meshcore.bridge_enabled = gb('wiz_mc_bridge');
      // AI Provider
      const prov = gv('wiz_ai_provider');
      if (prov) {
        cfg.ai_provider = prov;
        const meta = wizProviderMeta[prov] || [];
        meta.forEach(f => {
          const v = gv(f.id);
          if (!v) return;
          // Map wizard field ids to config keys
          const keyMap = {
            wiz_lmstudio_url:'lmstudio_url', wiz_lmstudio_model:'lmstudio_chat_model',
            wiz_openai_api_key:'openai_api_key', wiz_openai_model:'openai_model',
            wiz_ollama_url:'ollama_url', wiz_ollama_model:'ollama_model',
            wiz_claude_api_key:'claude_api_key', wiz_claude_model:'claude_model',
            wiz_gemini_api_key:'gemini_api_key', wiz_gemini_model:'gemini_model',
            wiz_grok_api_key:'grok_api_key', wiz_grok_model:'grok_model',
            wiz_openrouter_api_key:'openrouter_api_key', wiz_openrouter_model:'openrouter_model',
            wiz_groq_api_key:'groq_api_key', wiz_groq_model:'groq_model',
            wiz_deepseek_api_key:'deepseek_api_key', wiz_deepseek_model:'deepseek_model',
            wiz_mistral_api_key:'mistral_api_key', wiz_mistral_model:'mistral_model',
            wiz_oc_url:'openai_compatible_url', wiz_oc_key:'openai_compatible_api_key', wiz_oc_model:'openai_compatible_model',
          };
          if (keyMap[f.id]) cfg[keyMap[f.id]] = v;
        });
      }
      // Node identity
      cfg.ai_node_name = gv('wiz_node_name') || cfg.ai_node_name;
      cfg.local_location_string = gv('wiz_location') || cfg.local_location_string;
      if (gv('wiz_ch0')) { cfg.channel_names = cfg.channel_names || {}; cfg.channel_names['0'] = gv('wiz_ch0'); }
      cfg.default_send_network = gv('wiz_send_network') || cfg.default_send_network;
      // Save
      const sr = await fetch('/config_editor/save', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ config: cfg, commands_config: data.commands_config, motd: data.motd }) });
      if (!sr.ok) { const j = await sr.json(); throw new Error(j.message || 'Save failed'); }
      acceptDisclaimer();
      alert('Setup complete! You may want to restart the service for connection changes to take effect.');
    } catch(e) { alert('Error saving wizard config: ' + e.message); }
  }
  async function populateWizardFromConfig() {
    try {
      const r = await fetch('/config_editor/load');
      if (!r.ok) return;
      const data = await r.json();
      const cfg = data.config || {};
      const sv = (id, v) => { const el = document.getElementById(id); if (el && v != null && v !== '') el.value = v; };
      const sb = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };
      // Connection
      sv('wiz_serial_port', cfg.serial_port);
      sv('wiz_serial_baud', cfg.serial_baud);
      sb('wiz_use_wifi', cfg.use_wifi);
      sv('wiz_wifi_host', cfg.wifi_host);
      sv('wiz_wifi_port', cfg.wifi_port);
      sb('wiz_use_bluetooth', cfg.use_bluetooth);
      sv('wiz_ble_address', cfg.ble_address);
      sb('wiz_meshtastic_enabled', cfg.meshtastic_enabled !== false);
      // MeshCore radio
      const mc = cfg.meshcore || {};
      sb('wiz_mc_enabled', mc.enabled);
      sv('wiz_mc_conn', mc.connection_type || 'serial');
      sv('wiz_mc_serial_port', mc.serial_port);
      sv('wiz_mc_serial_baud', mc.serial_baud);
      sv('wiz_mc_tcp_host', mc.tcp_host);
      sv('wiz_mc_tcp_port', mc.tcp_port);
      sv('wiz_mc_ble_address', mc.ble_address);
      sv('wiz_mc_ble_pin', mc.ble_pin);
      sb('wiz_mc_send_adverts', mc.send_adverts !== false);
      sb('wiz_mc_bridge', mc.bridge_enabled !== false);
      wizMcShowConn();
      // AI Provider
      if (cfg.ai_provider) {
        sv('wiz_ai_provider', cfg.ai_provider);
        wizShowProvider();
        // Wait for fields to render, then populate
        setTimeout(() => {
          const keyMap = {
            lmstudio_url:'wiz_lmstudio_url', lmstudio_chat_model:'wiz_lmstudio_model',
            openai_api_key:'wiz_openai_api_key', openai_model:'wiz_openai_model',
            ollama_url:'wiz_ollama_url', ollama_model:'wiz_ollama_model',
            claude_api_key:'wiz_claude_api_key', claude_model:'wiz_claude_model',
            gemini_api_key:'wiz_gemini_api_key', gemini_model:'wiz_gemini_model',
            grok_api_key:'wiz_grok_api_key', grok_model:'wiz_grok_model',
            openrouter_api_key:'wiz_openrouter_api_key', openrouter_model:'wiz_openrouter_model',
            groq_api_key:'wiz_groq_api_key', groq_model:'wiz_groq_model',
            deepseek_api_key:'wiz_deepseek_api_key', deepseek_model:'wiz_deepseek_model',
            mistral_api_key:'wiz_mistral_api_key', mistral_model:'wiz_mistral_model',
            openai_compatible_url:'wiz_oc_url', openai_compatible_api_key:'wiz_oc_key', openai_compatible_model:'wiz_oc_model',
          };
          Object.keys(keyMap).forEach(cfgKey => { if (cfg[cfgKey]) sv(keyMap[cfgKey], cfg[cfgKey]); });
        }, 50);
      }
      // Node identity
      sv('wiz_node_name', cfg.ai_node_name);
      sv('wiz_location', cfg.local_location_string);
      if (cfg.channel_names && cfg.channel_names['0']) sv('wiz_ch0', cfg.channel_names['0']);
      sv('wiz_send_network', cfg.default_send_network || 'auto');
    } catch(e) { console.log('Could not pre-populate wizard:', e); }
  }
  function openWizard() {
    // Reset to step 1
    document.querySelectorAll('.wiz-step').forEach(s => s.style.display = 'none');
    document.getElementById('wizStep1').style.display = '';
    document.getElementById('disclaimerOverlay').style.display = '';
    populateWizardFromConfig();
  }
  function acceptDisclaimer() {
    localStorage.setItem('meshapi_disclaimer_accepted', 'true');
    localStorage.setItem('meshapi_wizard_completed', 'true');
    document.getElementById('disclaimerOverlay').style.display = 'none';
  }
  (function() {
    // Allow clearing wizard state via URL param: ?resetWizard=1
    if (new URLSearchParams(window.location.search).get('resetWizard') === '1') {
      localStorage.removeItem('meshapi_disclaimer_accepted');
      localStorage.removeItem('meshapi_wizard_completed');
      window.history.replaceState({}, '', window.location.pathname);
    }
    if (localStorage.getItem('meshapi_disclaimer_accepted') === 'true') {
      document.getElementById('disclaimerOverlay').style.display = 'none';
    } else {
      populateWizardFromConfig();
    }
  })();
</script>

  <div id="appRoot">
  <div id="connectionStatus"></div>
  """ + f"""
  
  """ + """
  <div id="ticker-container">
    <div id="ticker"><p></p></div>
  </div>
  <audio id="incomingSound"></audio>

  <div class="masthead">
    <span class="logo-wrap">
      <a href="https://mesh-api.dev" target="_blank" style="display:inline-block;"><img id="mastheadLogo" src="https://mr-tbot.com/wp-content/uploads/2026/02/MESH-API.png" alt="MESH-API Logo" loading="lazy"></a>
      <span class="logo-overlay"></span>
    </span>
    <div id="emergencyAlertBox" onclick="openEmergencyModal()" title="Emergency alert — click to view details" style="display:none;">
      <span class="emrg-icon">🚨</span>
      <span class="emrg-text">EMERGENCY ALERT<span id="emergencyAlertCount"></span></span>
      <span class="emrg-sub">click to view</span>
    </div>
    <div class="masthead-actions">
      <span class="suffix-chip" title="Current AI alias and suffix">""" + f"{AI_ALIAS_CANONICAL} (suffix: {AI_SUFFIX})" + """</span>
      <button type="button" onclick="openCommandsModal()">⌘ Commands</button>
      <button type="button" onclick="openExtensionsModal()">🧩 Extensions</button>
      <button type="button" onclick="openChannelAgentsModal()" title="Assign AI providers or extensions to specific channels">🤖 Agents</button>
      <button type="button" id="bridgeBtn" onclick="openChannelBridgeModal()" title="Bridge channels between Meshtastic and MeshCore" style="display:none;">🌉 Bridge</button>
      <button type="button" onclick="openConfigModal()">⚙️ Config</button>
      <button type="button" id="updatesBtn" onclick="openUpdatesModal()" title="Check for Mesh-API / Meshtastic / MeshCore updates">🔄 Updates<span id="updatesBadge" style="display:none;margin-left:5px;background:#e53935;color:#fff;border-radius:10px;padding:0 7px;font-size:0.8em;font-weight:bold;"></span></button>
      <a href="/logs" target="_blank">📜 Logs</a>
    </div>
  </div>

  <div id="sortableContainer">
  <div data-section="trafficMonitor">
  <div class="lcars-panel" id="trafficMonitorPanel">
    <div class="panel-title-row">
      <h2><span class="drag-handle" title="Drag to reorder">&#x2630;</span> 📊 Traffic Monitor <span id="trafficStats" style="font-size:0.6em;color:#888;font-weight:normal;margin-left:8px;"></span></h2>
      <div style="display:flex;align-items:center;gap:8px;">
        <label for="trafficWindow" style="font-size:0.78em;color:#aaa;">Window:</label>
        <select id="trafficWindow" onchange="onTrafficWindowChange()" style="background:#222;color:#fff;border:1px solid var(--theme-color);border-radius:4px;padding:2px 8px;font-size:0.85em;">
          <option value="60">1 min</option>
          <option value="300">5 min</option>
          <option value="900">15 min</option>
          <option value="1800">30 min</option>
          <option value="3600">1 hour</option>
          <option value="21600">6 hours</option>
        </select>
        <button class="section-hide-btn" onclick="hideSection('trafficMonitor')" title="Hide this section">✕</button>
      </div>
    </div>
    <div class="panel-body" style="padding:6px 10px 10px;">
      <canvas id="trafficCanvas" height="70" style="width:100%;height:70px;display:block;background:#0a0a0a;border-radius:6px;"></canvas>
      <div style="display:flex;gap:14px;margin-top:6px;font-size:0.78em;color:#aaa;flex-wrap:wrap;">
        <span><span style="display:inline-block;width:10px;height:10px;background:#1e88e5;border-radius:2px;margin-right:4px;"></span>RX (all packets received)</span>
        <span><span style="display:inline-block;width:10px;height:10px;background:#ffb300;border-radius:2px;margin-right:4px;"></span>TX (sent)</span>
        <span id="trafficWindowLabel" style="margin-left:auto;color:#666;">green = light · red = heavy traffic · last 60s</span>
      </div>
    </div>
  </div>
  </div>
  <div data-section="nodeMapPanel">
  <div class="lcars-panel" id="nodeMapPanel">
    <div class="panel-title-row">
      <h2><span class="drag-handle" title="Drag to reorder">&#x2630;</span> 🗺️ Node Map</h2>
      <div><button class="section-hide-btn" onclick="hideSection('nodeMapPanel')" title="Hide this section">✕</button></div>
    </div>
    <div class="panel-body" style="position:relative;">
      <div style="display:flex; gap:8px; align-items:center; margin-bottom:8px; flex-wrap:wrap;">
        <label for="mapNetFilter" style="font-size:0.85em; color:#bbb;">Show:</label>
        <select id="mapNetFilter" onchange="onMapFilterChange()" style="background:var(--bg-input); color:#fff; border:1px solid var(--color-map); border-radius:4px; padding:3px 6px; font-size:0.85em;">
          <option value="all">All nodes</option>
          <option value="favorites">⭐ Favorites only</option>
          <option value="meshtastic">🔵 Meshtastic only</option>
          <option value="meshcore">🟣 MeshCore only</option>
        </select>
        <span id="mapFilterCount" style="font-size:0.8em; color:#888;"></span>
      </div>
      <div id="nodeMap"></div>
      <div id="mapDmBox">
        <div class="mapDm-header">
          <h4 id="mapDmTo">💬 DM to ...</h4>
          <button onclick="closeMapDm()">&times;</button>
        </div>
        <textarea id="mapDmMsg" placeholder="Type a message..."></textarea>
        <div id="mapDmEmojiBar" style="margin:4px 0; display:flex; flex-wrap:wrap; gap:4px;"></div>
        <div style="display:flex;gap:6px;align-items:center;margin-top:6px;">
          <button class="mapDm-send" onclick="sendMapDm()" style="margin:0;">Send</button>
          <button onclick="sendMapPing()" style="background:#2196f3;color:#fff;border:none;padding:6px 12px;border-radius:6px;font-weight:bold;cursor:pointer;font-size:0.85em;">📡 PING</button>
          <button onclick="sendMapPong()" style="background:#9c27b0;color:#fff;border:none;padding:6px 12px;border-radius:6px;font-weight:bold;cursor:pointer;font-size:0.85em;">🏓 PONG</button>
        </div>
      </div>
    </div>
  </div>
  </div>

  <div data-section="sendForm">
  <div class="lcars-panel" id="sendForm">
    <div class="panel-header">
      <h2><span class="drag-handle" title="Drag to reorder">&#x2630;</span> ✉️ Send a Message <span id="networksBadge" style="display:none; font-size:12px; margin-left:8px; padding:2px 8px; border:1px solid var(--theme-color); border-radius:10px; vertical-align:middle;"></span></h2>
      <button class="section-hide-btn" onclick="hideSection('sendForm')" title="Hide this section">✕</button>
    </div>
    <form id="sendMsgForm" method="POST" action="/ui_send" onsubmit="return submitSendForm(event)">
      <div id="sendModeRow" style="display:flex; gap:8px; margin-bottom:12px;">
        <button type="button" id="modeBtnBroadcast" onclick="setSendMode('broadcast')" style="flex:1; padding:8px; border-radius:8px; border:1px solid var(--theme-color); background:var(--theme-color); color:#000; font-weight:bold; cursor:pointer;">📢 Broadcast</button>
        <button type="button" id="modeBtnDirect" onclick="setSendMode('direct')" style="flex:1; padding:8px; border-radius:8px; border:1px solid var(--theme-color); background:transparent; color:var(--theme-color); font-weight:bold; cursor:pointer;">✉️ Direct Message</button>
      </div>

      <div id="broadcastPanel">
        <label style="font-weight:bold;">Broadcast to:</label>
        <div style="font-size:11px; color:#888; margin:2px 0 6px;">Tick each network you want to broadcast on, then pick a channel for it.</div>
        <div id="broadcastNetPicker" style="display:flex; flex-direction:column; gap:8px; margin:8px 0;">
          <div id="netRowMt" class="net-row" style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <label style="display:inline-flex; align-items:center; gap:5px; min-width:150px; cursor:pointer; user-select:none;"><input type="checkbox" id="netChkMt" checked onchange="onNetCheckChange()"> 📡 Meshtastic</label>
            <select id="mtChannelSel" style="flex:1; min-width:160px;">
"""
    for i in range(8):
        name = channel_names.get(str(i), f"Channel {i}")
        html += f"              <option value='{i}'>{i} - {name}</option>\n"
    html += """            </select>
          </div>
          <div id="netRowMc" class="net-row" style="display:none; align-items:center; gap:8px; flex-wrap:wrap;">
            <label style="display:inline-flex; align-items:center; gap:5px; min-width:150px; cursor:pointer; user-select:none;"><input type="checkbox" id="netChkMc" onchange="onNetCheckChange()"> 🟣 MeshCore</label>
            <select id="mcChannelSel" style="flex:1; min-width:160px;"></select>
          </div>
          <div id="netRowBridge" class="net-row" style="display:none; align-items:center; gap:8px; flex-wrap:wrap;">
            <label style="display:inline-flex; align-items:center; gap:5px; min-width:150px; cursor:pointer; user-select:none;" title="Send to the same channel index on BOTH Meshtastic and MeshCore at once"><input type="checkbox" id="netChkBridge" onchange="onNetCheckChange()"> 🌉 Bridged (both)</label>
            <select id="bridgeChannelSel" style="flex:1; min-width:160px;">
"""
    for i in range(8):
        name = channel_names.get(str(i), f"Channel {i}")
        html += f"              <option value='{i}'>{i} - {name}</option>\n"
    html += """            </select>
          </div>
        </div>
        <div id="broadcastHint" style="font-size:11px; color:#888; margin-top:4px;"></div>
      </div>

      <div id="directPanel" style="display:none;">
        <label>Destination Node:</label><br>
        <input type="text" id="destNodeSearch" placeholder="Search Meshtastic 📡 / MeshCore 🟣 nodes..."><br>
        <select id="destNode" name="destination_node"></select>
        <div id="dmNetHint" style="font-size:11px; color:#888; margin-top:4px;"></div>
      </div>

      <label style="display:block; margin-top:10px;">Message:</label>
      <textarea id="messageBox" name="message" rows="3" style="width:80%;"></textarea>
  <div id="quickEmojiBar" style="margin:6px 0; display:flex; flex-wrap:wrap; gap:6px;"></div>
  <div id="charCounter">Characters: 0/""" + str(MAX_RESPONSE_LENGTH) + """, Chunks: 0/""" + str(MAX_CHUNKS) + """</div>
  <div id="sendStatus" style="min-height:18px; font-size:13px; margin:4px 0;"></div>
  <button type="submit" class="reply-btn btn-send">Send</button>
  <button type="button" class="reply-btn btn-reply-dm" onclick="replyToLastDM()">Reply to Last DM</button>
  <button type="button" class="reply-btn btn-reply-channel" onclick="replyToLastChannel()">Reply to Last Channel</button>
    </form>
  </div>
  </div>

  <div data-section="threeCol">
  <div style="margin:20px 20px 0; color:#666; font-size:0.85em; display:flex; align-items:center; gap:6px;"><span class="drag-handle" title="Drag to reorder">&#x2630;</span> 💬 Message Panels <button class="section-hide-btn" onclick="hideSection('threeCol')" title="Hide this section">✕</button></div>
  <div class="three-col" id="threeColContainer">
    <div class="col" data-col="dm">
      <div class="lcars-panel">
        <div class="panel-title-row">
          <h2><span class="drag-handle col-drag" title="Drag to reorder">&#x2630;</span> 📨 Direct Messages</h2>
          <button class="collapse-btn" onclick="togglePanel(this)">Collapse</button>
        </div>
        <div class="panel-body">
          <div id="dmMessagesDiv"></div>
        </div>
      </div>
    </div>
    <div class="col" data-col="channel">
      <div class="lcars-panel">
        <div class="panel-title-row">
          <h2><span class="drag-handle col-drag" title="Drag to reorder">&#x2630;</span> 📡 Channel Messages</h2>
          <button class="collapse-btn" onclick="togglePanel(this)">Collapse</button>
        </div>
        <div class="panel-body">
          <div id="channelDiv"></div>
        </div>
      </div>
    </div>
    <div class="col" data-col="nodes">
      <div class="lcars-panel">
        <div class="panel-title-row">
          <h2><span class="drag-handle col-drag" title="Drag to reorder">&#x2630;</span> 📋 Available Nodes</h2>
          <button class="collapse-btn" onclick="togglePanel(this)">Collapse</button>
        </div>
        <div class="panel-body">
          <input type="text" id="nodeSearch" placeholder="Search nodes by name, id, or long name...">
          <div class="nodeSortBar">
            <label for="nodeNetFilter">Network:</label>
            <select id="nodeNetFilter">
              <option value="all">All Networks</option>
              <option value="meshtastic">📡 Meshtastic</option>
              <option value="meshcore">🟣 MeshCore</option>
            </select>
            <label for="nodeSortKey">Sort by:</label>
            <select id="nodeSortKey">
              <option value="name">Name</option>
              <option value="beacon">Last Reporting Time</option>
              <option value="hops">Number of Hops</option>
              <option value="gps">GPS Enabled</option>
              <option value="distance">Distance</option>
            </select>
            <label for="nodeSortDir">Order:</label>
            <select id="nodeSortDir">
              <option value="asc">Ascending</option>
              <option value="desc">Descending</option>
            </select>
          </div>
          <div class="nodeStaleBar" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:4px 0 8px;font-size:0.85em;opacity:0.85;">
            <label for="staleHoursInput" title="Nodes not heard from within this many hours move to 'Previously Seen' (unless favorited). Set 0 to never hide.">🕓 Move quiet nodes to "Previously Seen" after:</label>
            <input type="number" id="staleHoursInput" min="0" step="1" value="24" style="width:64px;" onchange="setStaleHours(this.value)" title="Hours of silence before a node is hidden. 0 = never hide.">
            <span>hours (0 = never)</span>
          </div>
          <div id="nodeListDiv"></div>
          <div id="previouslySeenWrap" style="display:none;margin-top:12px;">
            <div id="previouslySeenHeader" onclick="togglePreviouslySeen()" title="Nodes not heard from recently. Click to expand. They stay here (hidden from the map &amp; message targets) until heard from again, or favorite one to pin it back to the main list."
                 style="cursor:pointer;user-select:none;margin:6px 0 4px;padding:5px 8px;font-weight:bold;border-radius:6px;border-left:4px solid #888;background:rgba(136,136,136,0.15);color:#ddd;">
              <span id="prevSeenToggleIcon" style="display:inline-block;width:14px;">▶</span>
              <span style="font-size:1.02em;">🕓 Previously Seen</span>
              <span id="prevSeenCount" style="opacity:0.7;font-size:0.85em;">(0)</span>
              <span style="opacity:0.6;font-size:0.78em;font-weight:normal;margin-left:6px;">— not heard from recently · favorite to restore</span>
            </div>
            <div id="previouslySeenListDiv" style="display:none;"></div>
          </div>
        </div>
      </div>
    </div>
  </div>
  </div>

  <div data-section="discordSection">
  <div class="lcars-panel" id="discordSection" style="margin:20px;">
    <h2><span class="drag-handle" title="Drag to reorder">&#x2630;</span> 🎮 Discord Messages <button class="section-hide-btn" onclick="hideSection('discordSection')" title="Hide this section">✕</button></h2>
    <div id="discordMessagesDiv"></div>
  </div>
  </div>
  </div>
  <div class="footer-center-bar">
    <a class="btnlink" href="https://www.paypal.com/donate/?business=7DQWLBARMM3FE&no_recurring=0&item_name=Support+the+development+and+growth+of+innovative+MR_TBOT+projects.&currency_code=USD" target="_blank" style="background:#0070ba; border-color:#0070ba; color:#fff;">❤️ Support Development</a>
    <a class="btnlink" href="https://github.com/mr-tbot/mesh-api/issues" target="_blank" style="background:#c62828; border-color:#c62828; color:#fff;">🐛 Report a Bug</a>
  </div>
  <div class="footer-right-link">
    <a class="btnlink" href="https://mesh-api.dev" target="_blank">MESH-API v""" + MESH_API_VERSION + """ Beta\nby: MR-TBOT</a>
  </div>
  <div class="footer-left-link"><a class="btnlink" href="#" id="settingsFloatBtn">Show UI Settings</a></div>
  <div id="commandsModal" class="modal-overlay" onclick="if(event.target===this) closeCommandsModal()">
    <div class="modal-content">
      <div class="modal-header">
        <h3>Available Commands</h3>
        <button class="modal-close" onclick="closeCommandsModal()">Close</button>
      </div>
      <div class="modal-body">
        <table class="commands-table">
          <thead><tr><th>Command</th><th>Description</th></tr></thead>
          <tbody id="commandsTableBody"></tbody>
        </table>
        <div style="margin-top:8px;color:#ccc;">Most built-ins require your unique dashed suffix. Exceptions: /emergency, /911, /ping, /test.</div>
      </div>
    </div>
  </div>
  <div id="updatesModal" class="modal-overlay" onclick="if(event.target===this) closeUpdatesModal()">
    <div class="modal-content" style="max-width:720px;">
      <div class="modal-header">
        <h3>🔄 Software &amp; Firmware Updates</h3>
        <button class="modal-close" onclick="closeUpdatesModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="margin-bottom:10px;">
          <button class="reply-btn" onclick="checkUpdatesNow()">🔍 Check Now</button>
          <span id="updatesCheckedAt" style="color:#888;font-size:0.85em;margin-left:8px;"></span>
        </div>
        <div id="updatesList"></div>
        <div style="background:#1a1a1a;border:1px solid #555;padding:10px;border-radius:8px;margin-top:12px;color:#ccc;font-size:0.85em;">
          <strong>⚠️ Firmware flashing</strong> is disabled unless <code>firmware.allow_flashing</code> is enabled in config. ESP32 Meshtastic devices can be flashed over USB serial; nRF52/UF2 and MeshCore devices use the
          <a href="https://flasher.meshtastic.org/" target="_blank" style="color:#4fc3f7;">web flasher</a>. Always keep a backup radio. Flashing puts the radio offline temporarily.
        </div>
      </div>
    </div>
  </div>
  <div id="configModal" class="modal-overlay" onclick="if(event.target===this) closeConfigModal()">
    <div class="modal-content" style="max-width:800px;">
      <div class="modal-header">
        <h3>Configuration Editor</h3>
        <button class="modal-close" onclick="closeConfigModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="margin-bottom:8px;">
          <button class="reply-btn" onclick="loadConfigFiles()">Reload from Disk</button>
          <button class="mark-read-btn" onclick="saveConfigFiles()">Save All</button>
          <button class="reply-btn" onclick="downloadConfigBackup()">Download Backup</button>
          <button class="mark-read-btn" onclick="restartMeshAI()" title="Applies settings that require restart">Restart Service</button>
          <button class="reply-btn" onclick="closeConfigModal(); openWizard();" title="Re-run the first start setup wizard">🧙 Run Setup Wizard</button>
        </div>
        <div style="background:#1a1a1a; border:1px solid var(--theme-color); padding:10px; border-radius:8px; margin-bottom:10px; color:#ccc;">
          <strong>Note:</strong> Changes to providers, connectivity (Wi&#x2011;Fi/Serial/Mesh), or Twilio credentials usually require a restart. Use the <em>Restart</em> button above after saving.
          <br><strong>Extensions</strong> (Discord, Telegram, Slack, MQTT, etc.) are now configured via the <em>Extensions</em> button in the top bar.
        </div>
        <div style="display:flex; gap:10px; flex-wrap:wrap; margin-bottom:8px;">
          <button class="reply-btn" onclick="showConfigTab('cfg')">⚙️ config.json</button>
          <button class="reply-btn" onclick="showConfigTab('cfgraw')">📝 Raw JSON</button>
          <button class="reply-btn" onclick="showConfigTab('cmd')">commands_config.json</button>
          <button class="reply-btn" onclick="showConfigTab('motd')">motd.json</button>
        </div>
        <div id="cfgTab" style="display:block; overflow-y:auto; padding-right:6px;">
          <style>
            .cfg-section { border:1px solid #333; border-radius:8px; margin-bottom:10px; overflow:hidden; }
            .cfg-section-hdr { background:#1a1a1a; padding:8px 12px; cursor:pointer; display:flex; align-items:center; gap:8px; font-weight:bold; color:var(--theme-color); user-select:none; }
            .cfg-section-hdr:hover { background:#222; }
            .cfg-section-hdr .cfg-arrow { transition:transform 0.2s; }
            .cfg-section-hdr.collapsed .cfg-arrow { transform:rotate(-90deg); }
            .cfg-section-body { padding:10px 12px; display:grid; grid-template-columns:1fr 1fr; gap:8px 16px; }
            .cfg-section-body.hidden { display:none; }
            .cfg-field { display:flex; flex-direction:column; gap:2px; }
            .cfg-field.full { grid-column:1/-1; }
            .cfg-field label { color:#aaa; font-size:0.85em; }
            .cfg-field input[type=text], .cfg-field input[type=number], .cfg-field input[type=password], .cfg-field select, .cfg-field textarea {
              background:#111; color:#eee; border:1px solid #444; border-radius:4px; padding:6px 8px; font-size:0.9em; font-family:inherit;
            }
            .cfg-field input:focus, .cfg-field select:focus, .cfg-field textarea:focus { border-color:var(--theme-color); outline:none; }
            .cfg-field .cfg-check { display:flex; align-items:center; gap:8px; flex-direction:row; }
            .cfg-field .cfg-check input { width:18px; height:18px; accent-color:var(--theme-color); }
            /* Checkboxes get their own full-width row in each section (on/off switches first,
               options last) instead of sharing grid cells with text inputs. */
            .cfg-toggles { grid-column:1/-1; display:flex; flex-wrap:wrap; gap:6px 28px; padding:2px 0; }
            .cfg-toggles .cfg-field { flex:0 0 auto; }
            /* Any checkbox still inside the grid lines up with its neighbour's input box. */
            .cfg-section-body > .cfg-field:has(> .cfg-check) { align-self:end; padding-bottom:7px; }
            /* One scroll area: the dialog is a column and only the form scrolls. */
            #configModal .modal-content { display:flex; flex-direction:column; overflow:hidden; max-height:90vh; }
            #configModal .modal-body { flex:1 1 auto; min-height:0; display:flex; flex-direction:column; overflow:auto; }
            #configModal #cfgTab { flex:1 1 auto; min-height:0; }
            .ai-provider-section { display:none; grid-column:1/-1; }
            .ai-provider-section .cfg-section-body { padding:8px 0 0 0; }
            @media (max-width:600px) { .cfg-section-body { grid-template-columns:1fr; } }
          </style>
          <script>
          function toggleCfgSection(el) {
            el.classList.toggle('collapsed');
            el.nextElementSibling.classList.toggle('hidden');
          }
          </script>

          <!-- Connection -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🔌 Connection</div>
            <div class="cfg-section-body">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_use_wifi"><label for="cfg_use_wifi">Use Wi-Fi</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_use_bluetooth"><label for="cfg_use_bluetooth">Use Bluetooth</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_use_mesh_interface"><label for="cfg_use_mesh_interface">Use Mesh Interface</label></div></div></div>
              <div class="cfg-field"><label>Serial Port</label><input type="text" id="cfg_serial_port" placeholder="/dev/ttyUSB0"></div>
              <div class="cfg-field"><label>Serial Baud</label><input type="number" id="cfg_serial_baud" placeholder="460800"></div>
              <div class="cfg-field"><label>Wi-Fi Host</label><input type="text" id="cfg_wifi_host" placeholder="192.168.x.x"></div>
              <div class="cfg-field"><label>Wi-Fi Port</label><input type="number" id="cfg_wifi_port" placeholder="4403"></div>
              <div class="cfg-field"><label>BLE Address</label><input type="text" id="cfg_ble_address" placeholder="BLE address"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_debug"><label for="cfg_debug">Debug Mode</label></div></div></div>
            </div>
          </div>

          <!-- AI Provider -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🤖 AI Provider</div>
            <div class="cfg-section-body">
              <div class="cfg-field full"><label>Provider</label>
                <select id="cfg_ai_provider" onchange="showProviderFields()">
                  <option value="">-- Select --</option>
                  <option value="lmstudio">LM Studio</option>
                  <option value="openai">OpenAI</option>
                  <option value="ollama">Ollama</option>
                  <option value="claude">Claude (Anthropic)</option>
                  <option value="gemini">Gemini (Google)</option>
                  <option value="grok">Grok (xAI)</option>
                  <option value="openrouter">OpenRouter</option>
                  <option value="groq">Groq</option>
                  <option value="deepseek">DeepSeek</option>
                  <option value="mistral">Mistral</option>
                  <option value="openai_compatible">OpenAI Compatible</option>
                  <option value="home_assistant">Home Assistant</option>
                </select>
              </div>
              <!-- LM Studio -->
              <div id="ai_sec_lmstudio" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field full"><label>LM Studio URL</label><input type="text" id="cfg_lmstudio_url" placeholder="http://localhost:1234/v1/chat/completions"></div>
                <div class="cfg-field"><label>Chat Model</label><input type="text" id="cfg_lmstudio_chat_model"></div>
                <div class="cfg-field"><label>Embedding Model</label><input type="text" id="cfg_lmstudio_embedding_model"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_lmstudio_timeout"></div>
              </div></div>
              <!-- OpenAI -->
              <div id="ai_sec_openai" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_openai_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_openai_model" placeholder="gpt-4.1-mini"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_openai_timeout"></div>
              </div></div>
              <!-- Ollama -->
              <div id="ai_sec_ollama" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field full"><label>Ollama URL</label><input type="text" id="cfg_ollama_url" placeholder="http://localhost:11434/api/generate"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_ollama_model" placeholder="llama3"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_ollama_timeout"></div>
                <div class="cfg-field"><label>Keep Alive</label><input type="text" id="cfg_ollama_keep_alive" placeholder="10m"></div>
                <div class="cfg-field"><label>Max Parallel</label><input type="number" id="cfg_ollama_max_parallel"></div>
              </div></div>
              <!-- Claude -->
              <div id="ai_sec_claude" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_claude_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_claude_model" placeholder="claude-sonnet-4-20250514"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_claude_timeout"></div>
              </div></div>
              <!-- Gemini -->
              <div id="ai_sec_gemini" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_gemini_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_gemini_model" placeholder="gemini-2.0-flash"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_gemini_timeout"></div>
              </div></div>
              <!-- Grok -->
              <div id="ai_sec_grok" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_grok_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_grok_model" placeholder="grok-3"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_grok_timeout"></div>
              </div></div>
              <!-- OpenRouter -->
              <div id="ai_sec_openrouter" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_openrouter_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_openrouter_model" placeholder="openai/gpt-4.1-mini"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_openrouter_timeout"></div>
              </div></div>
              <!-- Groq -->
              <div id="ai_sec_groq" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_groq_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_groq_model" placeholder="llama-3.3-70b-versatile"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_groq_timeout"></div>
              </div></div>
              <!-- DeepSeek -->
              <div id="ai_sec_deepseek" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_deepseek_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_deepseek_model" placeholder="deepseek-chat"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_deepseek_timeout"></div>
              </div></div>
              <!-- Mistral -->
              <div id="ai_sec_mistral" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_mistral_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_mistral_model" placeholder="mistral-small-latest"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_mistral_timeout"></div>
              </div></div>
              <!-- Home Assistant (AI provider) -->
              <div id="ai_sec_home_assistant" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field full"><label>Home Assistant URL</label><input type="text" id="cfg_home_assistant_url" placeholder="http://homeassistant.local:8123/api/conversation/process"></div>
                <div class="cfg-field"><label>Token</label><input type="password" id="cfg_home_assistant_token"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_home_assistant_timeout"></div>
                <div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_home_assistant_enable_pin"><label for="cfg_home_assistant_enable_pin">Require PIN</label></div></div>
                <div class="cfg-field"><label>Secure PIN</label><input type="password" id="cfg_home_assistant_secure_pin"></div>
                <div class="cfg-field"><label>Channel Index</label><input type="number" id="cfg_home_assistant_channel_index" placeholder="-1 = off"></div>
                <div class="cfg-field full"><label>Agent ID</label><input type="text" id="cfg_home_assistant_agent_id" placeholder="conversation.xxx (blank = HA default)"></div>
                <div class="cfg-field"><label>Language</label><input type="text" id="cfg_home_assistant_language" placeholder="blank = HA default (e.g. en)"></div>
                <div class="cfg-field full" style="color:#888; font-size:0.85em;">When the Home Assistant extension is enabled (🧩 Extensions), its own settings are the ones used. Agent ID and Language left blank there fall back to the values entered here.</div>
              </div></div>
              <!-- OpenAI Compatible -->
              <div id="ai_sec_openai_compatible" class="ai-provider-section"><div class="cfg-section-body">
                <div class="cfg-field full"><label>API URL</label><input type="text" id="cfg_openai_compatible_url"></div>
                <div class="cfg-field"><label>API Key</label><input type="password" id="cfg_openai_compatible_api_key"></div>
                <div class="cfg-field"><label>Model</label><input type="text" id="cfg_openai_compatible_model"></div>
                <div class="cfg-field"><label>Timeout (sec)</label><input type="number" id="cfg_openai_compatible_timeout"></div>
              </div></div>
            </div>
          </div>

          <!-- AI Behavior -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 💬 AI Behavior</div>
            <div class="cfg-section-body">
              <div class="cfg-field full"><label>System Prompt</label><textarea id="cfg_system_prompt" rows="3" style="resize:vertical;"></textarea></div>
              <div class="cfg-field"><label>AI Command Prefix</label><input type="text" id="cfg_ai_command" placeholder="e.g. /ai"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_reply_in_channels"><label for="cfg_reply_in_channels">Reply in Channels</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_reply_in_directs"><label for="cfg_reply_in_directs">Reply in Direct Messages</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_ai_respond_on_longfast"><label for="cfg_ai_respond_on_longfast">AI Respond on LongFast</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_respond_to_mqtt_messages"><label for="cfg_respond_to_mqtt_messages">Respond to MQTT Messages</label></div></div></div>
            </div>
          </div>

          <!-- Web search tool calling -->
          <div class="cfg-section">
            <div class="cfg-section-hdr collapsed" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🌐 Web Search</div>
            <div class="cfg-section-body hidden">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_web_tools_enabled"><label for="cfg_web_tools_enabled">Allow web search</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_web_tools_allow_dms"><label for="cfg_web_tools_allow_dms">Answer from the web in direct messages</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_web_tools_allow_channels"><label for="cfg_web_tools_allow_channels">Answer from the web in channels</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_web_tools_progress_notice"><label for="cfg_web_tools_progress_notice">Say "one moment, looking that up" while searching</label></div></div></div>
              <div style="grid-column:1/-1; color:#888; font-size:0.85em; line-height:1.45;">Off by default. When it is on, the model can ask for a web search before it answers, and the search runs on its own worker so the radio keeps handling other messages meanwhile. Only the endpoints named in <code>web_tools.endpoints</code> on the raw JSON tab may search, and searches are rate limited per sender. This is search only: the bot does not open web pages. Changes here apply after a restart.</div>
            </div>
          </div>

          <!-- Chunking -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> ✂️ Message Chunking</div>
            <div class="cfg-section-body">
              <div class="cfg-field"><label>Chunk Size (chars)</label><input type="number" id="cfg_chunk_size" placeholder="200"></div>
              <div class="cfg-field"><label>Max AI Chunks</label><input type="number" id="cfg_max_ai_chunks" placeholder="5"></div>
              <div class="cfg-field"><label>Chunk Delay (sec)</label><input type="number" id="cfg_chunk_delay" placeholder="10"></div>
            </div>
          </div>

          <!-- Node Identity -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 📻 Node Identity</div>
            <div class="cfg-section-body">
              <div class="cfg-field"><label>AI Node Name</label><input type="text" id="cfg_ai_node_name" placeholder="Mesh-API-Alpha"></div>
              <div class="cfg-field"><label>Location String</label><input type="text" id="cfg_local_location_string" placeholder="@ YOUR LOCATION"></div>
              <div class="cfg-field"><label>Force Node Num</label><input type="text" id="cfg_force_node_num" placeholder="null = auto"></div>
              <div class="cfg-field"><label>Nodes Online Window (sec)</label><input type="number" id="cfg_nodes_online_window_sec" placeholder="7200"></div>
              <div class="cfg-field"><label>Max Message Log</label><input type="number" id="cfg_max_message_log" placeholder="0 = unlimited"></div>
            </div>
          </div>

          <!-- Channels -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 📡 Channel Names</div>
            <div class="cfg-section-body">
              <div class="cfg-field"><label>Ch 0</label><input type="text" id="cfg_ch_0" placeholder="LongFast"></div>
              <div class="cfg-field"><label>Ch 1</label><input type="text" id="cfg_ch_1" placeholder="Channel 1"></div>
              <div class="cfg-field"><label>Ch 2</label><input type="text" id="cfg_ch_2" placeholder="Channel 2"></div>
              <div class="cfg-field"><label>Ch 3</label><input type="text" id="cfg_ch_3" placeholder="Channel 3"></div>
              <div class="cfg-field"><label>Ch 4</label><input type="text" id="cfg_ch_4" placeholder="Channel 4"></div>
              <div class="cfg-field"><label>Ch 5</label><input type="text" id="cfg_ch_5" placeholder="Channel 5"></div>
              <div class="cfg-field"><label>Ch 6</label><input type="text" id="cfg_ch_6" placeholder="Channel 6"></div>
              <div class="cfg-field"><label>Ch 7</label><input type="text" id="cfg_ch_7" placeholder="Channel 7"></div>
              <div class="cfg-field"><label>Ch 8</label><input type="text" id="cfg_ch_8" placeholder="Channel 8"></div>
              <div class="cfg-field"><label>Ch 9</label><input type="text" id="cfg_ch_9" placeholder="Channel 9"></div>
            </div>
          </div>

          <!-- Twilio Alerts -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 📱 Twilio SMS Alerts</div>
            <div class="cfg-section-body">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_enable_twilio"><label for="cfg_enable_twilio">Enable Twilio</label></div></div></div>
              <div class="cfg-field"><label>Twilio SID</label><input type="password" id="cfg_twilio_sid"></div>
              <div class="cfg-field"><label>Auth Token</label><input type="password" id="cfg_twilio_auth_token"></div>
              <div class="cfg-field"><label>From Number</label><input type="text" id="cfg_twilio_from_number" placeholder="+14444444444"></div>
              <div class="cfg-field"><label>Alert Phone Number</label><input type="text" id="cfg_alert_phone_number" placeholder="+15555555555"></div>
              <div class="cfg-field"><label>Inbound Target</label>
                <select id="cfg_twilio_inbound_target">
                  <option value="channel">Channel</option>
                  <option value="node">Node</option>
                </select>
              </div>
              <div class="cfg-field"><label>Inbound Channel Index</label><input type="number" id="cfg_twilio_inbound_channel_index" placeholder="1"></div>
              <div class="cfg-field"><label>Inbound Node</label><input type="text" id="cfg_twilio_inbound_node" placeholder="!FFFFFFFF"></div>
            </div>
          </div>

          <!-- SMTP Alerts -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 📧 SMTP Email Alerts</div>
            <div class="cfg-section-body">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_enable_smtp"><label for="cfg_enable_smtp">Enable SMTP</label></div></div></div>
              <div class="cfg-field"><label>SMTP Host</label><input type="text" id="cfg_smtp_host"></div>
              <div class="cfg-field"><label>SMTP Port</label><input type="number" id="cfg_smtp_port" placeholder="465"></div>
              <div class="cfg-field"><label>SMTP User</label><input type="text" id="cfg_smtp_user"></div>
              <div class="cfg-field"><label>SMTP Password</label><input type="password" id="cfg_smtp_pass"></div>
              <div class="cfg-field"><label>Alert Email To</label><input type="text" id="cfg_alert_email_to"></div>
            </div>
          </div>

          <!-- Multi-Radio (v0.7.0) -->
          <div class="cfg-section">
            <div class="cfg-section-hdr" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🛰️ Multi-Radio (v0.7.0)</div>
            <div class="cfg-section-body">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_meshtastic_enabled"><label for="cfg_meshtastic_enabled">Meshtastic Enabled</label></div></div></div>
              <div class="cfg-field"><label>Default Send Network</label>
                <select id="cfg_default_send_network">
                  <option value="auto">Auto (active radios)</option>
                  <option value="meshtastic">Meshtastic</option>
                  <option value="meshcore">MeshCore</option>
                  <option value="both">Both networks</option>
                </select>
              </div>
              <div class="cfg-field"><label>Meshtastic Connect Timeout (sec)</label><input type="number" id="cfg_meshtastic_connect_timeout_sec" placeholder="30"></div>
            </div>
          </div>

          <!-- MeshCore (v0.7.0) -->
          <div class="cfg-section">
            <div class="cfg-section-hdr collapsed" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🟣 MeshCore Radio (v0.7.0)</div>
            <div class="cfg-section-body hidden">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mc_enabled"><label for="cfg_mc_enabled">Enable MeshCore</label></div></div></div>
              <div class="cfg-field"><label>Connection Type</label>
                <select id="cfg_mc_connection_type">
                  <option value="serial">Serial</option>
                  <option value="tcp">TCP</option>
                  <option value="ble">BLE (Bluetooth)</option>
                </select>
              </div>
              <div class="cfg-field"><label>Serial Port</label><input type="text" id="cfg_mc_serial_port" placeholder="/dev/ttyUSB1"></div>
              <div class="cfg-field"><label>Serial Baud</label><input type="number" id="cfg_mc_serial_baud" placeholder="115200"></div>
              <div class="cfg-field"><label>TCP Host</label><input type="text" id="cfg_mc_tcp_host" placeholder="192.168.1.100"></div>
              <div class="cfg-field"><label>TCP Port</label><input type="number" id="cfg_mc_tcp_port" placeholder="5000"></div>
              <div class="cfg-field"><label>BLE Address</label><input type="text" id="cfg_mc_ble_address" placeholder="address, node name, or blank = auto-scan"></div>
              <div class="cfg-field"><label>BLE Pairing PIN</label><input type="text" id="cfg_mc_ble_pin" placeholder="6-digit passkey (if the node requires one)"></div>
              <div class="cfg-field"><label>BLE Adapter</label><input type="text" id="cfg_mc_ble_adapter" placeholder="blank = default (e.g. hci1 for a USB BT5 dongle)"></div>
              <div class="cfg-field"><label>Advert Interval (sec)</label><input type="number" id="cfg_mc_advert_interval_sec" placeholder="1800"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mc_bridge_enabled"><label for="cfg_mc_bridge_enabled">Bridge Chat to Meshtastic</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mc_send_adverts"><label for="cfg_mc_send_adverts">Send Adverts (DM discovery)</label></div></div></div>
            </div>
          </div>

          <!-- MCP Server (v0.7.0) -->
          <div class="cfg-section">
            <div class="cfg-section-hdr collapsed" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🔌 MCP Server (v0.7.0)</div>
            <div class="cfg-section-body hidden">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mcp_enabled"><label for="cfg_mcp_enabled">Enable MCP Server</label></div></div></div>
              <div class="cfg-field full"><label>Auth Token (blank = auto-generate)</label><input type="password" id="cfg_mcp_auth_token"></div>
              <div class="cfg-field"><label>Rate Limit (per min)</label><input type="number" id="cfg_mcp_rate_limit_per_min" placeholder="120"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mcp_require_auth"><label for="cfg_mcp_require_auth">Require Auth (bearer token)</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_mcp_allow_emergency"><label for="cfg_mcp_allow_emergency">Allow Emergency Tool</label></div></div></div>
            </div>
          </div>

          <!-- WebUI access control (v0.7.6.0) -->
          <div class="cfg-section">
            <div class="cfg-section-hdr collapsed" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🔐 WebUI Access</div>
            <div class="cfg-section-body hidden">
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_webui_auth_enabled"><label for="cfg_webui_auth_enabled">Require Login</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_webui_auth_protect_api"><label for="cfg_webui_auth_protect_api">Login also covers API endpoints (/send, /messages, /nodes …)</label></div></div></div>
              <div class="cfg-field"><label>Username</label><input type="text" id="cfg_webui_auth_username" placeholder="admin" autocomplete="off"></div>
              <div class="cfg-field"><label>Password (blank = generate at next start)</label><input type="password" id="cfg_webui_auth_password" autocomplete="new-password"></div>
              <div class="cfg-field full"><label>API Token for scripts (optional)</label><input type="password" id="cfg_webui_auth_api_token" autocomplete="off"></div>
              <div class="cfg-field full"><label>Paths that skip the login (comma-separated; webhooks called by outside services)</label><input type="text" id="cfg_webui_auth_exempt_paths" placeholder="/mcp, /twilio_webhook, /discord_webhook"></div>
              <div class="cfg-field"><label>Listen Address</label><input type="text" id="cfg_webui_host" placeholder="0.0.0.0 (all) or 127.0.0.1 (this machine)"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_webui_redact_secrets"><label for="cfg_webui_redact_secrets">Hide keys, tokens and passwords in the browser</label></div></div></div>
              <div style="grid-column:1/-1; color:#888; font-size:0.85em; line-height:1.45;">With <strong>Require Login</strong> on, the dashboard <em>and every HTTP API endpoint</em> ask for the username and password. Scripts send the API token instead (<code>Authorization: Bearer &lt;token&gt;</code>). Untick <strong>Login also covers API endpoints</strong> to leave <code>/send</code>, <code>/messages</code>, <code>/nodes</code>, <code>/connection_status</code> and <code>/commands_info</code> open for scripts; the dashboard, config, logs, restart and firmware stay behind the login. Paths in the skip list are never covered. A generated password is saved in <code>config.json</code> and printed once to the log, so set your own before you tick Require Login. Changes here apply after a restart.</div>
            </div>
          </div>

          <!-- Firmware Updates (v0.7.0) -->
          <div class="cfg-section">
            <div class="cfg-section-hdr collapsed" onclick="toggleCfgSection(this)"><span class="cfg-arrow">▼</span> 🔄 Firmware &amp; Updates (v0.7.0)</div>
            <div class="cfg-section-body hidden">
              <div class="cfg-field"><label>Check Interval (sec)</label><input type="number" id="cfg_fw_check_interval_sec" placeholder="86400"></div>
              <div class="cfg-toggles"><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_fw_auto_check"><label for="cfg_fw_auto_check">Auto-Check for Updates</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_fw_allow_flashing"><label for="cfg_fw_allow_flashing">Allow Flashing (ESP32)</label></div></div><div class="cfg-field"><div class="cfg-check"><input type="checkbox" id="cfg_fw_auto_update"><label for="cfg_fw_auto_update">Auto-Update (unattended)</label></div></div></div>
            </div>
          </div>
        </div>
        <div id="cfgRawTab" style="display:none;">
          <textarea id="cfgRawEditor" style="width:100%; height:40vh; background:#000; color:#0f0; border:1px solid var(--theme-color); font-family:monospace;"></textarea>
          <div style="margin-top:6px; color:#888; font-size:0.85em;">Edit raw JSON directly. Saving from this tab overwrites the form values.</div>
        </div>
        <div id="cmdTab" style="display:none; max-height:55vh; overflow-y:auto; padding-right:6px;">
          <div style="margin-bottom:8px;display:flex;gap:8px;align-items:center;">
            <button class="reply-btn" onclick="addCommandRow()">+ Add Command</button>
            <span style="color:#888;font-size:0.8em;">Each command needs a <strong>/trigger</strong>, a response type, and a description.</span>
          </div>
          <div id="cmdFormRows"></div>
          <textarea id="cmdEditor" style="display:none;"></textarea>
        </div>
        <div id="motdTab" style="display:none;">
          <label style="color:#ccc;font-weight:bold;display:block;margin-bottom:6px;">Message of the Day</label>
          <p style="color:#888;font-size:0.8em;margin:0 0 8px;">This message is shown to users when they connect. Keep it short and welcoming.</p>
          <textarea id="motdEditor" style="width:100%; height:80px; background:#000; color:#ffa; border:1px solid var(--theme-color); font-family:monospace; border-radius:4px; padding:8px; box-sizing:border-box;" placeholder="Welcome message..."></textarea>
        </div>
        <div style="margin-top:8px; color:#ccc;">
          Tip: Use the form view for easy editing, or Raw JSON for advanced changes.
        </div>
      </div>
    </div>
  </div>
  <div id="extensionsModal" class="modal-overlay" onclick="if(event.target===this) closeExtensionsModal()">
    <div class="modal-content" style="max-width:1100px;">
      <div class="modal-header">
        <h3>Extensions Manager</h3>
        <button class="modal-close" onclick="closeExtensionsModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="margin-bottom:10px; display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
          <button class="reply-btn" onclick="loadExtensionsStatus()">Refresh</button>
          <button class="mark-read-btn" onclick="reloadExtensions()">Hot-Reload Extensions</button>
          <span style="color:#888; font-size:0.9em;">Enable/disable changes require a reload or restart.</span>
        </div>
        <div style="margin-bottom:12px; border:1px solid var(--theme-color); border-radius:8px; max-height:40vh; overflow:auto;">
          <div class="ext-grid ext-grid-head" style="background:#222; border-bottom:1px solid var(--theme-color); font-weight:bold; color:var(--theme-color); font-size:0.9em;">
            <span class="ext-dot"></span>
            <span class="ext-name">Extension</span>
            <span class="ext-status">Status</span>
            <span class="ext-cmds">Commands</span>
            <span class="ext-actions">Actions</span>
          </div>
          <div id="extensionsListBody"></div>
        </div>
        <div id="extConfigPanel" style="display:none; border:1px solid var(--theme-color); border-radius:8px; padding:12px; background:#0a0a0a;">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:8px;">
            <h4 id="extConfigTitle" style="margin:0; color:var(--theme-color);">Extension Config</h4>
            <span style="color:#888; font-size:0.85em;" id="extConfigSlug"></span>
          </div>
          <textarea id="extConfigEditor" style="width:100%; height:30vh; background:#000; color:#0f0; border:1px solid var(--theme-color); font-family:monospace; font-size:0.95em;"></textarea>
          <div style="margin-top:8px; display:flex; gap:10px;">
            <button class="mark-read-btn" onclick="saveExtensionConfig()">Save Config</button>
            <button class="reply-btn" onclick="document.getElementById('extConfigPanel').style.display='none'; activeExtConfigSlug=null;">Close Editor</button>
          </div>
          <div style="margin-top:6px; color:#888; font-size:0.85em;">Changes are saved to disk. A reload or restart is needed for most settings to take effect.</div>
        </div>
      </div>
    </div>
  </div>

  <div id="channelAgentsModal" class="modal-overlay" onclick="if(event.target===this) closeChannelAgentsModal()">
    <div class="modal-content" style="max-width:900px;">
      <div class="modal-header">
        <h3>🤖 Channel Agents</h3>
        <button class="modal-close" onclick="closeChannelAgentsModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="color:#bbb; font-size:0.9em; margin-bottom:10px;">
          Assign a channel to a specific <strong>AI provider</strong> or a loaded <strong>extension</strong>.
          Plain-text (non-command) messages on an assigned channel are routed to that agent, bypassing the
          global reply-in-channels setting. Slash commands still work everywhere. Changes apply <strong>live</strong> — no restart needed.
        </div>
        <div style="margin-bottom:10px; display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
          <button class="reply-btn" onclick="refreshChannelAgents()">Refresh</button>
          <button class="mark-read-btn" onclick="saveChannelAgents()">Save &amp; Apply</button>
          <button class="reply-btn" onclick="toggleAiEndpointsPanel()" title="Define multiple named AI targets (e.g. 2 OpenAI-compatible endpoints)">🔌 Manage AI Endpoints</button>
        </div>
        <div id="aiEndpointsPanel" style="display:none; border:1px solid #5b2a86; border-radius:8px; padding:12px; margin-bottom:12px; background:#0a0a0a;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
            <h4 style="margin:0; color:#c5a3ff;">🔌 Named AI Endpoints</h4>
            <span style="color:#888; font-size:0.8em;">OpenAI-compatible targets</span>
          </div>
          <div style="color:#bbb; font-size:0.84em; margin-bottom:8px;">
            Give each AI target a unique <strong>name</strong>, a <strong>type</strong>, and its own URL/key/model — then pick it per channel above
            (under "Named Endpoints"). This lets you point two channels at, say, two different OpenAI-compatible agents.
            Each endpoint shows a live <strong>heartbeat</strong> dot (🟢 online · 🟡 reachable/auth · 🔴 offline) — a token-free <code>/models</code> ping, so it never spends AI tokens.
          </div>
          <div id="aiEndpointsBody"></div>
          <div style="margin-top:8px; display:flex; gap:10px; flex-wrap:wrap;">
            <button class="reply-btn" onclick="addAiEndpointRow()">+ Add Endpoint</button>
            <button class="mark-read-btn" onclick="saveAiEndpoints()">Save Endpoints</button>
          </div>
        </div>
        <div style="border:1px solid var(--theme-color); border-radius:8px; max-height:50vh; overflow:auto;">
          <div class="ca-grid ca-grid-head" style="background:#222; border-bottom:1px solid var(--theme-color); font-weight:bold; color:var(--theme-color); font-size:0.9em;">
            <span class="ca-ch">Channel</span>
            <span class="ca-typecell">Agent Type</span>
            <span class="ca-provcell">Provider / Extension</span>
            <span class="ca-pincell">PIN</span>
          </div>
          <div id="channelAgentsBody"></div>
        </div>
        <div style="margin-top:8px; color:#888; font-size:0.82em;">
          Channels marked <span style="color:#e6a;">(from Home Assistant config)</span> come from the legacy
          <code>home_assistant_channel_index</code> setting; saving here makes the assignment explicit.
        </div>
      </div>
    </div>
  </div>

  <div id="channelBridgeModal" class="modal-overlay" onclick="if(event.target===this) closeChannelBridgeModal()">
    <div class="modal-content" style="max-width:820px;">
      <div class="modal-header">
        <h3>🌉 Channel Bridge (Meshtastic ⇄ MeshCore)</h3>
        <button class="modal-close" onclick="closeChannelBridgeModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="color:#bbb; font-size:0.9em; margin-bottom:10px;">
          When both radios are connected, chat messages on a linked channel are mirrored to the other network
          (tagged with the sender's name). Slash commands and AI replies are never bridged. Changes apply
          <strong>live</strong> — no restart needed.
        </div>
        <div id="bridgeStatusNote" style="margin-bottom:10px; font-size:0.85em;"></div>
        <div style="display:flex; gap:14px; flex-wrap:wrap; align-items:center; margin-bottom:10px;">
          <label style="color:#ccc; font-size:0.9em; white-space:nowrap;"><input type="checkbox" id="bridgeEnabled"> 🌉 Bridge enabled</label>
          <span style="color:#888; font-size:0.85em;">MT tag</span>
          <input type="text" id="bridgeTagMt" placeholder="[MT]" style="width:70px;background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:3px 6px;">
          <span style="color:#888; font-size:0.85em;">MC tag</span>
          <input type="text" id="bridgeTagMc" placeholder="[MC]" style="width:70px;background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:3px 6px;">
        </div>
        <div style="border:1px solid var(--theme-color); border-radius:8px; overflow:hidden;">
          <div style="background:#222; padding:8px 12px; border-bottom:1px solid var(--theme-color); display:flex; gap:14px; font-weight:bold; color:var(--theme-color); font-size:0.9em;">
            <span style="flex:1;">📡 Meshtastic Channel</span>
            <span style="min-width:120px;">Direction</span>
            <span style="flex:1;">🟣 MeshCore Channel</span>
            <span style="width:30px;"></span>
          </div>
          <div id="bridgeLinksBody" style="max-height:42vh; overflow:auto;"></div>
        </div>
        <div style="margin-top:10px; display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
          <button class="reply-btn" onclick="addBridgeLinkRow()">+ Add Link</button>
          <button class="reply-btn" onclick="refreshChannelBridge()">Refresh</button>
          <button class="mark-read-btn" onclick="saveChannelBridge()">Save &amp; Apply</button>
        </div>
        <div style="margin-top:8px; color:#888; font-size:0.82em;">
          "Both" mirrors in both directions. Channel numbers are the per-device channel <em>indexes</em>
          (they can differ between the two radios). The default link is Meshtastic 0 ⇄ MeshCore 0.
        </div>
      </div>
    </div>
  </div>

  <div id="emergencyModal" class="modal-overlay" onclick="if(event.target===this) closeEmergencyModal()">
    <div class="modal-content" style="max-width:760px; border:3px solid #ff5252;">
      <div class="modal-header" style="background:#b00000;">
        <h3 style="color:#fff;">🚨 Emergency Alerts</h3>
        <button class="modal-close" onclick="closeEmergencyModal()">Close</button>
      </div>
      <div class="modal-body">
        <div style="color:#ffcaca; font-size:0.9em; margin-bottom:10px;">
          One or more nodes triggered an <strong>/emergency</strong> alert. Review the details below.
          Alerts must be cleared manually.
        </div>
        <div id="emergencyList" style="max-height:55vh; overflow:auto;"></div>
        <div style="margin-top:12px; display:flex; gap:10px; flex-wrap:wrap;">
          <button class="mark-read-btn" style="background:#b00000;color:#fff;border-color:#ff5252;" onclick="clearAllEmergencies()">✓ Clear All Alerts</button>
          <button class="reply-btn" onclick="closeEmergencyModal()">Close (keep alerts)</button>
        </div>
      </div>
    </div>
  </div>
  <div id="settingsOverlay" class="settings-overlay"></div>
  <div class="settings-panel" id="settingsPanel">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <h2 style="margin:0;">⚙️ UI Settings</h2>
      <button onclick="document.getElementById('settingsPanel').classList.remove('open');document.getElementById('settingsOverlay').classList.remove('open');document.getElementById('settingsFloatBtn').textContent='Show UI Settings';" style="background:none;border:1px solid #666;color:#fff;font-size:1.2em;cursor:pointer;border-radius:4px;padding:2px 10px;" title="Close">&times;</button>
    </div>
    <div class="settings-two-col">
      <div>
        <h3>🎨 Appearance</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px 12px; align-items:center;">
          <label for="uiColorPicker">Button Theme Color</label>
          <input type="color" id="uiColorPicker" value="#ffa500">

          <label for="hueRotateEnabled">Hue Rotation</label>
          <input type="checkbox" id="hueRotateEnabled">

          <label for="hueRotateSpeed">Rotation Speed</label>
          <input type="range" id="hueRotateSpeed" min="5" max="60" step="0.1" value="10" style="width:100%;">

          <label for="mapStyleSelect">Map Style</label>
          <select id="mapStyleSelect" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;">
          </select>

          <label for="bgMeshEnabled">Mesh Background</label>
          <input type="checkbox" id="bgMeshEnabled" checked>

          <label for="bgMeshSpeed">Mesh Speed</label>
          <input type="range" id="bgMeshSpeed" min="0.1" max="3" step="0.1" value="1" style="width:100%;">

          <label for="bgMeshColor">Mesh Color</label>
          <input type="color" id="bgMeshColor" value="#ffa500">

          <label for="bgMeshThickness">Mesh Line Thickness</label>
          <input type="range" id="bgMeshThickness" min="0.5" max="5" step="0.5" value="2" style="width:100%;">

          <label for="bgPanelOpacity">Box Opacity</label>
          <input type="range" id="bgPanelOpacity" min="0.2" max="1" step="0.05" value="0.65" style="width:100%;" title="Lower = more transparent boxes (more grid shows through)">
        </div>

        <h3>🗺️ Offline Map Image</h3>
        <div style="display:grid; grid-template-columns:auto 1fr; gap:8px 12px; align-items:center;">
          <label>Image File</label>
          <input type="file" id="offlineMapUpload" accept="image/*" style="font-size:0.85em;">
          <label>North Lat</label>
          <input type="number" id="offlineMapNorth" step="0.001" placeholder="e.g. 40.0" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;">
          <label>South Lat</label>
          <input type="number" id="offlineMapSouth" step="0.001" placeholder="e.g. 39.0" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;">
          <label>West Lon</label>
          <input type="number" id="offlineMapWest" step="0.001" placeholder="e.g. -105.0" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;">
          <label>East Lon</label>
          <input type="number" id="offlineMapEast" step="0.001" placeholder="e.g. -104.0" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;">
          <div style="grid-column:1/-1;display:flex;gap:8px;">
            <button type="button" onclick="uploadOfflineMapImage()" style="background:#2196f3;color:#fff;border:none;padding:6px 14px;border-radius:6px;font-weight:bold;cursor:pointer;">Upload & Save</button>
            <button type="button" onclick="clearOfflineMapImage()" style="background:#611;color:#fff;border:none;padding:6px 14px;border-radius:6px;font-weight:bold;cursor:pointer;">Clear</button>
          </div>
          <p style="grid-column:1/-1;color:#888;font-size:0.75em;margin:0;">Upload a map image and set lat/lon bounds. Select "Offline Image" in Map Style to use it. The image is stored in your browser.</p>
        </div>

        <h3>🎨 Section Colors</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px 12px; align-items:center;">
          <label for="colorMapPicker">🗺️ Node Map</label>
          <input type="color" id="colorMapPicker" value="#ffa500">
          <label for="colorSendPicker">✉️ Send Message</label>
          <input type="color" id="colorSendPicker" value="#ffa500">
          <label for="colorDmPicker">📨 Direct Messages</label>
          <input type="color" id="colorDmPicker" value="#ffa500">
          <label for="colorChannelPicker">📡 Channel Messages</label>
          <input type="color" id="colorChannelPicker" value="#ffa500">
          <label for="colorNodesPicker">📋 Available Nodes</label>
          <input type="color" id="colorNodesPicker" value="#ffa500">
          <label for="colorDiscordPicker">🎮 Discord</label>
          <input type="color" id="colorDiscordPicker" value="#ffa500">
        </div>

        <h3>🌐 Timezone</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px 12px; align-items:center;">
          <label for="timezoneSelect">Timezone</label>
          <select id="timezoneSelect" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;">
            <option value="-12">UTC-12 (Baker Island)</option>
            <option value="-11">UTC-11 (Samoa)</option>
            <option value="-10">UTC-10 (Hawaii)</option>
            <option value="-9">UTC-9 (Alaska)</option>
            <option value="-8">UTC-8 (Pacific)</option>
            <option value="-7">UTC-7 (Mountain)</option>
            <option value="-6">UTC-6 (Central)</option>
            <option value="-5">UTC-5 (Eastern)</option>
            <option value="-4">UTC-4 (Atlantic)</option>
            <option value="-3">UTC-3 (Buenos Aires)</option>
            <option value="-2">UTC-2 (Mid-Atlantic)</option>
            <option value="-1">UTC-1 (Azores)</option>
            <option value="0">UTC+0 (London / GMT)</option>
            <option value="1">UTC+1 (Berlin / CET)</option>
            <option value="2">UTC+2 (Cairo / EET)</option>
            <option value="3">UTC+3 (Moscow)</option>
            <option value="4">UTC+4 (Dubai)</option>
            <option value="5">UTC+5 (Karachi)</option>
            <option value="6">UTC+6 (Dhaka)</option>
            <option value="7">UTC+7 (Bangkok)</option>
            <option value="8">UTC+8 (Singapore)</option>
            <option value="9">UTC+9 (Tokyo)</option>
            <option value="10">UTC+10 (Sydney)</option>
            <option value="11">UTC+11 (Solomon Is.)</option>
            <option value="12">UTC+12 (Auckland)</option>
            <option value="13">UTC+13 (Tonga)</option>
            <option value="14">UTC+14 (Line Islands)</option>
          </select>
        </div>

        <h3>📦 Section Visibility</h3>
        <p style="color:#888;font-size:0.8em;margin:0 0 6px;">Toggle sections on/off. Hidden sections can be restored here.</p>
        <div id="sectionVisibilityList"></div>

        <h3>📍 My Location (Manual GPS)</h3>
        <p style="color:#888;font-size:0.8em;margin:0 0 6px;">Set your latitude and longitude manually for distance calculations when your node has no GPS.</p>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px 12px; align-items:center;">
          <label for="myLatInput">Latitude</label>
          <input type="number" id="myLatInput" step="0.00001" placeholder="e.g. 40.7128" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;box-sizing:border-box;">
          <label for="myLonInput">Longitude</label>
          <input type="number" id="myLonInput" step="0.00001" placeholder="e.g. -74.0060" style="background:#222;color:#fff;border:1px solid #555;border-radius:4px;padding:4px;width:100%;box-sizing:border-box;">
          <div style="grid-column:1/-1;color:#666;font-size:0.75em;">Leave blank to use the connected node's GPS. Manual values override node GPS for distance and map "You" marker.</div>
        </div>

        <h3>📡 Channel Names</h3>
        <p style="color:#888;font-size:0.8em;margin:0 0 6px;">Rename channels in the UI. Names are pulled from your node automatically. Override them here.</p>
        <div id="channelNamesList" style="display:grid; grid-template-columns:auto 1fr; gap:4px 8px; align-items:center;"></div>
      </div>
      <div>
        <h3>🔊 Notification Sounds</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px 12px; align-items:center;">
          <label for="soundEnabled">Sound Enabled</label>
          <input type="checkbox" id="soundEnabled" checked>

          <label for="soundVolume">Volume <span id="soundVolumeVal" style="color:#aaa;">70%</span></label>
          <input type="range" id="soundVolume" min="0" max="1" step="0.05" value="0.7" oninput="document.getElementById('soundVolumeVal').textContent=Math.round(this.value*100)+'%'" style="width:100%;">

          <label for="soundTypeSelect">Default Sound</label>
          <div>
            <select id="soundTypeSelect" style="width:100%;"></select>
            <button type="button" class="reply-btn" onclick="testSelectedSound()" style="margin-top:4px; font-size:0.85em;">Test</button>
          </div>

          <label for="soundTypeDmSelect">DM Sound</label>
          <div>
            <select id="soundTypeDmSelect" style="width:100%;"></select>
            <button type="button" class="reply-btn" onclick="testSoundSelect('soundTypeDmSelect')" style="margin-top:4px; font-size:0.85em;">Test</button>
          </div>

          <label for="soundTypeChannelSelect">Channel Sound</label>
          <div>
            <select id="soundTypeChannelSelect" style="width:100%;"></select>
            <button type="button" class="reply-btn" onclick="testSoundSelect('soundTypeChannelSelect')" style="margin-top:4px; font-size:0.85em;">Test</button>
          </div>
        </div>

        <h3>🎵 Custom Sound Library</h3>
        <p style="color:#888;font-size:0.8em;margin:0 0 6px;">Upload audio files to use as custom notification sounds for any section or node.</p>
        <div id="customSoundsLibrary"></div>
        <div style="margin-top:6px;display:flex;gap:6px;align-items:center;">
          <input type="file" id="customSoundUpload" accept="audio/*" style="font-size:0.85em;">
          <button type="button" class="reply-btn" style="font-size:0.85em;" onclick="uploadCustomSound()">+ Add Sound</button>
        </div>

        <h3>📡 Per-Node Sounds</h3>
        <p style="color:#888;font-size:0.8em;margin:0 0 6px;">Assign unique sounds to specific nodes from the list of available nodes.</p>
        <div id="nodeSoundEntries"></div>
        <button type="button" class="reply-btn" style="margin-top:6px;font-size:0.85em;" onclick="addNodeSoundRow(document.getElementById('nodeSoundEntries'),'','two-tone')">+ Add Node Sound</button>
      </div>
    </div>
    <div style="margin-top:16px;padding:12px;border-top:1px solid #444;">
      <h3>ℹ️ About</h3>
      <p style="color:#ccc;font-size:0.85em;margin:4px 0;"><strong>MESH-API v""" + MESH_API_VERSION + """ Beta</strong></p>
      <p style="color:#aaa;font-size:0.8em;margin:4px 0;">A powerful API and WebUI for <a href="https://meshtastic.org/" target="_blank" style="color:var(--theme-color);">Meshtastic</a> and <a href="https://meshcore.net/" target="_blank" style="color:var(--theme-color);">MeshCore</a> mesh networking devices.</p>
      <p style="color:#aaa;font-size:0.8em;margin:4px 0;">Created by <a href="https://mr-tbot.com" target="_blank" style="color:var(--theme-color);">MR-TBOT</a></p>
      <p style="color:#aaa;font-size:0.8em;margin:4px 0;"><a href="https://mesh-api.dev" target="_blank" style="color:var(--theme-color);">mesh-api.dev</a> &bull; <a href="https://github.com/mr-tbot/mesh-api" target="_blank" style="color:var(--theme-color);">GitHub</a> &bull; <a href="https://github.com/mr-tbot/mesh-api/issues" target="_blank" style="color:var(--theme-color);">Report a Bug</a></p>
    </div>
    <div class="sticky-actions" style="margin-top:12px;">
      <button id="applySettingsBtn" type="button">Apply Settings</button>
    </div>
  </div>
</div>
</body>
</html>
"""
    return html

# -----------------------------
# Commands page route
# -----------------------------
@app.route("/commands", methods=["GET"])
def commands_page():
    cmds = get_available_commands_list()
    items_html = "\n".join(
        f"<tr><td style='padding:6px 10px; border-bottom:1px solid #333;'><code>{cmd}</code></td>"
        f"<td style='padding:6px 10px; border-bottom:1px solid #333;'>{desc}</td></tr>" for cmd, desc in cmds
    )
    html = f"""
<html>
  <head>
    <title>MESH-API Commands</title>
    <style>
      body {{ background:#000; color:#fff; font-family: Arial, sans-serif; padding:20px; }}
      h1 {{ color:#ffa500; }}
      table {{ width:100%; border-collapse: collapse; background:#111; border: 2px solid #ffa500; border-radius: 8px; overflow:hidden; }}
      th {{ text-align:left; padding:10px; background:#222; border-bottom:2px solid #ffa500; }}
      code {{ color:#0ff; }}
      .note {{ color:#ccc; margin-top:10px; }}
      .alias {{ position: fixed; top: 10px; right: 10px; background:#111; border:1px solid #ffa500; color:#ffa500; padding:6px 10px; border-radius:6px; }}
    </style>
  </head>
  <body>
  <div class="alias">Alias: {AI_ALIAS_CANONICAL} (suffix: {AI_SUFFIX})</div>
    <h1>Available Commands</h1>
    <table>
      <thead>
        <tr><th>Command</th><th>Description</th></tr>
      </thead>
      <tbody>
        {items_html}
      </tbody>
    </table>
    <div class="note">Most built-ins require your unique dashed suffix. Exceptions: /emergency, /911, /ping, /test.</div>
  </body>
</html>
"""
    return html
@app.route("/ui_send", methods=["POST"])
def ui_send():
    message = request.form.get("message", "").strip()
    network = request.form.get("network", DEFAULT_SEND_NETWORK)
    targets_raw = request.form.get("targets", "").strip()
    mode = "direct" if request.form.get("destination_node", "") != "" else "broadcast"
    if mode == "direct":
        dest_node = request.form.get("destination_node", "").strip()
    else:
        dest_node = None
    if mode == "broadcast":
        # v0.7.4.1 (revamp): the Send box may post a "targets" list of
        # "<net>:<index>" tokens (mt/mc/both) — one per ticked network — so a
        # single Send fans out across networks. Fall back to the legacy single
        # "channel_index" (optionally "<net>:<index>"-prefixed) when absent.
        raw_idx = str(request.form.get("channel_index", "0")).strip()
        if ":" in raw_idx:
            pfx, _, rest = raw_idx.partition(":")
            pfx = pfx.lower()
            if pfx == "mc":
                network = "meshcore"
            elif pfx == "both":
                network = "both"
            elif pfx == "mt":
                network = "meshtastic"
            raw_idx = rest
        try:
            channel_idx = int(raw_idx)
        except (TypeError, ValueError):
            channel_idx = 0
    else:
        channel_idx = None
    if not message:
        return redirect(url_for("dashboard"))
    try:
        if mode == "direct" and dest_node:
            dest_info = f"{get_node_shortname(dest_node)} ({dest_node})"
            net_tag = "meshcore" if dest_node.startswith("!mc-") else "meshtastic"
            log_message("WebUI", f"{message} [to: {dest_info}]", direct=True, network=net_tag)
            info_print(f"[UI] Direct message to node {dest_info} => '{message}'")
            web_send(message, network, "direct", dest_node=dest_node)
        elif targets_raw:
            # Multi-network broadcast: send the message once per ticked target.
            _net_map = {"mt": "meshtastic", "mc": "meshcore", "both": "both"}
            for tok in targets_raw.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                pfx, _, rest = tok.partition(":")
                t_net = _net_map.get(pfx.lower(), "meshtastic")
                try:
                    t_idx = int(rest)
                except (TypeError, ValueError):
                    t_idx = 0
                sent_nets = resolve_send_networks(t_net)
                log_message("WebUI", f"{message} [to: Broadcast Channel {t_idx} via {'+'.join(sent_nets)}]",
                            direct=False, channel_idx=t_idx,
                            network=(sent_nets[0] if len(sent_nets) == 1 else "both"))
                info_print(f"[UI] Broadcast on channel {t_idx} via {sent_nets} => '{message}'")
                web_send(message, t_net, "broadcast", channel_idx=t_idx)
        else:
            sent_nets = resolve_send_networks(network)
            log_message("WebUI", f"{message} [to: Broadcast Channel {channel_idx} via {'+'.join(sent_nets)}]",
                        direct=False, channel_idx=channel_idx,
                        network=(sent_nets[0] if len(sent_nets) == 1 else "both"))
            info_print(f"[UI] Broadcast on channel {channel_idx} via {sent_nets} => '{message}'")
            web_send(message, network, "broadcast", channel_idx=channel_idx)
    except Exception as e:
        print(f"⚠️ /ui_send error: {e}")
    return redirect(url_for("dashboard"))

@app.route("/send", methods=["POST"])
def send_message():
    dprint("POST /send => manual JSON send")
    data = request.json
    if not data:
        return jsonify({"status": "error", "message": "No JSON payload"}), 400
    message = data.get("message")
    node_id = data.get("node_id")
    network = data.get("network", DEFAULT_SEND_NETWORK)
    # Accept both legacy "channel_index" and newer "channel" keys
    if "channel_index" in data:
        channel_idx = data.get("channel_index")
    else:
        channel_idx = data.get("channel")
    if channel_idx is None:
        channel_idx = 0
    direct = data.get("direct", False)
    # Validate inputs: allow either Direct (requires node_id) or Broadcast (requires channel_index)
    if not message:
        return jsonify({"status": "error", "message": "Missing 'message'"}), 400
    try:
        if direct:
            if node_id is None:
                return jsonify({"status": "error", "message": "Missing 'node_id' for direct send"}), 400
            net_tag = "meshcore" if (isinstance(node_id, str) and node_id.startswith("!mc-")) else "meshtastic"
            log_message("WebUI", f"{message} [to: {get_node_shortname(node_id)} ({node_id})]", direct=True, network=net_tag)
            info_print(f"[Info] Direct send to node {node_id} => '{message}'")
            web_send(message, network, "direct", dest_node=node_id)
            return jsonify({"status": "sent", "to": node_id, "direct": True, "message": message})
        else:
            # channel_idx may come as string; ensure int and default to 0 if invalid
            try:
                channel_idx = int(channel_idx)
            except (TypeError, ValueError):
                channel_idx = 0
            sent_nets = resolve_send_networks(network)
            log_message("WebUI", f"{message} [to: Broadcast Channel {channel_idx}]", direct=False, channel_idx=channel_idx,
                        network=(sent_nets[0] if len(sent_nets) == 1 else "both"))
            info_print(f"[Info] Broadcast on ch={channel_idx} via {sent_nets} => '{message}'")
            web_send(message, network, "broadcast", channel_idx=channel_idx)
            return jsonify({"status": "sent", "to": f"channel {channel_idx}", "networks": sent_nets, "message": message})
    except Exception as e:
        print(f"⚠️ Failed to send: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

# Lightweight JSON endpoint for commands list (used by modal overlay)
@app.route("/commands_info", methods=["GET"])
def commands_info():
  cmds = [{"command": c, "description": d} for c, d in get_available_commands_list()]
  return jsonify(cmds)

@app.route("/shutdown", methods=["POST"])
def shutdown_server():
    """Shut down the MESH-API server (triggered when disclaimer is declined)."""
    add_script_log("Server shutdown requested via disclaimer decline.")
    func = request.environ.get("werkzeug.server.shutdown")
    if func:
        func()
    else:
        import os, signal
        os.kill(os.getpid(), signal.SIGTERM)
    return "Server shutting down...", 200

def connect_interface():
    """Return a Meshtastic interface with the baud rate from config.

    Resolution order:
      1. Wi‑Fi TCP bridge
      2. Bluetooth Low Energy (BLE)
      3. Local MeshInterface()
      4. USB SerialInterface (explicit path or auto‑detect)
    """
    global connection_status, last_error_message
    try:
        # 1️⃣  Wi‑Fi bridge -------------------------------------------------
        if USE_WIFI and WIFI_HOST and TCPInterface is not None:
            print(f"TCPInterface → {WIFI_HOST}:{WIFI_PORT}")
            connection_status, last_error_message = "Connected", ""
            return TCPInterface(hostname=WIFI_HOST, portNumber=WIFI_PORT)

        # 2️⃣  Bluetooth Low Energy ----------------------------------------
        if USE_BLUETOOTH and BLE_INTERFACE_AVAILABLE:
            if BLE_ADDRESS:
                print(f"BLEInterface → {BLE_ADDRESS}")
                iface = BLEInterface(BLE_ADDRESS)
            else:
                print("BLEInterface auto‑scan (no address specified) …")
                iface = BLEInterface(None)
            connection_status, last_error_message = "Connected", ""
            return iface

        if USE_BLUETOOTH and not BLE_INTERFACE_AVAILABLE:
            print("⚠️ Bluetooth requested but BLE support is not available. "
                  "Install the 'bleak' package: pip install bleak")
            print("Falling through to next connection method…")

        # 3️⃣  Local mesh interface ---------------------------------------
        if USE_MESH_INTERFACE and MESH_INTERFACE_AVAILABLE:
            print("MeshInterface() for direct‑radio mode")
            connection_status, last_error_message = "Connected", ""
            return MeshInterface()

        # 4️⃣  USB serial --------------------------------------------------
        if SERIAL_PORT:
            print(f"SerialInterface on '{SERIAL_PORT}' (default baud, will switch to {SERIAL_BAUD}) …")
            iface = meshtastic.serial_interface.SerialInterface(devPath=SERIAL_PORT)
        else:
            print(f"SerialInterface auto‑detect (default baud, will switch to {SERIAL_BAUD}) …")
            iface = meshtastic.serial_interface.SerialInterface()

        # Attempt to change baudrate after opening
        try:
            ser = getattr(iface, "_serial", None)
            if ser is not None and hasattr(ser, "baudrate"):
                ser.baudrate = SERIAL_BAUD
                print(f"Baudrate switched to {SERIAL_BAUD}")
        except Exception as e:
            print(f"⚠️ could not set baudrate to {SERIAL_BAUD}: {e}")

        connection_status, last_error_message = "Connected", ""
        return iface

    except Exception as exc:
        connection_status, last_error_message = "Disconnected", str(exc)
        add_script_log(f"Connection error: {exc}")
        raise

def connect_interface_with_timeout(timeout=30):
    """Run connect_interface() but never block longer than `timeout` seconds.

    Fixes the issue where an unreachable Wi-Fi/TCP node (e.g. after a DHCP IP
    change) left MESH-API hanging indefinitely inside the blocking connect (#58).
    """
    result = {}

    def _worker():
        try:
            result["iface"] = connect_interface()
        except Exception as exc:  # noqa: BLE001 - re-raised on the calling thread
            result["error"] = exc

    th = threading.Thread(target=_worker, name="mt-connect", daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        global connection_status, last_error_message
        connection_status = "Disconnected"
        last_error_message = f"Connect timed out after {timeout}s"
        raise TimeoutError(last_error_message)
    if "error" in result:
        raise result["error"]
    return result.get("iface")

def thread_excepthook(args):
    logging.error(f"Meshtastic thread error: {args.exc_value}")
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
    global connection_status
    connection_status = "Disconnected"
    reset_event.set()

threading.excepthook = thread_excepthook

def _close_interface(iface):
    """Close a Meshtastic interface on purpose (reconnect, restart, firmware flash).

    The Meshtastic library announces every interface whose reader ended as
    "meshtastic.connection.lost", also one that we closed ourselves. The mark tells
    on_connection_lost() to leave that announcement alone.
    """
    if iface is None:
        return
    try:
        iface._mesh_api_closing = True
        iface.close()
    except Exception:
        pass

def on_connection_lost(interface):
    """The Meshtastic library reports that the link to the radio is gone.

    A USB radio that is unplugged or resets (and a dropped TCP or BLE link) ends the
    library's reader thread without an exception, so neither thread_excepthook nor
    on_receive ever saw it: connection_status stayed "Connected" and the port was never
    opened again when the radio came back. Mark the link as down and let the main loop
    reconnect, with its usual backoff, until the radio answers again.
    """
    global connection_status, last_error_message
    if interface is not globals().get("interface"):
        return  # an interface that was already replaced, or a connect attempt that was given up
    if getattr(interface, "_mesh_api_closing", False):
        return  # closed by us
    if connection_status == "Disconnected":
        return  # already known, a reconnect is on its way
    print("⚠️ Meshtastic connection lost (radio unplugged, reset or link dropped). Reconnecting...")
    add_script_log("Meshtastic connection lost; reconnecting.")
    connection_status, last_error_message = "Disconnected", "Meshtastic connection lost"
    reset_event.set()

def _mark_meshcore_started():
    _meshcore_started.set()


def _ensure_meshcore_started(delay_sec=0):
    """Start the MeshCore radio exactly once (staged startup).

    Called after Meshtastic connects so MeshCore's polling doesn't contend with
    Meshtastic's heavy startup handshake on a shared/power-limited USB bus.
    """
    if meshcore_manager is None:
        return
    if _meshcore_started.is_set():
        return
    _mark_meshcore_started()

    def _starter():
        if delay_sec:
            time.sleep(delay_sec)
        try:
            meshcore_manager.start()
            print("MeshCore radio: started" + ("" if meshcore_manager.available
                  else " (but 'meshcore' package missing — run: pip install meshcore)"))
        except Exception as exc:
            print(f"⚠️ MeshCore radio failed to start: {exc}")

    threading.Thread(target=_starter, name="meshcore-staged-start", daemon=True).start()


def main():
    global interface, restart_count, server_start_time, reset_event, STARTUP_INFO_PRINTED, connection_status
    server_start_time = server_start_time or datetime.now(timezone.utc)
    restart_count += 1
    add_script_log(f"Server restarted. Restart count: {restart_count}")
    print("Starting MESH-API server...")
    # Print example AI suffix (alias) and commands immediately after startup banner
    if not STARTUP_INFO_PRINTED:
        try:
            print(f"example AI command Suffix (Alias): -{AI_SUFFIX} (can be set in config)")
            print(f"Commands: {get_available_commands_text()}")
        except Exception as e:
            print(f"⚠️ Could not print commands list: {e}")
        STARTUP_INFO_PRINTED = True
    load_archive()
        # Additional startup info:
    if ENABLE_DISCORD:
        print(f"Discord configuration enabled: Inbound channel index: {DISCORD_INBOUND_CHANNEL_INDEX}, Webhook URL is {'set' if DISCORD_WEBHOOK_URL else 'not set'}, Bot Token is {'set' if DISCORD_BOT_TOKEN else 'not set'}, Channel ID is {'set' if DISCORD_CHANNEL_ID else 'not set'}.")
    else:
        print("Discord configuration disabled.")
    if ENABLE_TWILIO:
        if TWILIO_SID and TWILIO_AUTH_TOKEN and ALERT_PHONE_NUMBER and TWILIO_FROM_NUMBER:
            print("Twilio is configured for emergency SMS.")
        else:
            print("Twilio is not properly configured for emergency SMS.")
    else:
        print("Twilio is disabled.")
    if ENABLE_SMTP:
        if SMTP_HOST and SMTP_USER and SMTP_PASS and ALERT_EMAIL_TO:
            print("SMTP is configured for emergency email alerts.")
        else:
            print("SMTP is not properly configured for emergency email alerts.")
    else:
        print("SMTP is disabled.")
    # -----------------------------
    # Extension System Startup
    # -----------------------------
    global extension_loader, meshcore_manager
    # v0.7.0: bring up the core-owned MeshCore radio (first-class, not a plugin).
    # On power-constrained hosts (e.g. a Pi Zero with two CP210x radios sharing
    # one USB bus), starting MeshCore's polling *before* Meshtastic finishes its
    # heavy config-download handshake causes USB contention that breaks the
    # Meshtastic connect. So when both radios are enabled we only construct the
    # manager here and defer .start() until Meshtastic is connected (staged
    # startup, see _ensure_meshcore_started()). In MeshCore-only/standalone mode
    # we start it immediately.
    if meshcore_manager is None and (MESHCORE_ENABLED or MESHCORE_CONFIG.get("enabled")):
        try:
            from meshcore_core import MeshCoreManager
            meshcore_manager = MeshCoreManager(
                MESHCORE_CONFIG,
                on_inbound=handle_meshcore_inbound,
                log=add_script_log,
            )
            if not MESHTASTIC_ENABLED:
                meshcore_manager.start()
                _mark_meshcore_started()
                print("MeshCore radio: enabled" + ("" if meshcore_manager.available
                      else " (but 'meshcore' package missing — run: pip install meshcore)"))
            else:
                print("MeshCore radio: enabled (staged — will start after Meshtastic connects)")
        except Exception as e:
            print(f"⚠️ MeshCore radio failed to initialise: {e}")
            meshcore_manager = None
    app_context = None
    sync_bundled_extensions()
    try:
        from extensions.loader import ExtensionLoader
        app_context = {
            "interface": interface,
            "flask_app": app,
            "send_broadcast_chunks": send_broadcast_chunks,
            "send_direct_chunks": send_direct_chunks,
            "add_script_log": add_script_log,
            "get_node_shortname": get_node_shortname,
            "get_node_fullname": get_node_fullname,
            "get_node_location": get_node_location,
            "config": config,
            "sanitize_model_output": sanitize_model_output,
            "log_message": log_message,
            "add_ai_prefix": add_ai_prefix,
            "handle_command": handle_command,
            "parse_incoming_text": parse_incoming_text,
            "get_ai_response": get_ai_response,
            "MAX_RESPONSE_LENGTH": MAX_RESPONSE_LENGTH,
            "MAX_CHUNK_SIZE": MAX_CHUNK_SIZE,
            "CHUNK_DELAY": CHUNK_DELAY,
            "SYSTEM_PROMPT": SYSTEM_PROMPT,
            "AI_NODE_NAME": AI_NODE_NAME,
            "AI_PREFIX_TAG": AI_PREFIX_TAG,
            "server_start_time": server_start_time,
            # --- v0.7.0 multi-radio surface for extensions ---
            "meshcore_manager": meshcore_manager,
            "meshtastic_enabled": MESHTASTIC_ENABLED,
            "meshcore_enabled": MESHCORE_ENABLED,
            "dispatch_response": dispatch_response,
            "web_send": web_send,
            "resolve_send_networks": resolve_send_networks,
            "route_and_respond": route_and_respond,
            "notify_extensions_inbound": notify_extensions_inbound,
            # v0.7.5.5: lets an extension that watches a channel on its own
            # (Home Assistant) stand down when a Channel Agent owns that channel.
            "get_channel_agent": get_channel_agent,
        }
        extension_loader = ExtensionLoader(EXTENSIONS_PATH, app_context)
        extension_loader.load_all()
    except Exception as e:
        print(f"⚠️ Extension system failed to initialise: {e}")
        extension_loader = None

    # -----------------------------
    # v0.7.0: MCP server startup (exposes core + extensions as tools)
    # -----------------------------
    global mcp_server
    if mcp_server is None and MCP_ENABLED:
        try:
            from mcp_server import MCPServer

            def _mcp_get_nodes():
                out = []
                if interface and hasattr(interface, "nodes"):
                    for nid in interface.nodes:
                        out.append({
                            "id": nid,
                            "shortName": get_node_shortname(nid),
                            "longName": get_node_fullname(nid),
                            "network": "meshtastic",
                        })
                if meshcore_manager is not None:
                    try:
                        out.extend(meshcore_manager.get_nodes())
                    except Exception:
                        pass
                return out

            def _mcp_get_networks():
                mc = meshcore_manager.get_status() if meshcore_manager is not None else {
                    "available": False, "enabled": MESHCORE_ENABLED, "connected": False}
                return {
                    "meshtastic": {"enabled": MESHTASTIC_ENABLED,
                                    "connected": connection_status == "Connected",
                                    "status": connection_status},
                    "meshcore": mc,
                }

            def _mcp_meshtastic_channels():
                names = config.get("channel_names", {})
                return names if names else {}

            def _mcp_send_emergency(message):
                send_emergency_notification("MCP", message, None, None, None)

            mcp_providers = {
                "get_nodes": _mcp_get_nodes,
                "get_messages": lambda: list(messages),
                "get_networks": _mcp_get_networks,
                "get_meshtastic_channels": _mcp_meshtastic_channels,
                "get_meshcore_channels": (meshcore_manager.get_channels if meshcore_manager else None),
                "get_meshcore_contacts": (meshcore_manager.get_contacts if meshcore_manager else None),
                "get_commands": lambda: [{"command": c, "description": d} for c, d in get_available_commands_list()],
                "get_extension_loader": lambda: extension_loader,
                "send_emergency": _mcp_send_emergency,
            }

            def _mcp_save_config():
                _atomic_write_json(CONFIG_FILE, config)

            mcp_server = MCPServer(MCP_CONFIG, app_context, mcp_providers,
                                   log=add_script_log, save_config=_mcp_save_config)
            info = mcp_server.info()
            print(f"MCP server: enabled at POST /mcp ({info['tool_count']} tools, "
                  f"auth={'on' if info['require_auth'] else 'off'})")
        except Exception as e:
            print(f"⚠️ MCP server failed to initialise: {e}")
            mcp_server = None
    elif not MCP_ENABLED:
        print("MCP server: disabled (set mcp.enabled=true to allow external AI agents).")

    # -----------------------------
    # v0.7.0: firmware / software update manager
    # -----------------------------
    global firmware_updater
    if firmware_updater is None:
        try:
            from firmware_updater import FirmwareUpdater

            def _fw_meshtastic_device_info():
                info = {}
                try:
                    if interface is not None:
                        meta = getattr(interface, "metadata", None)
                        if meta is not None:
                            info["firmware_version"] = getattr(meta, "firmware_version", None) or getattr(meta, "firmwareVersion", None)
                            hw = getattr(meta, "hw_model", None) or getattr(meta, "hwModel", None)
                            info["hw_model"] = str(hw) if hw is not None else None
                        my = getattr(interface, "myInfo", None)
                        if my is not None:
                            info["pio_env"] = getattr(my, "pio_env", None) or getattr(my, "pioEnv", None)
                        info["port"] = SERIAL_PORT or None
                except Exception as _e:
                    dprint(f"fw mt device info error: {_e}")
                return info

            def _fw_stop_interface():
                _close_interface(interface)

            def _fw_start_interface():
                reset_event.set()  # main loop reconnects

            def _fw_save_config():
                _atomic_write_json(CONFIG_FILE, config)

            fw_providers = {
                "get_meshtastic_device_info": _fw_meshtastic_device_info,
                "get_meshcore_device_info": (meshcore_manager.get_device_info if meshcore_manager else None),
                "meshtastic_serial_port": SERIAL_PORT or None,
                "stop_interface": _fw_stop_interface,
                "start_interface": _fw_start_interface,
                "save_config": _fw_save_config,
            }
            firmware_updater = FirmwareUpdater(FIRMWARE_CONFIG, fw_providers, log=add_script_log)
            firmware_updater.start()
            print("Firmware updater: enabled (checks Mesh-API / Meshtastic / MeshCore versions)"
                  + ("" if not firmware_updater.allow_flashing else "; flashing ALLOWED"))
        except Exception as e:
            print(f"⚠️ Firmware updater failed to initialise: {e}")
            firmware_updater = None

    print(f"Launching Flask in the background on {WEBUI_HOST}:5000...")
    if WEBUI_AUTH_ENABLED:
        print(f"🔐 WebUI login required (user '{WEBUI_AUTH_USERNAME}'"
              + ("; API token accepted" if WEBUI_API_TOKEN else "") + "). "
              + ("It covers the dashboard and every HTTP API endpoint."
                 if WEBUI_AUTH_PROTECT_API else
                 "It covers the dashboard and admin endpoints; open without login: "
                 + ", ".join(WEBUI_OPEN_API_PATHS) + ".")
              + (" Never covered (exempt_paths): " + ", ".join(WEBUI_AUTH_EXEMPT_PATHS) + "."
                 if WEBUI_AUTH_EXEMPT_PATHS else ""))
    elif WEBUI_HOST not in ("127.0.0.1", "localhost", "::1"):
        print("⚠️  WebUI has NO login and listens on " + WEBUI_HOST + ":5000. Anyone who can reach it "
              "can read your API keys, change config, send to the mesh and restart MESH-API. "
              "Set webui.auth.enabled (or webui.host to 127.0.0.1) in config.json.")
    api_thread = threading.Thread(
        target=app.run,
        kwargs={"host": WEBUI_HOST, "port": 5000, "debug": False},
        daemon=True
    )
    api_thread.start()
    # If Discord polling is configured, start that thread.
    if DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID:
        threading.Thread(target=poll_discord_channel, daemon=True).start()
    # v0.7.0: actually start the connection watchdog (previously defined but never
    # launched). Helps recover from silently dead Meshtastic links (#58).
    threading.Thread(target=connection_monitor, kwargs={"initial_delay": 20}, daemon=True).start()
    # v0.7.3.6: token-free heartbeat for named AI endpoints (WebUI status dots).
    threading.Thread(target=ai_endpoint_heartbeat_loop, name="ai-endpoint-heartbeat", daemon=True).start()
    # v0.7.0: MeshCore-only / standalone mode — no Meshtastic device required.
    if not MESHTASTIC_ENABLED:
        print("Meshtastic is disabled (meshtastic_enabled=false). Running standalone (MeshCore-only).")
        add_script_log("Running standalone: Meshtastic disabled, MeshCore is primary.")
        while True:
            if meshcore_manager is not None:
                connection_status = "Connected" if meshcore_manager.is_connected else "Disconnected"
            else:
                connection_status = "Disconnected"
            time.sleep(2)

    # The library's own notice of a dead link (unplugged or reset USB radio, dropped TCP/BLE).
    pub.subscribe(on_connection_lost, "meshtastic.connection.lost")
    mt_backoff = 5  # exponential-backoff base for Meshtastic reconnects
    while True:
        try:
            print("---------------------------------------------------")
            print("Attempting to connect to Meshtastic device...")
            try:
                pub.unsubscribe(on_receive, "meshtastic.receive")
            except Exception:
                pass
            try:
                pub.unsubscribe(on_packet_any, "meshtastic.receive")
            except Exception:
                pass
            _close_interface(interface)
            global mesh_interface_send_gen
            # A reconnect replaces the interface object. Anything queued against
            # the old one must know, so the generation moves before the new
            # object is published.
            mesh_interface_send_gen += 1
            interface = connect_interface_with_timeout(MESHTASTIC_CONNECT_TIMEOUT)
            # Update app_context so extensions always see the current interface
            if app_context is not None:
                app_context["interface"] = interface
            print("Subscribing to on_receive callback...")
            pub.subscribe(on_receive, "meshtastic.receive")
            # v0.7.2.3: also count every received packet (all port types) for the
            # traffic monitor, not just text messages.
            pub.subscribe(on_packet_any, "meshtastic.receive")
            print(f"AI provider set to: {AI_PROVIDER}")
            if HOME_ASSISTANT_ENABLED:
                print(f"Home Assistant multi-mode is ENABLED. Channel index: {HOME_ASSISTANT_CHANNEL_INDEX}")
                if HOME_ASSISTANT_ENABLE_PIN:
                    print("Home Assistant secure PIN protection is ENABLED.")
            print("Connection successful. Running until error or Ctrl+C.")
            add_script_log("Connection established successfully.")
            mt_backoff = 5  # reset reconnect backoff after a good connection
            # Staged MeshCore startup: now that Meshtastic's heavy handshake is
            # done, bring up MeshCore after a short settle delay so the two
            # radios don't fight over a shared/power-limited USB bus.
            _ensure_meshcore_started(delay_sec=int(MESHCORE_CONFIG.get("startup_delay_sec", 8)))
            # Inner loop: periodically check if a reset has been signaled
            while not reset_event.is_set():
                time.sleep(1)
            # Reset was signaled (e.g. connection_monitor saw a drop). Clear the
            # flag and reconnect cleanly. Previously this raised a plain OSError
            # with no errno, which fell through the `except OSError` branch below
            # without clearing reset_event or sleeping — spinning the reconnect
            # loop forever on every reset.
            print("⚠️ Reset event triggered; reconnecting...")
            add_script_log("Reset event triggered; reconnecting.")
            reset_event.clear()
            _close_interface(interface)
            time.sleep(mt_backoff)
            mt_backoff = min(60, mt_backoff * 2)
            continue
        except KeyboardInterrupt:
            print("User interrupted the script. Shutting down.")
            add_script_log("Server shutdown via KeyboardInterrupt.")
            break
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError) as e:
            print(f"⚠️ Connection error: {e}. Reconnecting in {mt_backoff}s...")
            add_script_log(f"Connection error: {e}")
            time.sleep(mt_backoff)
            mt_backoff = min(60, mt_backoff * 2)
            reset_event.clear()
            continue
        except OSError as e:
            error_code = getattr(e, 'errno', None) or getattr(e, 'winerror', None)
            if error_code in (10053, 10054, 10060):
                print(f"⚠️ Connection was forcibly closed. Reconnecting in {mt_backoff}s...")
                add_script_log(f"Connection forcibly closed: {e} (error code: {error_code})")
            else:
                # Any other OSError (including ones with no errno): still reconnect
                # cleanly rather than falling through and spinning the loop.
                print(f"⚠️ OSError: {e}. Reconnecting in {mt_backoff}s...")
                add_script_log(f"OSError: {e} (error code: {error_code})")
            _close_interface(interface)
            time.sleep(mt_backoff)
            mt_backoff = min(60, mt_backoff * 2)
            reset_event.clear()
            continue
        except Exception as e:
            logging.error(f"⚠️ Connection/runtime error: {e}")
            add_script_log(f"Error: {e}")
            print(f"Will attempt reconnect in {mt_backoff} seconds...")
            _close_interface(interface)
            time.sleep(mt_backoff)
            mt_backoff = min(60, mt_backoff * 2)
            reset_event.clear()
            continue

def connection_monitor(initial_delay=30):
    global connection_status
    time.sleep(initial_delay)
    while True:
        # Only drive Meshtastic reconnects; in MeshCore-only mode the MeshCore
        # manager handles its own reconnection.
        if MESHTASTIC_ENABLED and connection_status == "Disconnected":
            print("⚠️ Connection lost! Triggering reconnect...")
            reset_event.set()
        time.sleep(5)

# Start the watchdog thread after 20 seconds to give node a chance to connect
def poll_discord_channel():
    """Polls the Discord channel for new messages using the Discord API."""
    # Wait a short period for interface to be set up
    time.sleep(5)
    last_message_id = None
    headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    url = f"https://discord.com/api/v9/channels/{DISCORD_CHANNEL_ID}/messages"
    while True:
        try:
            params = {"limit": 10}
            if last_message_id:
                params["after"] = last_message_id
            response = requests.get(url, headers=headers, params=params)
            if response.status_code == 200:
                msgs = response.json()
                msgs = sorted(msgs, key=lambda m: int(m["id"]))
                for msg in msgs:
                    if msg["author"].get("bot"):
                        continue
                    # Only process messages that arrived after the script started
                    if last_message_id is None:
                        msg_timestamp_str = msg.get("timestamp")
                        if msg_timestamp_str:
                            msg_time = datetime.fromisoformat(msg_timestamp_str.replace("Z", "+00:00"))
                            if msg_time < server_start_time:
                                continue
                    username = msg["author"].get("username", "DiscordUser")
                    content = msg.get("content")
                    if content:
                        formatted = f"**{username}**: {content}"
                        log_message("DiscordPoll", formatted, direct=False, channel_idx=DISCORD_INBOUND_CHANNEL_INDEX)
                        if interface is None:
                            print("❌ Cannot send polled Discord message: interface is None.")
                        else:
                            send_broadcast_chunks(interface, formatted, DISCORD_INBOUND_CHANNEL_INDEX)
                        print(f"Polled and routed Discord message: {formatted}")
                        last_message_id = msg["id"]
            else:
                print(f"Discord poll error: {response.status_code} {response.text}")
        except Exception as e:
            print(f"Error polling Discord: {e}")
        time.sleep(10)

if __name__ == "__main__":
    while True:
        try:
            main()
        except KeyboardInterrupt:
            print("User interrupted the script. Exiting.")
            add_script_log("Server exited via KeyboardInterrupt.")
            break
        except Exception as e:
            logging.error(f"Unhandled error in main: {e}")
            add_script_log(f"Unhandled error: {e}")
            print("Encountered an error. Restarting in 30 seconds...")
            time.sleep(30)
