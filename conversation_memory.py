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
import re
import tempfile
import threading
import time
from datetime import datetime, timezone

# Bump when the on-disk shape changes so an old file is ignored rather than
# half-parsed. v2 added the per-conversation "seq" recency counter.
STORE_VERSION = 2

# Rough conversion used when the provider does not report usage. Char count is
# the safer of the common heuristics for prose; the module additionally caps by
# UTF-8 bytes, which needs no tokenizer at all.
CHARS_PER_TOKEN = 4.0

# Accepted principal shapes. Anything else gets no memory.
#   Meshtastic: "!" + exactly eight hex digits (the node-DB user id form).
#   MeshCore:   "!mc-" + exactly eight hex characters, i.e. the pubkey-prefix
#               form built by meshcore_core._sender_id(). A display-name slug
#               that happens to be eight characters long is rejected by the hex
#               requirement; longer slugs are rejected by the length.
_MESH_NODE_ID_RE = re.compile(r"^![0-9a-fA-F]{8}$")
_MC_KEY_ID_RE = re.compile(r"^!mc-[0-9a-fA-F]{8}$")

# What one generation-guard entry is counted as, by both the byte budget and the
# absolute ceiling: 64 bytes of slack plus 2 bytes per character of the key. This
# is an accounting unit, not a reading of the interpreter's structures. Filling
# 5,000 guards through the production paths (principal_key, invalidate_sender, the
# real monotonic clock) and sizing the structures they occupy measured 121.5 bytes
# per Meshtastic guard and 124.5 per MeshCore guard, against 94.0 and 100.0
# accounted, on CPython 3.13.18 and 3.14.9 alike: the table really occupies about
# 1.3x what the budget says. The generation counters add nothing on their own,
# because a small generation value is one shared cached int object; distinct
# timestamps do cost, 24 bytes each.
#
# The direction of that error matters for how the cap is read. An entry counted
# cheaply is kept longer, so the budget errs towards holding privacy guards, not
# towards protecting memory. ``gen_guard_bytes`` times
# ``_GEN_GUARD_CEILING_FACTOR`` is a ceiling on this estimate, not on resident
# bytes: the default budget puts the ceiling at 32 KB of accounted bytes, which is
# nearer 45 KB resident. Raising the budget raises the estimate and the ceiling
# together, and the estimate is what the sweeps compare against.
_GEN_ENTRY_BASE_BYTES = 64

# Stand-in age for a guard entry with no recorded timestamp: newer than anything
# the clock can report, so the unknown-age entry is protected rather than offered
# up first. Comparison only, never stored or printed.
_GEN_STAMP_UNKNOWN = float("inf")

# How far past gen_guard_bytes the guard table may sit before the cap stops
# respecting the protection window. Sized as a multiple of the configured budget
# so raising the budget raises the ceiling with it.
_GEN_GUARD_CEILING_FACTOR = 2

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
    # A /forget has to keep a small marker so a provider answer that was already
    # in flight is still refused after the conversation is gone. Those markers are
    # bounded: they expire after gen_guard_seconds, and the whole table is
    # capped at gen_guard_bytes, so a stream of /forget from senders who never had
    # a conversation cannot grow process memory without limit. A guard younger
    # than gen_protect_seconds is the one still refusing an answer that is on its
    # way: those are only evicted once everything older has gone and the table has
    # reached twice gen_guard_bytes, so a flood of /forget cannot buy back room by
    # dropping the marker that is currently keeping somebody's withdrawn answer out.
    "gen_guard_seconds": 300,
    "gen_protect_seconds": 120,
    "gen_guard_bytes": 16384,
}


# Both switches are read strictly. bool("false") is True in Python, so an operator
# who hand-edits "false" into config.json means off, and a truthy read would remember
# conversations they refused. A value that is not a real bool falls back to the
# documented default and is reported once per bad spelling: these keys are consulted
# for every message that reaches the AI path, so an unbounded warning turns one typo
# into a line of log per radio message and buries the rest of the log.
_WARNED_BOOLS = set()
_WARNED_BOOL_LIMIT = 8
_WARNED_BOOL_LOCK = threading.Lock()


def _bool(cfg, name):
    """memory.<name> as a real boolean, or the documented default."""
    default = DEFAULTS[name]
    value = cfg.get(name, default)
    if isinstance(value, bool):
        return value
    key = (name, repr(value))
    with _WARNED_BOOL_LOCK:
        warn = key not in _WARNED_BOOLS and len(_WARNED_BOOLS) < _WARNED_BOOL_LIMIT
        if warn:
            _WARNED_BOOLS.add(key)
    if warn:
        print(f"⚠️ memory.{name} must be true or false; using {str(default).lower()}.")
    return default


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
    except (TypeError, ValueError, OverflowError):
        # Covers None, lists, dicts and float("inf"); a bad opt-in value must
        # never be able to stop the bot, so it falls back to the default.
        return DEFAULTS[key]
    return max(lo, min(hi, value))


def principal_key(network, sender_id, is_direct, channel_index=None, cfg=None, verified=False):
    """Return the memory key for this message, or None for "no memory".

    Returning None is the safe answer far more often than it looks. Callers that
    have no sender (named endpoints, the custom ``ai_prompt`` command, Telegram,
    the MCP pseudo-sender) get None and therefore get today's one-shot behaviour
    with no change at all.

    ``verified`` says whether the radio layer vouches for ``sender_id`` as a
    cryptographically-derived peer identity rather than a display string.
    MeshCore channel broadcasts are shared-key with no per-sender crypto id, so
    their sender id is parsed out of the message text and is never verified.
    """
    cfg = cfg or {}
    if not sender_id or not isinstance(sender_id, str):
        return None
    network = (network or "").lower()
    if not is_direct and not _bool(cfg, "include_channels"):
        return None
    if not isinstance(channel_index, int) or isinstance(channel_index, bool):
        # A channel index that is not an integer is a routing bug, not a scope.
        channel_index = None

    if network == "meshtastic":
        # The library resolves fromId to the node-DB user id, normally "!" plus
        # eight hex digits. "Unknown" is a real value the library emits for an
        # unresolvable broadcast source, and is not a principal. Anything that
        # is not that exact shape is a display string, not an identity.
        ident = sender_id.strip()
        if not _MESH_NODE_ID_RE.match(ident):
            return None
        scope = "dm" if is_direct else f"ch{channel_index}"
        return f"mt|{ident}|{scope}"

    if network == "meshcore":
        ident = sender_id.strip()
        # Only the key-prefix form is a candidate principal: meshcore_core builds
        # "!mc-" plus the first eight hex characters of a contact's pubkey prefix.
        # Channel broadcasts usually carry no pubkey at all, so the same function
        # falls back to "!mc-" plus a normalised display-name slug, and a slug can
        # alias a real key prefix. The eight-character truncation also means two
        # contacts can share an id, so this is recorded as unverified.
        if not _MC_KEY_ID_RE.match(ident):
            return None
        if not verified and not is_direct:
            # Name-derived id on a shared-key channel: not an authenticated
            # principal, so no durable memory.
            return None
        scope = "dm" if is_direct else f"ch{channel_index}"
        return f"mc|{ident}|{scope}"

    # Telegram, MCP, web, or any future network: no durable principal, no memory.
    return None


def split_key(key):
    """Split a memory key into (network, principal, scope). None when malformed."""
    if not isinstance(key, str):
        return None
    parts = key.split("|")
    if len(parts) != 3 or not all(parts):
        return None
    if parts[0] not in ("mt", "mc"):
        return None
    return parts[0], parts[1], parts[2]


def principal_matches(key, network, principal):
    """True when ``key`` belongs to exactly this network+principal.

    Structured comparison, deliberately not a substring test: a sender id that
    happens to be a prefix of another id, or a channel index that looks like
    part of an id, must not widen the match.
    """
    parts = split_key(key)
    if not parts:
        return False
    return parts[0] == network and parts[1] == principal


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
        # The guard window only has to outlive one provider round trip. A radio DM
        # can arrive from a spoofed id, so both the window and the count are
        # clamped: the cost of an attacker spamming /forget stays bounded.
        self.cfg["gen_guard_seconds"] = _as_int(self.cfg, "gen_guard_seconds", 5, 3600)
        self.cfg["gen_protect_seconds"] = _as_int(self.cfg, "gen_protect_seconds", 1, 3600)
        self.cfg["gen_guard_bytes"] = _as_int(self.cfg, "gen_guard_bytes", 256, 16 * 1024 * 1024)
        self.log = log or (lambda msg: print(msg))
        if self.cfg["gen_protect_seconds"] >= self.cfg["gen_guard_seconds"]:
            # A protection window that outlives the expiry window is not a
            # protection window; it is the expiry window under another name, and
            # the cap would then never be able to evict anything. Say so: an
            # operator who raised gen_protect_seconds to cover a slow provider and
            # gets it clamped back down has to learn that from the log, or the
            # startup warning about provider timeouts sends them to a setting that
            # cannot do the job on its own.
            clamped = self.cfg["gen_protect_seconds"]
            self.cfg["gen_protect_seconds"] = max(1, self.cfg["gen_guard_seconds"] - 1)
            self.log(f"conversation memory: gen_protect_seconds={clamped} is not below "
                     f"gen_guard_seconds={self.cfg['gen_guard_seconds']}, so protection is "
                     f"{self.cfg['gen_protect_seconds']}s; raise gen_guard_seconds to widen "
                     f"the window as well.")
        self._clock = clock
        self._lock = threading.RLock()
        # key -> {"turns": [...], "last_seen": iso, "bytes": int}
        self._store = {}
        self._usage = {}
        # key -> monotonic stamp of the last generation bump, used only to expire
        # guards for conversations that no longer exist.
        self._gen_ts = {}
        self._warned = set()
        self._dirty = False
        self._persist_available = None  # decided on first write
        # Bumped when a conversation is deleted. A request that began before the
        # delete carries the old generation and its late write is discarded, so
        # "/forget" cannot be silently undone by an in-flight provider response.
        self._gen = {}
        # key -> [requests open, monotonic stamp of the newest one]. A provider
        # call that is still running is the one case where a guard cannot simply
        # be dropped to free memory: the answer it is refusing has not arrived
        # yet. Counting real open requests rather than protecting by age also
        # bounds this table by concurrency, so a stream of /forget from spoofed
        # ids cannot inflate it, because a /forget does not open a request.
        self._inflight = {}
        # Monotonic counter used for exact least-recently-used ordering; ISO
        # timestamps are only second-resolution and cannot order same-second use.
        self._seq = 0
        self.load()

    # ------------------------------------------------------------------ config

    @property
    def enabled(self):
        return _bool(self.cfg, "enabled")

    @property
    def store_path(self):
        path = self.cfg.get("store_path", DEFAULTS["store_path"])
        if not isinstance(path, str) or not path.strip():
            # A non-string store_path (a JSON array, for example) is a config
            # mistake, not a crash: fall back to the default location.
            return DEFAULTS["store_path"]
        return path.strip()

    # -------------------------------------------------------------- persistence

    def load(self):
        """Load state. Any problem means an empty store plus one logged line.

        Entries are validated rather than trusted: a hand-edited or half-written
        file must not be able to smuggle an unbounded conversation back in.
        """
        with self._lock:
            self._load_locked()

    def _load_locked(self):
        # Separated from load() so the locking lives in one place: construction
        # calls this directly, and a later caller going through load() gets the
        # same lock the rest of the public API uses.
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
            self._sweep_gens_locked()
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
        # Rebuild whole exchanges only. A store written by an older build, or
        # hand-edited, may hold an assistant turn with no question in front of it
        # or an orphan at the end; replaying that gets the request rejected by
        # several providers.
        turns = []
        total = 0
        per_turn = self.cfg["content_bytes_per_turn"]
        it = iter(raw_turns)
        for turn in it:
            if not isinstance(turn, dict) or turn.get("role") != "user":
                continue
            pair = [turn]
            nxt = next(it, None)
            if isinstance(nxt, dict) and nxt.get("role") == "assistant":
                pair.append(nxt)
            else:
                continue  # user turn with no answer: drop it
            kept = []
            for t in pair:
                content = t.get("content")
                if not isinstance(content, str) or not content:
                    kept = None
                    break
                data = content.encode("utf-8")
                if len(data) > per_turn:
                    content = data[:per_turn].decode("utf-8", "ignore")
                kept.append({"role": t["role"], "content": content, "ts": t.get("ts") or _iso()})
            if not kept:
                continue
            cost = sum(len(t["content"].encode("utf-8")) for t in kept)
            if total + cost > self.cfg["content_bytes_per_conversation"]:
                break
            total += cost
            turns.extend(kept)
            if len(turns) >= self.cfg["max_turns_per_sender"] * 2:
                break
        if not turns:
            return None
        if not split_key(key):
            return None
        if _parse_iso(entry.get("last_seen")) is None:
            # A hand-edited or wrong-type timestamp must not reach the sort in
            # eviction, which runs after the candidate store is installed.
            entry["last_seen"] = _iso()
        return {"turns": turns, "last_seen": entry["last_seen"], "bytes": total, "seq": 0}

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
            # Telemetry belongs to a conversation that still exists. Keeping
            # usage for conversations that were evicted or forgotten lets an
            # unbounded side table grow outside max_conversations.
            self._usage = {k: v for k, v in self._usage.items() if k in self._store}
            snapshot = {
                "version": STORE_VERSION,
                "saved_at": _iso(),
                "conversations": self._store,
                "usage": self._usage,
            }
            # A write that a later start refuses to load is worse than a write
            # that did not happen: the process would keep growing in memory and
            # lose everything on restart. Trim the oldest conversations until the
            # serialized form fits, then give up loudly rather than silently
            # writing an unloadable file.
            limit = self.cfg["max_store_bytes"]
            while len(self._store) > 1 and len(self._serialised(snapshot)) > limit:
                self._evict_locked(force_one=True)
                snapshot["conversations"] = self._store
                self._usage = {k: v for k, v in self._usage.items() if k in self._store}
                snapshot["usage"] = self._usage
                self._dirty = True
            # Eviction above can leave guards for conversations that no longer
            # exist; sweeping here keeps the bound enforced by traffic rather than
            # only by the idle sweep, which may be an hour away.
            self._sweep_gens_locked()
            size = len(self._serialised(snapshot))
            if size > limit:
                self._warn("store-too-big-write")
                self.log(f"\u26a0\ufe0f conversation memory: refusing to write {self.store_path}: "
                         f"{size} bytes exceeds max_store_bytes={limit}; "
                         f"memory stays in-process this run")
                return False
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

    @staticmethod
    def _serialised(snapshot):
        # Measured exactly as flush writes it, so the max_store_bytes decision
        # is made on the byte count that will actually land on disk.
        return json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")

    # ------------------------------------------------------------------ turns

    def _trim_turn(self, text):
        limit = self.cfg["content_bytes_per_turn"]
        data = (text or "").encode("utf-8")
        if len(data) <= limit:
            return text
        return data[:limit].decode("utf-8", "ignore")

    def record_turn(self, key, user_text, assistant_text, usage=None, expect_gen=None):
        """Store one exchange. Returns True when stored.

        ``expect_gen`` is the generation the caller read when it built its
        request. If the conversation was forgotten (or the feature reset) in the
        meantime, the generation has moved and this late write is dropped instead
        of resurrecting deleted history.
        """
        if not key or not self.enabled:
            return False
        user_text = self._trim_turn(user_text)
        assistant_text = self._trim_turn(assistant_text)
        if not user_text or not assistant_text:
            # A failed provider call must not poison later turns.
            return False
        added = len(user_text.encode("utf-8")) + len(assistant_text.encode("utf-8"))
        with self._lock:
            if expect_gen is not None and self._gen.get(key, 0) != expect_gen:
                self._warn("stale-write")
                return False
            if self._expired(key):
                # Past retention. messages_for() already refuses to replay this
                # conversation, so appending to it here would resurrect the
                # expired exchange on the request after this one. Drop it and let
                # the new exchange start the conversation again.
                self._store.pop(key, None)
                self._usage.pop(key, None)
            entry = self._store.get(key) or {
                "turns": [], "last_seen": _iso(), "bytes": 0, "seq": 0}
            prior = (list(entry["turns"]), entry.get("bytes", 0))
            now = _iso()
            self._seq += 1
            entry["seq"] = self._seq
            turn_u = {"role": "user", "content": user_text, "ts": now}
            turn_a = {"role": "assistant", "content": assistant_text, "ts": now}
            entry["turns"].extend([turn_u, turn_a])
            entry["last_seen"] = now
            entry["bytes"] = entry.get("bytes", 0) + added
            self._enforce_caps_locked(entry)
            if not entry["turns"]:
                # The newest exchange on its own is larger than the whole
                # conversation budget. Storing none of it is right, but two side
                # effects are not: the trim must not destroy the turns that were
                # already there, and an entry with no turns must not be inserted,
                # because it would hold a max_conversations slot that nothing can
                # ever replay.
                self._warn("oversized-exchange")
                entry["turns"], entry["bytes"] = prior
                if prior[0]:
                    self._store[key] = entry
                    self._dirty = True
                return False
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
        """Trim to whole exchanges and recompute the byte total.

        Trimming works in user/assistant pairs so an assistant answer can never
        be left without the question that produced it, and it is allowed to drop
        the *newest* pair when that pair alone exceeds the conversation cap.
        Recomputing the total from the surviving turns keeps the recorded size
        honest instead of drifting with subtraction.
        """
        max_pairs = self.cfg["max_turns_per_sender"]
        max_bytes = self.cfg["content_bytes_per_conversation"]
        turns = entry["turns"]
        pairs = []
        i = 0
        while i + 1 < len(turns):
            if turns[i].get("role") == "user" and turns[i + 1].get("role") == "assistant":
                pairs.append([turns[i], turns[i + 1]])
            i += 2
        if len(turns) % 2 == 1 and turns[-1].get("role") == "user":
            pairs.append([turns[-1]])  # question not yet answered
        while len(pairs) > max_pairs:
            pairs.pop(0)
        total = sum(len(str(t.get("content", "")).encode("utf-8")) for pair in pairs for t in pair)
        # Trim from the oldest end, but be willing to end up empty when the
        # newest exchange alone is larger than the whole conversation budget.
        while pairs and total > max_bytes:
            total -= sum(len(str(t.get("content", "")).encode("utf-8")) for t in pairs.pop(0))
        kept = [t for pair in pairs for t in pair]
        entry["turns"] = kept
        entry["bytes"] = sum(len(str(t.get("content", "")).encode("utf-8")) for t in kept)

    def _evict_locked(self, force_one=False):
        """Drop least-recently-used conversations.

        ``force_one`` drops one conversation even when max_conversations is not
        the binding limit, which is what lets a write trim itself down to fit
        max_store_bytes instead of looping forever on a limit nothing removes.
        """
        limit = self.cfg["max_conversations"]
        excess = len(self._store) - limit
        if excess <= 0:
            if not force_one or len(self._store) < 2:
                return
            excess = 1
        ordered = sorted(self._store.items(),
                         key=lambda kv: (int(kv[1].get("seq") or 0),
                                         str(kv[1].get("last_seen") or "")))
        for key, _entry in ordered[: excess]:
            self._store.pop(key, None)
            self._usage.pop(key, None)
            self._bump_gen(key)
        self._sweep_gens_locked()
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
            self._bump_gen(key)
        self._sweep_gens_locked()
        if dropped:
            self._dirty = True
            if not quiet:
                self.log(f"conversation memory: expired {len(dropped)} conversation(s) older than "
                         f"{days} day(s)")
        return len(dropped)

    def prune(self):
        """Public entry for the idle/startup sweep. Persisted, not just in-memory."""
        with self._lock:
            dropped = self._prune_locked()
        if dropped:
            self.flush(force=True)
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
        if self._expired(key):
            # A sweep runs hourly, so an expired conversation can otherwise be
            # replayed for up to an hour after its deadline, and each replay
            # refreshes last_seen so the sweep never expires it.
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
            if entry:
                # Reading counts as use for least-recently-used eviction; without
                # this a busy conversation with no completed answer can be evicted
                # by quieter ones.
                self._seq += 1
                entry["seq"] = self._seq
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

    @staticmethod
    def _guard_cost(key):
        """What one guard entry is counted as by both the budget and the cap."""
        return _GEN_ENTRY_BASE_BYTES + 2 * len(key)

    def _guard_bytes(self):
        """Footprint of the guard table, counted the way the cap counts it."""
        return sum(self._guard_cost(key) for key in self._gen)

    def _bump_gen(self, key):
        """Raise one conversation's generation and mark when it happened.

        Callers use this instead of touching ``_gen`` directly so that every bump
        carries a timestamp: a generation for a conversation that still exists is
        free to live forever (the conversation itself is bounded by
        max_conversations), but a generation left behind for a conversation that
        is gone is only needed long enough to refuse one late provider answer.
        """
        self._gen[key] = self._gen.get(key, 0) + 1
        self._gen_ts[key] = self._clock()

    def _sweep_gens_locked(self):
        """Expire generation guards that can no longer protect anything.

        A guard matters while an in-flight request from that conversation may
        still land. Once the window has passed, a surviving entry only records
        that somebody once said /forget: a few dozen bytes and nothing else. Left
        alone, a public install would accumulate one entry per distinct sender who
        ever typed the command, and radio sender ids are spoofable, so the table
        has to expire and be capped.

        Two clocks matter. ``gen_guard_seconds`` is when a guard is simply
        pointless: nothing can still be in flight, so the entry is dropped.
        ``gen_protect_seconds`` is when a guard is still load-bearing: a provider
        that is slow but within its timeout can answer inside that span, and a
        forgotten exchange must not come back. The cap may only evict guards that
        have passed the protection horizon; dropping a guard inside it is what
        re-admits the reply the user had just withdrawn. Inside the window the byte
        budget is therefore a target rather than a hard wall, with the absolute
        ceiling in ``_GEN_GUARD_CEILING_FACTOR`` as the memory backstop.

        Neither horizon is what protects a request that is open *now*. While
        begin_request() holds a count for a conversation its guard is exempt from
        every part of this sweep, because the oldest guard in the table is exactly
        the one whose provider call is still running, and a flood that arrives
        after the user's /forget would evict it first.
        """
        now = self._clock()
        horizon = now - self.cfg["gen_guard_seconds"]
        protect = now - self.cfg["gen_protect_seconds"]
        for key in list(self._gen):
            if key in self._store:
                continue
            # Age comes from _guard_stamp, so an entry with no recorded stamp is
            # never read as expired.
            if self._guard_stamp(key) <= horizon:
                self._gen.pop(key, None)
                self._gen_ts.pop(key, None)
        # A flood of /forget from ids that never had a conversation cannot grow
        # this table without limit, which matters because radio sender ids are
        # spoofable. What the cap is allowed to drop is ordered by how much the
        # entry is still worth: expired guards first, then the oldest guards that
        # have already run out of protection. Guards raised inside the protection
        # window are not offered up to buy headroom, and that ordering is not a
        # nicety: a /forget deletes its own conversation, which turns its guard into
        # an orphan, so a cap that trimmed orphans purely by age let a stranger
        # flood in the same instant evict exactly the marker that was refusing that
        # user's in-flight answer.
        # A request thread that died without closing its request would pin a
        # guard forever, so an in-flight count older than the window in which
        # anything can still be in flight stops counting.
        stale = [k for k, v in self._inflight.items() if v[1] <= horizon]
        for key in stale:
            self._inflight.pop(key, None)
        budget = self.cfg["gen_guard_bytes"]
        spent = self._guard_bytes()
        if spent <= budget:
            return
        # A guard whose provider call is still open is not a candidate at any
        # price: it is the thing refusing an answer that is on its way right now.
        # Age ordering cannot cover for that, because the request that is still
        # open belongs to the oldest guard in the table, which is the first one a
        # flood after the /forget would take.
        busy = {k for k, v in self._inflight.items() if v[0] > 0}
        orphans = [k for k in self._gen if k not in self._store and k not in busy]
        stamp = self._guard_stamp
        cost = self._guard_cost
        expired = sorted((k for k in orphans if stamp(k) <= horizon), key=stamp)
        past_due = sorted((k for k in orphans if horizon < stamp(k) <= protect), key=stamp)
        fresh = sorted((k for k in orphans if stamp(k) > protect), key=stamp)
        # The two groups are ordered by what the entries are still worth, not by
        # how much room they would free: the whole rationale is in the docstring.
        for key in expired + past_due:
            if spent <= budget:
                return
            self._gen.pop(key, None)
            self._gen_ts.pop(key, None)
            spent -= cost(key)
        # Backstop. A sustained flood inside the protection window can leave the
        # table over budget until entries age out, so there is an absolute ceiling
        # past which even protected guards are dropped, oldest first. That is a
        # memory guarantee bought by weakening the privacy guarantee, so it sits as
        # far out as it can: an attacker reaching it has already flooded the radio
        # with more /forget traffic than the budget is sized for.
        ceiling = budget * _GEN_GUARD_CEILING_FACTOR
        if spent <= ceiling:
            return
        # Reclaiming down to the budget in one go would take the whole protected
        # set with it, including the guard raised a moment ago. Release the oldest
        # protected guards, and no more than it takes to get back under the ceiling:
        # the newest entries are the ones with a provider round trip actually open.
        # Stop as soon as the table fits, counting each entry as the budget
        # counts it. Estimating the number of victims from a fixed entry cost
        # over-evicts whenever the real entry is dearer than the estimate, and
        # every entry released here is a privacy guarantee given away.
        by_age = sorted(fresh, key=stamp)
        for key in by_age[:-1]:
            if spent <= ceiling:
                return
            self._gen.pop(key, None)
            self._gen_ts.pop(key, None)
            spent -= cost(key)

    def _guard_stamp(self, key):
        """Age source for one guard entry, with unknown age read as newest.

        An entry with no recorded stamp predates this accounting (or came from a
        store written before it existed). Its age is unknown, so it is treated as
        protected rather than assumed ancient: a missing stamp sorted at 0 would
        place a brand new guard at the front of the eviction order on any host
        whose monotonic clock starts high. The sentinel is a comparison value only;
        it never enters a stored payload or a log line, and it must not start doing
        either, because it is not a number a store format should have to carry.
        """
        return self._gen_ts.get(key, _GEN_STAMP_UNKNOWN)

    def generation(self, key):
        """Current generation of a conversation, for a later record_turn call."""
        with self._lock:
            return self._gen.get(key, 0)

    def begin_request(self, key):
        """Mark that a provider call for this conversation is open.

        Call it where the generation is read, and close it with end_request() in
        a finally block. While a count is open the guard for that conversation is
        exempt from the memory cap, which is what makes the /forget refusal
        independent of how much /forget traffic somebody else generated since.
        """
        if not key:
            return
        with self._lock:
            entry = self._inflight.get(key) or [0, self._clock()]
            entry[0] += 1
            entry[1] = self._clock()
            self._inflight[key] = entry

    def end_request(self, key):
        """Close one open provider call for this conversation."""
        if not key:
            return
        with self._lock:
            entry = self._inflight.get(key)
            if not entry:
                return
            entry[0] -= 1
            if entry[0] <= 0:
                self._inflight.pop(key, None)

    def inflight_count(self):
        """Open requests, for stats and for tests that pin the bound."""
        with self._lock:
            return sum(v[0] for v in self._inflight.values())

    def _expired(self, key):
        """True when this conversation is past retention and should not replay."""
        days = self.cfg["retention_days"]
        cutoff = _utcnow().timestamp() - days * 86400
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return False
            stamps = [_parse_iso(t.get("ts")) for t in entry.get("turns", [])]
            stamps = [s for s in stamps if s]
            last_seen = _parse_iso(entry.get("last_seen"))
            newest = max([s.timestamp() for s in stamps] +
                         ([last_seen.timestamp()] if last_seen else [0]))
            return newest < cutoff

    def forget(self, key):
        """Remove one conversation. Returns True when something was removed."""
        with self._lock:
            existed = self._store.pop(key, None) is not None
            self._usage.pop(key, None)
            self._bump_gen(key)
            self._sweep_gens_locked()
            if existed:
                self._dirty = True
        if existed:
            self.flush(force=True)
        return existed

    def forget_sender(self, network, sender_id, scopes=("dm",)):
        """Remove conversations belonging to one network + sender id.

        Used by the user-facing forget command: a sender is entitled to clear
        their own history without knowing the internal key shape. Matching is
        structured rather than a substring test, so an id that is a prefix of
        another id, or a channel index that looks like part of an id, cannot
        widen the match. ``scopes`` limits the delete to the caller's own
        conversation scope: a DM forget must not clear another person's channel
        history in a scope the requester does not belong to.
        Returns the number of conversations removed.
        """
        if not sender_id or not isinstance(sender_id, str):
            return 0
        # Accept either the store prefix or the radio name, so a caller cannot
        # quietly match nothing by passing the other spelling.
        network = {"mt": "mt", "mc": "mc",
                   "meshtastic": "mt", "meshcore": "mc"}.get((network or "").lower())
        if not network or not scopes:
            return 0
        principal = sender_id.strip()
        with self._lock:
            keys = [k for k in self._store
                    if principal_matches(k, network, principal)
                    and (split_key(k) or ("", "", ""))[2] in scopes]
            for key in keys:
                self._store.pop(key, None)
                self._usage.pop(key, None)
                self._bump_gen(key)
            self._sweep_gens_locked()
            if keys:
                self._dirty = True
        if keys:
            self.flush(force=True)
        return len(keys)

    def invalidate_sender(self, network, sender_id, scopes=("dm",)):
        """Raise the generation of one sender's conversation keys.

        This is what makes ``/forget`` honest for an exchange that is still in
        flight: the requester has said "forget this", so a provider answer that
        arrives afterwards must not be stored even if there was nothing on disk
        to delete yet (the common case for a first message, where the forget and
        the request cross over).

        It cannot work by scanning the generation map, because ``generation()``
        only reads it: a brand-new conversation has no entry there at all until
        something is written. So the key for each requested scope is built
        directly from the validated identity and bumped whether or not it exists
        yet, and any already-tracked key of that sender is bumped with it.

        The identity must be one of the accepted principal shapes, otherwise a
        caller could inflate the generation map with arbitrary strings. A sender
        id that is not a principal has no memory, so there is nothing to
        invalidate.
        """
        if not self.enabled:
            # Inert by the same rule as record_turn and messages_for: a disabled
            # instance keeps no conversation state, so it must not accumulate
            # generation guards either, whatever the caller believes.
            return 0
        if not sender_id or not isinstance(sender_id, str):
            return 0
        network = {"mt": "mt", "mc": "mc",
                   "meshtastic": "mt", "meshcore": "mc"}.get((network or "").lower())
        if not network or not scopes:
            return 0
        principal = sender_id.strip()
        ident_re = _MESH_NODE_ID_RE if network == "mt" else _MC_KEY_ID_RE
        if not ident_re.match(principal):
            return 0
        wanted = {s for s in scopes if isinstance(s, str) and s}
        keys = {f"{network}|{principal}|{scope}" for scope in wanted}
        with self._lock:
            keys |= {k for k in list(self._store) + list(self._gen)
                     if principal_matches(k, network, principal)
                     and (split_key(k) or ("", "", ""))[2] in wanted}
            for key in keys:
                self._bump_gen(key)
            self._sweep_gens_locked()
            return len(keys)

    def purge(self):
        """Remove every conversation (operator action, e.g. feature disabled)."""
        with self._lock:
            count = len(self._store)
            for key in list(self._store) + list(self._gen):
                self._bump_gen(key)
            self._store = {}
            self._sweep_gens_locked()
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
                "generation_guards": len(self._gen),
                "generation_guard_bytes": self._guard_bytes(),
                "open_requests": self.inflight_count(),
                "last_usage": dict(self._usage),
            }

    def record_usage(self, key, usage, expect_gen=None):
        """Store provider-reported usage as telemetry, not as a budget.

        ``expect_gen`` matters here as much as it does for turns: an in-flight
        request finishing after /forget would otherwise re-create a telemetry
        row for a conversation the user just deleted.
        """
        if not key or not usage:
            return
        with self._lock:
            if expect_gen is not None and self._gen.get(key, 0) != expect_gen:
                return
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
