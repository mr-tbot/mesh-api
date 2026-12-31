"""Per-sender conversation memory for generic AI model providers.

Why this module exists
----------------------
Every built-in AI sender in ``mesh-api.py`` builds a request that contains one
system instruction and the single message that just arrived, so a follow-up
question loses the context of the question it follows. The Home Assistant path
already keeps continuity (``conversation_id`` per mesh sender, #61 and #67),
but nothing else does. This module gives the *generic* providers the same
per-sender continuity, with explicit bounds, because on a community install the
store grows with the number of people who discover the bot.

Design rules that are load-bearing, and enforced here rather than assumed:

* A memory key is ``(network, principal, scope)``, never a bare sender id. The
  Meshtastic ``fromId`` and the MeshCore id are different identity spaces, and
  the MeshCore id can be derived from a *channel name* (``!mc-`` plus a slug),
  which is not an authenticated principal. ``principal_key`` returns ``None``
  for anything it cannot treat as a stable radio principal, and a ``None`` key
  means "no memory, behave exactly as before".
* Direct messages and channels are separate scopes. A turn said privately can
  never be replayed into a channel reply, and channels are stateless unless the
  operator opts in.
* The retention budget is measured against the **outgoing request** (role
  framing + retained turns + current input + an output reserve), estimated
  conservatively. Provider-reported ``usage`` is kept as per-call telemetry
  only: the total of a history-bearing request includes replayed context and
  any hidden reasoning, so it is not the marginal cost of the stored pair and
  must not be used as a retention budget.
* Unbounded growth is prevented four ways at once: token budget per request,
  turn count per conversation, UTF-8 byte cap per turn and per conversation,
  and a cap on tracked conversations with least-recently-used eviction.
* Nothing in here may raise into the radio path. Every read and write degrades
  to "no memory" with one logged line.

State is not written to the message archive, the diagnostic log dump or the
backup ZIP: retained transcripts are conversation content, not diagnostics.
"""

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone

# Bump when the on-disk shape changes so an old file is ignored rather than
# half-parsed.
STORE_VERSION = 1

# Rough conversion used when the provider does not report usage. Char count is
# the safer of the common heuristics for prose; the module additionally caps by
# UTF-8 bytes, which needs no tokenizer at all.
CHARS_PER_TOKEN = 4.0

# Defaults. All overridable from the ``memory`` block in config.json.
DEFAULTS = {
    "enabled": False,
    "retention_days": 7,
    "max_context_tokens": 1200,
    "max_turns_per_sender": 20,
    "max_conversations": 50,
    "include_channels": False,
    "content_bytes_per_turn": 2000,
    "content_bytes_per_conversation": 16000,
    "output_reserve_tokens": 300,
    "framing_overhead_tokens": 60,
    "store_path": "data/conversation_memory.json",
    "max_store_bytes": 512000,
}


def _utcnow():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value):
    """Parse a stored timestamp. Returns None when unusable."""
    if not isinstance(value, str):
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _as_int(cfg, key, lo, hi):
    """Read an int from config, clamped. Never trusts the WebUI form."""
    try:
        value = int(cfg.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        return DEFAULTS[key]
    return max(lo, min(hi, value))


def principal_key(network, sender_id, is_direct, channel_index=None, cfg=None):
    """Return the memory key for this message, or None for "no memory".

    Returning None is the safe answer far more often than it looks. Callers that
    have no sender (named endpoints, the custom ``ai_prompt`` command, Telegram,
    the MCP pseudo-sender) get None and therefore get today's one-shot behaviour
    with no change at all.
    """
    cfg = cfg or {}
    if not sender_id or not isinstance(sender_id, str):
        return None
    network = (network or "").lower()

    if network == "meshtastic":
        # The library resolves fromId to the node-DB user id, normally "!"+8 hex.
        # "Unknown" is a real value the library emits for an unresolvable
        # broadcast source, and is not a principal.
        ident = sender_id.strip()
        if ident.lower() in ("unknown", "none", ""):
            return None
        if not ident.startswith("!") or len(ident) != 9:
            # A node id we do not recognise. Refuse to build a durable identity
            # out of a display string.
            return None
        if not is_direct and not cfg.get("include_channels", DEFAULTS["include_channels"]):
            return None
        scope = "dm" if is_direct else f"ch{channel_index}"
        return f"mt|{ident}|{scope}"

    if network == "meshcore":
        ident = sender_id.strip()
        # Only the key-prefix form is a principal. MeshCore also builds ids from
        # a normalised channel name (!mc-<slug>, !mc-mc-unknown, !mc-unknown),
        # and a name slug can alias another node or collide with a key prefix.
        if not ident.startswith("!mc-") or len(ident) != 12:
            return None
        if not is_direct and not cfg.get("include_channels", DEFAULTS["include_channels"]):
            return None
        scope = "dm" if is_direct else f"ch{channel_index}"
        return f"mc|{ident}|{scope}"

    # Telegram, MCP, web, or any future network: no durable principal, no memory.
    return None


def estimate_tokens(text):
    """Conservative token estimate for a string."""
    if not text:
        return 0
    return int(len(text) / CHARS_PER_TOKEN) + 1


class ConversationMemory:
    """Bounded, per-conversation turn store.

    All public methods are safe to call from the Meshtastic pubsub callback
    thread (one thread, inline routing) and from per-message MeshCore worker
    threads at the same time. The lock is held only for dict work and the JSON
    snapshot; provider HTTP and file IO are never under it, except the short
    atomic write itself, which is what keeps two writers from racing a replace.
    """

    def __init__(self, cfg=None, log=None, clock=time.monotonic):
        cfg = cfg or {}
        self.cfg = dict(DEFAULTS)
        self.cfg.update(cfg or {})
        self.cfg["retention_days"] = _as_int(self.cfg, "retention_days", 1, 365)
        self.cfg["max_context_tokens"] = _as_int(self.cfg, "max_context_tokens", 100, 32000)
        self.cfg["max_turns_per_sender"] = _as_int(self.cfg, "max_turns_per_sender", 2, 200)
        self.cfg["max_conversations"] = _as_int(self.cfg, "max_conversations", 1, 10000)
        self.cfg["content_bytes_per_turn"] = _as_int(self.cfg, "content_bytes_per_turn", 20, 20000)
        self.cfg["content_bytes_per_conversation"] = _as_int(
            self.cfg, "content_bytes_per_conversation", 500, 200000)
        self.cfg["output_reserve_tokens"] = _as_int(self.cfg, "output_reserve_tokens", 0, 4000)
        self.cfg["framing_overhead_tokens"] = _as_int(self.cfg, "framing_overhead_tokens", 0, 2000)
        self.cfg["max_store_bytes"] = _as_int(self.cfg, "max_store_bytes", 1024, 8000000)
        self.log = log or (lambda msg: print(msg))
        self._clock = clock
        self._lock = threading.RLock()
        # key -> {"turns": [...], "last_seen": iso, "bytes": int}
        self._store = {}
        self._usage = {}
        self._warned = set()
        self._dirty = False
        self._persist_available = None  # decided on first write
        self.load()

    # ------------------------------------------------------------------ config

    @property
    def enabled(self):
        return bool(self.cfg.get("enabled", False))

    @property
    def store_path(self):
        return self.cfg.get("store_path", DEFAULTS["store_path"])

    # -------------------------------------------------------------- persistence

    def load(self):
        """Load state. Any problem means an empty store plus one logged line.

        Entries are validated rather than trusted: a hand-edited or half-written
        file must not be able to smuggle an unbounded conversation back in.
        """
        path = self.store_path
        if not os.path.exists(path):
            return
        try:
            if os.path.getsize(path) > self.cfg["max_store_bytes"]:
                self._warn("store-too-big-load")
                self.log(f"⚠️ conversation memory: {path} exceeds "
                         f"{self.cfg['max_store_bytes']} bytes; ignoring it")
                return
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or data.get("version") != STORE_VERSION:
                self._warn("store-version")
                return
            conversations = data.get("conversations")
            if not isinstance(conversations, dict):
                return
            loaded = {}
            for key, entry in conversations.items():
                entry = self._sanitise_entry(key, entry)
                if entry:
                    loaded[key] = entry
            self._store = loaded
            usage = data.get("usage")
            if isinstance(usage, dict):
                self._usage = {k: v for k, v in usage.items() if isinstance(v, dict)}
            self._prune_locked(quiet=True)
            self._evict_locked()
        except Exception as exc:  # unreadable, corrupt, or mid-write
            self._warn("store-load")
            self.log(f"⚠️ conversation memory: could not load {path}: {exc}")

    def _sanitise_entry(self, key, entry):
        """Validate one stored conversation; None means drop it."""
        if not isinstance(key, str) or not isinstance(entry, dict):
            return None
        raw_turns = entry.get("turns")
        if not isinstance(raw_turns, list):
            return None
        turns = []
        total = 0
        per_turn = self.cfg["content_bytes_per_turn"]
        for turn in raw_turns[: self.cfg["max_turns_per_sender"] * 2]:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            content = turn.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str) or not content:
                continue
            data = content.encode("utf-8")
            if len(data) > per_turn:
                content = data[:per_turn].decode("utf-8", "ignore")
                data = content.encode("utf-8")
            if total + len(data) > self.cfg["content_bytes_per_conversation"]:
                break
            total += len(data)
            turns.append({"role": role, "content": content, "ts": turn.get("ts") or _iso()})
        if not turns:
            return None
        return {"turns": turns, "last_seen": entry.get("last_seen") or _iso(), "bytes": total}

    def _persist_possible(self):
        """Can we durably write here? Decided once, and re-checked per write."""
        path = self.store_path
        directory = os.path.dirname(path) or "."
        if not os.path.isdir(directory):
            self._warn("store-dir-missing")
            self.log(f"⚠️ conversation memory: {directory} does not exist; memory will not "
                     f"survive a restart. For Docker, mount the directory that holds "
                     f"{path} (see docker-compose.yml).")
            return False
        return os.access(directory, os.W_OK)

    def flush(self, force=False):
        """Atomically write the current snapshot. Never raises."""
        with self._lock:
            if not self._dirty and not force:
                return True
            if not self._persist_possible():
                return False
            snapshot = {
                "version": STORE_VERSION,
                "saved_at": _iso(),
                "conversations": self._store,
                "usage": self._usage,
            }
            try:
                directory = os.path.dirname(self.store_path) or "."
                fd, tmp_path = tempfile.mkstemp(
                    prefix=os.path.basename(self.store_path) + ".", suffix=".tmp", dir=directory)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(snapshot, handle, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self.store_path)
                self._dirty = False
                return True
            except Exception as exc:
                self._warn("store-write")
                self.log(f"⚠️ conversation memory: could not write {self.store_path}: {exc}")
                try:
                    os.remove(tmp_path)
                except (OSError, UnboundLocalError):
                    pass
                return False

    # ------------------------------------------------------------------ turns

    def _trim_turn(self, text):
        limit = self.cfg["content_bytes_per_turn"]
        data = (text or "").encode("utf-8")
        if len(data) <= limit:
            return text
        return data[:limit].decode("utf-8", "ignore")

    def record_turn(self, key, user_text, assistant_text, usage=None):
        """Store one exchange. Returns True when stored."""
        if not key or not self.enabled:
            return False
        user_text = self._trim_turn(user_text)
        assistant_text = self._trim_turn(assistant_text)
        if not user_text or not assistant_text:
            # A failed provider call must not poison later turns.
            return False
        added = len(user_text.encode("utf-8")) + len(assistant_text.encode("utf-8"))
        with self._lock:
            entry = self._store.get(key) or {"turns": [], "last_seen": _iso(), "bytes": 0}
            now = _iso()
            turn_u = {"role": "user", "content": user_text, "ts": now}
            turn_a = {"role": "assistant", "content": assistant_text, "ts": now}
            entry["turns"].extend([turn_u, turn_a])
            entry["last_seen"] = now
            entry["bytes"] = entry.get("bytes", 0) + added
            self._enforce_caps_locked(entry)
            self._store[key] = entry
            if usage:
                self._usage[key] = {
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                    "total_tokens": int(usage.get("total_tokens") or 0),
                    "source": usage.get("source", "unknown"),
                    "at": now,
                }
            self._evict_locked()
            self._dirty = True
        self.flush()
        return True

    def _enforce_caps_locked(self, entry):
        max_turns = self.cfg["max_turns_per_sender"]
        max_bytes = self.cfg["content_bytes_per_conversation"]
        turns = entry["turns"]
        # Newest-first: drop from the front, which is the oldest turn.
        while len(turns) > max_turns * 2:
            dropped = turns.pop(0)
            entry["bytes"] = max(0, entry.get("bytes", 0) - len(str(dropped.get("content", "")).encode("utf-8")))
        while entry.get("bytes", 0) > max_bytes and len(turns) > 2:
            dropped = turns.pop(0)
            entry["bytes"] = max(0, entry.get("bytes", 0) - len(str(dropped.get("content", "")).encode("utf-8")))
        entry["turns"] = turns

    def _evict_locked(self):
        limit = self.cfg["max_conversations"]
        if len(self._store) <= limit:
            return
        ordered = sorted(self._store.items(), key=lambda kv: kv[1].get("last_seen", ""))
        for key, _entry in ordered[: len(self._store) - limit]:
            self._store.pop(key, None)
            self._usage.pop(key, None)
        self._warn("store-evict")

    def _prune_locked(self, quiet=False):
        """Drop conversations past retention. Returns the number dropped."""
        days = self.cfg["retention_days"]
        cutoff = _utcnow().timestamp() - days * 86400
        dropped = []
        for key, entry in list(self._store.items()):
            stamps = [_parse_iso(t.get("ts")) for t in entry.get("turns", [])]
            stamps = [s for s in stamps if s]
            last_seen = _parse_iso(entry.get("last_seen"))
            newest = max([s.timestamp() for s in stamps] +
                         ([last_seen.timestamp()] if last_seen else [0]))
            if newest < cutoff:
                dropped.append(key)
        for key in dropped:
            self._store.pop(key, None)
            self._usage.pop(key, None)
        if dropped:
            self._dirty = True
            if not quiet:
                self.log(f"conversation memory: expired {len(dropped)} conversation(s) older than "
                         f"{days} day(s)")
        return len(dropped)

    def prune(self):
        """Public entry for the idle/startup sweep."""
        with self._lock:
            dropped = self._prune_locked()
        if dropped:
            self.flush()
        return dropped

    def messages_for(self, key, current_prompt, system_prompt=None):
        """Return retained turns that fit the request budget, oldest first.

        The budget covers framing + system + retained turns + the prompt that is
        about to be sent + the output reserve, because the thing we must not
        blow past is the request we are building right now, not the history in
        the abstract. Returns a plain list of ``{"role","content"}`` dicts.
        """
        if not key or not self.enabled:
            return []
        budget = (self.cfg["max_context_tokens"]
                  - self.cfg["output_reserve_tokens"]
                  - self.cfg["framing_overhead_tokens"]
                  - estimate_tokens(current_prompt)
                  - estimate_tokens(system_prompt))
        if budget <= 0:
            return []
        with self._lock:
            entry = self._store.get(key)
            turns = list(entry.get("turns", [])) if entry else []
        replay = [{"role": t["role"], "content": t["content"]}
                  for t in turns if t.get("role") in ("user", "assistant") and t.get("content")]
        cost = sum(estimate_tokens(t["content"]) for t in replay)
        while replay and cost > budget:
            dropped = replay.pop(0)
            if replay and replay[0]["role"] == "assistant":
                # Do not start a conversation on an assistant turn with no
                # question in front of it; several providers reject that.
                dropped2 = replay.pop(0)
                cost -= estimate_tokens(dropped["content"]) + estimate_tokens(dropped2["content"])
            else:
                cost -= estimate_tokens(dropped["content"])
        return replay

    def forget(self, key):
        """Remove one conversation. Returns True when something was removed."""
        with self._lock:
            existed = self._store.pop(key, None) is not None
            self._usage.pop(key, None)
            if existed:
                self._dirty = True
        if existed:
            self.flush(force=True)
        return existed

    def forget_sender(self, sender_id):
        """Remove every conversation belonging to one sender id.

        Used by the user-facing forget command: a sender is entitled to clear
        their own history across scopes without knowing the internal key shape.
        Returns the number of conversations removed.
        """
        if not sender_id or not isinstance(sender_id, str):
            return 0
        needle = f"|{sender_id.strip()}|"
        with self._lock:
            keys = [k for k in self._store if needle in k]
            for key in keys:
                self._store.pop(key, None)
                self._usage.pop(key, None)
            if keys:
                self._dirty = True
        if keys:
            self.flush(force=True)
        return len(keys)

    def purge(self):
        """Remove every conversation (operator action, e.g. feature disabled)."""
        with self._lock:
            count = len(self._store)
            self._store = {}
            self._usage = {}
            self._dirty = True
        self.flush(force=True)
        return count

    def stats(self):
        with self._lock:
            return {
                "enabled": self.enabled,
                "conversations": len(self._store),
                "turns": sum(len(e.get("turns", [])) for e in self._store.values()),
                "bytes": sum(int(e.get("bytes", 0)) for e in self._store.values()),
                "retention_days": self.cfg["retention_days"],
                "max_context_tokens": self.cfg["max_context_tokens"],
                "store_path": self.store_path,
                "last_usage": dict(self._usage),
            }

    def record_usage(self, key, usage):
        """Store provider-reported usage as telemetry, not as a budget."""
        if not key or not usage:
            return
        with self._lock:
            self._usage[key] = {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
                "source": usage.get("source", "provider"),
                "at": _iso(),
            }
            self._dirty = True

    def _warn(self, tag):
        """Log a given class of problem once per process, not per message."""
        if tag in self._warned:
            return
        self._warned.add(tag)
