import functools
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
# Tags are intentionally stricter than names: no underscores, lowercase only.
# They have to round-trip through sanitize_tag() which mirrors the character
# set Discord guild names get normalized to.
_TAG_RE = re.compile(r"^[a-z0-9-]+$")
_MAX_NAME_LENGTH = 32
_MAX_TAG_LENGTH = 32
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus", ".webm"}

CURRENT_SCHEMA_VERSION = 2


# Module-scope (not on SoundStore) because two consumers — parse_tags and
# SoundStore.add_tag — both need it, and parse_tags is itself a free function.
def _validate_tag(tag: str) -> None:
    if not tag or len(tag) > _MAX_TAG_LENGTH or not _TAG_RE.match(tag):
        raise ValueError(
            f"Tag '{tag}' is invalid: must be 1-{_MAX_TAG_LENGTH} characters of [a-z0-9-]"
        )


def _parse_uploaded_at(raw: object) -> datetime | None:
    """An entry's uploaded_at as an aware datetime, or None if unusable.

    The metadata file can be edited by hand, so tolerate missing or
    malformed dates, and read ones without a timezone as UTC: naive and
    aware datetimes can't be compared.
    """
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_tags(raw: str | None) -> list[str]:
    """Parse a user-supplied comma-separated tag string into a deduped list.

    - None or empty -> [].
    - Each element is lowercased and validated against the same rules
      as add_tag (1-32 chars of [a-z0-9-]).
    - Empty elements (e.g. trailing commas) are skipped.
    - Duplicates are removed; insertion order is preserved.
    - Raises ValueError for any invalid element — the caller can show
      the message to the user before any side effects.

    Order is intentionally NOT canonicalized: the only consumer is
    SoundStore.add_tag, which re-sorts on insertion. Tests use set
    comparisons.
    """
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw_element in raw.split(","):
        element = raw_element.strip().lower()
        if not element:
            continue
        _validate_tag(element)
        if element not in seen:
            seen.add(element)
            out.append(element)
    return out


def _locked(method):
    """Run a SoundStore method while holding the store's lock.

    The lock is reentrant so locked methods can call each other
    (search -> list_sounds, scan_folder -> add).
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class SoundStore:
    def __init__(self, metadata_path: Path, sounds_dir: Path) -> None:
        # The store is accessed from two kinds of threads at once: the
        # bot's event-loop thread (commands, 60s save loop, autocomplete)
        # and the web panel's FastAPI threadpool. Every public method
        # holds this lock so a threadpool mutation can't resize _sounds
        # while the loop thread iterates it ("dictionary changed size
        # during iteration" — which would permanently stop the save
        # loop), and so concurrent save() calls can't collide on the
        # shared .tmp file (PermissionError on Windows). Entry dicts
        # returned to callers are shared references: field reads outside
        # the lock may be momentarily stale, which is acceptable — the
        # lock protects the *structure*, not snapshot isolation.
        self._lock = threading.RLock()
        self._metadata_path = metadata_path
        self._sounds_dir = sounds_dir
        self._sounds: dict[str, dict] = {}
        # guild id (stringified — JSON object keys) -> {emoji key -> sound key}.
        # Emoji keys are whatever str(discord.PartialEmoji) yields: the bare
        # character for unicode emoji, "<:name:id>"/"<a:name:id>" for custom.
        self._emoji_bindings: dict[str, dict[str, str]] = {}
        # Version of the file on disk at the moment load() was called. Set
        # exactly once here and NEVER mutated by subsequent writes — the
        # migration gate needs a frozen "what did we open?" snapshot so a
        # setup_hook save() between load and on_ready can't close the gate
        # before run_migration_if_needed has had a chance to look.
        self.startup_version: int = CURRENT_SCHEMA_VERSION
        # Set by run_migration_if_needed once it has migrated this
        # process's data. startup_version can't double as the "done" signal
        # (it must stay frozen), and on_ready repeats on every gateway
        # reconnect — without this, each one re-ran the migration and
        # re-added tags users had since removed.
        self.tag_migration_done: bool = False
        self.load()

    @staticmethod
    def validate_name(name: str) -> None:
        """Raise ValueError (with a user-facing message) for an invalid
        sound name. Public so upload entry points can fail fast before
        any file I/O — add()/rename() still enforce it themselves."""
        if not name or len(name) > _MAX_NAME_LENGTH or not _NAME_RE.match(name):
            raise ValueError(f"Sound name '{name}' is invalid: must be 1-{_MAX_NAME_LENGTH} alphanumeric/hyphen/underscore characters")

    @staticmethod
    def sanitize_name(raw: str) -> str:
        """Sanitize a raw string into a valid sound name, or raise ValueError."""
        sanitized = re.sub(r"[^a-zA-Z0-9_-]", "_", raw).strip("_")[:_MAX_NAME_LENGTH]
        if not sanitized:
            raise ValueError(f"Cannot derive a valid name from '{raw}'")
        return sanitized.lower()

    @staticmethod
    def sanitize_tag(raw: str) -> str:
        """Sanitize a raw string into a valid tag, or raise ValueError."""
        sanitized = re.sub(r"[^a-zA-Z0-9-]", "-", raw).strip("-")[:_MAX_TAG_LENGTH].lower()
        if not sanitized:
            raise ValueError(f"Cannot derive a valid tag from '{raw}'")
        return sanitized

    @_locked
    def add(
        self,
        name: str,
        file_path: Path,
        category: str | None = None,
        uploaded_by: str | None = None,
    ) -> None:
        self.validate_name(name)
        key = name.lower()
        if key in self._sounds:
            raise ValueError(f"Sound '{name}' already exists")
        self._sounds[key] = {
            "file": str(file_path),
            "category": category,
            "uploaded_by": uploaded_by,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "play_count": 0,
            "tags": [],
        }

    @_locked
    def add_tag(self, name: str, tag: str) -> None:
        # Lenient case handling: canonicalize at the entry point so MEME, meme,
        # and Meme all collapse to "meme". Matches what parse_tags already does
        # for the comma-separated /addsound path.
        canonical = (tag or "").strip().lower()
        _validate_tag(canonical)
        key = name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{name}' not found")
        entry = self._sounds[key]
        tags = entry.setdefault("tags", [])
        if canonical not in tags:
            tags.append(canonical)
            tags.sort()

    @_locked
    def remove_tag(self, name: str, tag: str) -> None:
        canonical = (tag or "").strip().lower()
        key = name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{name}' not found")
        tags = self._sounds[key].setdefault("tags", [])
        if canonical not in tags:
            raise ValueError(f"Tag '{canonical}' not present on sound '{name}'")
        tags.remove(canonical)

    @_locked
    def list_tags(self, name: str) -> list[str]:
        key = name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{name}' not found")
        return list(self._sounds[key].get("tags", []))

    @_locked
    def global_tags(self) -> list[tuple[str, int]]:
        """Return all tags with usage counts, sorted by count desc then name asc."""
        counts: dict[str, int] = {}
        for entry in self._sounds.values():
            for tag in entry.get("tags", []):
                counts[tag] = counts.get(tag, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    @_locked
    def rename(self, old_name: str, new_name: str) -> None:
        self.validate_name(new_name)
        old_key = old_name.lower()
        new_key = new_name.lower()
        if old_key not in self._sounds:
            raise KeyError(f"Sound '{old_name}' not found")
        if new_key in self._sounds:
            raise ValueError(f"Sound '{new_name}' already exists")
        self._sounds[new_key] = self._sounds.pop(old_key)
        # Bindings reference sounds by name, so follow the rename — a bound
        # emoji must keep working after /renamesound (issue #9 constraint).
        for guild_bindings in self._emoji_bindings.values():
            for emoji, sound in guild_bindings.items():
                if sound == old_key:
                    guild_bindings[emoji] = new_key

    @_locked
    def remove(self, name: str) -> None:
        key = name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{name}' not found")
        entry = self._sounds.pop(key)
        # Drop any emoji bindings pointing at the removed sound (all guilds)
        # so reactions don't dangle. Empty per-guild dicts are pruned to keep
        # the persisted JSON from accumulating husks.
        for guild_id in list(self._emoji_bindings):
            guild_bindings = self._emoji_bindings[guild_id]
            for emoji in [e for e, s in guild_bindings.items() if s == key]:
                del guild_bindings[emoji]
            if not guild_bindings:
                del self._emoji_bindings[guild_id]
        file_path = Path(entry["file"])
        if file_path.exists():
            file_path.unlink()

    @_locked
    def get(self, name: str) -> dict | None:
        return self._sounds.get(name.lower())

    @_locked
    def find_by_path(self, path: Path) -> str | None:
        """Return the name of any entry whose file is `path`, or None.

        The no-clobber guard shared by /addsound, /importsounds, and the
        web panel's upload route: refuse any write that would silently
        overwrite a file another sound entry already owns.

        Both sides are resolved to absolute paths before comparison so a
        relative-vs-absolute mismatch (e.g. `SOUNDS_DIR=sounds` in config
        vs `sounds/foo.mp3` already stored absolutely) doesn't defeat the
        check. `.resolve(strict=False)` doesn't raise on missing files,
        but we still guard against OSError on path encoding edge cases.
        """
        try:
            target = Path(path).resolve(strict=False)
        except OSError:
            return None
        for name, entry in self._sounds.items():
            try:
                if Path(entry["file"]).resolve(strict=False) == target:
                    return name
            except OSError:
                continue
        return None

    @_locked
    def list_sounds(
        self, category: str | None = None, tag: str | None = None
    ) -> list[tuple[str, dict]]:
        results = []
        for name, entry in self._sounds.items():
            if category is not None and entry.get("category") != category:
                continue
            if tag is not None and tag not in entry.get("tags", []):
                continue
            results.append((name, entry))
        return sorted(results, key=lambda x: x[0])

    @_locked
    def search(self, query: str) -> list[tuple[str, dict]]:
        query_lower = query.lower()
        if not query_lower:
            return self.list_sounds()
        prefix_matches = []
        substring_matches = []
        for name, entry in self._sounds.items():
            if name.startswith(query_lower):
                prefix_matches.append((name, entry))
            elif query_lower in name:
                substring_matches.append((name, entry))
        prefix_matches.sort(key=lambda x: x[0])
        substring_matches.sort(key=lambda x: x[0])
        return prefix_matches + substring_matches

    # -- Emoji bindings (issue #9) --

    @_locked
    def bind_emoji(self, guild_id: int, emoji: str, sound_name: str) -> str | None:
        """Bind an emoji to a sound for one guild.

        Returns the sound key the emoji was previously bound to in this
        guild, or None. Rebinding overwrites — one emoji maps to exactly
        one sound per guild. Raises KeyError if the sound doesn't exist.
        The caller is responsible for canonicalizing `emoji` (the bot layer
        uses parse_emoji_key so bind-time keys match reaction-time keys).
        """
        key = sound_name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{sound_name}' not found")
        guild_bindings = self._emoji_bindings.setdefault(str(guild_id), {})
        previous = guild_bindings.get(emoji)
        guild_bindings[emoji] = key
        return previous

    @_locked
    def unbind_emoji(self, guild_id: int, emoji: str) -> str:
        """Remove a binding and return the sound key it pointed at.

        Raises KeyError (with a user-facing message) if the emoji isn't
        bound in this guild.
        """
        guild_bindings = self._emoji_bindings.get(str(guild_id), {})
        if emoji not in guild_bindings:
            raise KeyError(f"{emoji} is not bound to any sound")
        sound = guild_bindings.pop(emoji)
        if not guild_bindings:
            self._emoji_bindings.pop(str(guild_id), None)
        return sound

    @_locked
    def get_emoji_binding(self, guild_id: int, emoji: str) -> str | None:
        return self._emoji_bindings.get(str(guild_id), {}).get(emoji)

    @_locked
    def list_emoji_bindings(self, guild_id: int) -> list[tuple[str, str]]:
        """(emoji, sound) pairs for a guild, sorted by sound then emoji."""
        guild_bindings = self._emoji_bindings.get(str(guild_id), {})
        return sorted(guild_bindings.items(), key=lambda kv: (kv[1], kv[0]))

    @_locked
    def play_stats(self, top_n: int = 10) -> tuple[int, list[tuple[str, int]]]:
        """Return (total_plays, top played sounds) for /stats and /popular.

        The top list is [(name, count)] sorted by count desc then name asc,
        capped at top_n; never-played sounds are excluded from it (but a
        library of all-zero counts still reports its total of 0).
        """
        counts = [
            (name, entry.get("play_count", 0))
            for name, entry in self._sounds.items()
        ]
        total = sum(count for _, count in counts)
        top = sorted(
            (item for item in counts if item[1] > 0),
            key=lambda kv: (-kv[1], kv[0]),
        )[:top_n]
        return total, top

    @_locked
    def recent_sounds(self, top_n: int = 10) -> list[tuple[str, datetime]]:
        """Return the most recently added sounds for /recent.

        [(name, added)] sorted newest first then name asc, capped at top_n;
        sounds without a usable uploaded_at are left out.
        """
        dated = [
            (name, added)
            for name, entry in self._sounds.items()
            if (added := _parse_uploaded_at(entry.get("uploaded_at"))) is not None
        ]
        # Two stable sorts, since a datetime can't be negated in one key.
        dated.sort(key=lambda item: item[0])
        dated.sort(key=lambda item: item[1], reverse=True)
        return dated[:top_n]

    @_locked
    def increment_play_count(self, name: str) -> None:
        key = name.lower()
        if key not in self._sounds:
            raise KeyError(f"Sound '{name}' not found")
        self._sounds[key]["play_count"] += 1

    @_locked
    def replace_sounds(self, sounds: dict) -> None:
        """Public hook for swapping the in-memory sounds dict wholesale.

        Used by the migration runner to install a freshly-built v2 dict
        without poking the private _sounds attribute. The caller is
        responsible for calling save() afterwards if they want it persisted.

        Ownership: the store takes ownership of the passed dict. The
        caller must not mutate it after calling this — pass a fresh dict
        (or a deepcopy) if you need to retain your own reference.
        """
        self._sounds = sounds

    @_locked
    def raw_sounds(self) -> dict:
        """Read accessor for the underlying sounds dict.

        Used by the migration runner to build a v1_data snapshot without
        poking _sounds directly. Returns a shallow copy — callers can
        reassign or drop keys freely without touching store state. The
        entry dicts themselves are shared; consumers that mutate nested
        values must do their own deep copy (migrate_v1_to_v2 already does).
        """
        return dict(self._sounds)

    @_locked
    def save(self) -> None:
        data = {
            "sounds": self._sounds,
            "version": CURRENT_SCHEMA_VERSION,
            "emoji_bindings": self._emoji_bindings,
        }
        tmp = self._metadata_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self._metadata_path)
        # Intentionally does NOT mutate self.startup_version — that field is a
        # frozen snapshot of the on-disk version at load time, used by the
        # migration gate. Writing a new file to disk doesn't change what the
        # store was constructed against.

    @_locked
    def load(self) -> None:
        if self._metadata_path.exists():
            data = json.loads(self._metadata_path.read_text())
            self._sounds = data.get("sounds", {})
            self._emoji_bindings = data.get("emoji_bindings", {})
            self.startup_version = data.get("version", 1)
        else:
            self._sounds = {}
            self._emoji_bindings = {}
            self.startup_version = CURRENT_SCHEMA_VERSION
        # Ensure every entry has a tags field (backfill on load for v1)
        for entry in self._sounds.values():
            if "tags" not in entry:
                entry["tags"] = []

    @_locked
    def scan_folder(self) -> None:
        tracked_files = {Path(entry["file"]).resolve() for entry in self._sounds.values()}
        for path in sorted(self._sounds_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in _AUDIO_EXTS:
                continue
            if path.resolve() in tracked_files:
                continue
            name = path.stem.lower()
            if name in self._sounds:
                continue
            # Infer category from subfolder (one level deep)
            relative = path.relative_to(self._sounds_dir)
            category = relative.parent.name if relative.parent != Path(".") else None
            try:
                self.add(name, path, category=category)
            except ValueError:
                # Invalid name from filename - skip silently
                continue

    @_locked
    def categories(self) -> list[str]:
        cats = {entry["category"] for entry in self._sounds.values() if entry.get("category")}
        return sorted(cats)
