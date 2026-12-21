import asyncio
import logging
import random
import signal
import time
from typing import NamedTuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from . import config
from .boards import BoardRef, BoardTracker
from .ingest import (
    UploadRejected,
    precheck_upload,
    process_upload,
    reserve_upload_path,
)
from .migration import run_migration_if_needed
from .mixer import MixerSource
from .pagination import paginate
from .pcm_cache import CachedPCMSource, PCMCache
from .store import SoundStore
from .web import build_web_server, maybe_create_web_app, serve_web_app

logger = logging.getLogger("soundbot")

SOUNDS_PER_BOARD = 25  # Discord's hard cap: 5 action rows * 5 buttons per row
DISCORD_IMPORT_CATEGORY = "discord-import"
_MAX_SUMMARY_LENGTH = 1900  # Leave headroom under Discord's 2000-char limit
# Seconds a voice client may sit not-connected before it is treated as dead
# and torn down. discord.py legitimately holds a registered client in that
# state while it works: a handshake is capped at connect()'s 30s timeout,
# and after a forced voice-socket close it waits up to the same 30s for
# Discord to say where the bot went. Twice that clears both. Its generic
# reconnect loop, though, retries with backoff for as long as voice stays
# unreachable; a client still down after a minute is scrapped on purpose,
# since a fresh connect recovers just as well and does not leave the guild
# stuck if that loop never succeeds.
DEAD_VOICE_GRACE = 60.0
# Seconds after reaping a dead voice client during which the bot keeps
# trying to get back into the channel it was in. Reaping happens while the
# network may still be down, so the first attempt can fail; this bounds how
# long the idle loop retries before leaving it to auto-join or /join.
DEAD_VOICE_REJOIN_WINDOW = 300.0
# Handshake timeout for each rejoin attempt, well under connect()'s 30s
# default. Attempts run inside the idle loop, and a timed-out connect also
# waits as long again for a disconnect confirmation, so the default would
# stall auto-leave and reaping on every server for a minute per attempt. A
# healthy handshake takes a second or two.
DEAD_VOICE_REJOIN_CONNECT_TIMEOUT = 15.0


def _format_plays(count: int) -> str:
    return f"{count} play{'s' if count != 1 else ''}"


class PendingRejoin(NamedTuple):
    """A channel to get back into after its dead voice client was reaped."""

    channel_id: int
    deadline: float  # monotonic time to give up at


class SoundboardVoiceClient(discord.VoiceClient):
    """A voice client that announces when discord.py is finished with it.

    The bot's own leave update cannot say whether it is out for good: to
    reconnect a dropped voice websocket, discord.py leaves and rejoins on
    the same client, and that leave looks just like a kick. cleanup() only
    runs when the client really is being discarded.
    """

    def cleanup(self) -> None:
        # Checked first because super() deregisters. discord.py can call this
        # twice for one disconnect, or late for a client already replaced,
        # and neither may be announced: handlers look the guild's mixer up by
        # id, and would find the replacement's.
        guild = self.guild
        registered = guild.voice_client is self
        super().cleanup()
        if registered:
            self.client.dispatch("voice_client_closed", guild)


def classify_import_sound(
    existing_entry: dict | None,
    dest_exists: bool,
    guild_tag: str | None,
) -> str:
    """Classify an incoming /importsounds soundboard sound into a bucket.

    Pure function so the bucketing decisions can be unit-tested without
    standing up a real discord.Interaction. Returns one of:

      - "needs_download": no local entry, no file collision -> proceed
      - "tagged_existing": local entry exists, lacked the guild tag
        (the caller will add it)
      - "already_tagged": local entry exists, no new tag to add
        (either it already had the guild_tag, or guild_tag is None)
      - "file_conflict": no local entry, but a file with the destination
        name already exists on disk in a different format

    ``guild_tag``, if non-None, must already be sanitized (lowercase, the
    [a-z0-9-] character set produced by SoundStore.sanitize_tag). This
    function does no normalization — it compares against entry["tags"]
    with == membership, and those are always stored canonicalized.

    Pre-fix bug: tagged_existing, already_tagged, and file_conflict all
    collapsed into a single "skipped (already tagged)" bucket which was
    factually wrong for the latter two cases.
    """
    if existing_entry is not None:
        # Direct subscript: SoundStore.load() guarantees the tags key exists
        # on every entry, so falling back with .get() would be lying about
        # the invariant.
        if guild_tag and guild_tag not in existing_entry["tags"]:
            return "tagged_existing"
        return "already_tagged"
    if dest_exists:
        return "file_conflict"
    return "needs_download"


def user_message(exc: Exception) -> str:
    """The user-facing text of a store exception.

    Use this, never str(exc), when a KeyError can reach the user:
    KeyError.__str__ wraps the message in an extra layer of quotes, so
    "Sound 'x' not found" would render with literal quotes around it.
    """
    return str(exc.args[0]) if exc.args else "Something went wrong."


# Keycap emoji (1️⃣, #️⃣, …) start with a plain ASCII char before the
# combining enclosing keycap — the one legitimate ASCII in an emoji key.
_KEYCAP_BASES = set("0123456789#*")
_MAX_EMOJI_KEY_LENGTH = 16  # ZWJ family sequences run ~11 code points
_VS16 = "️"  # variation selector: "emoji presentation", semantically inert


def normalize_emoji_key(emoji: str) -> str:
    """Normalize an emoji string into the canonical binding-lookup key.

    Strips U+FE0F (variation selector 16): clients disagree about sending
    it — ❤ and ❤️ are the same emoji with and without VS16 — so both the
    bind path (parse_emoji_key) and the reaction path (on_raw_reaction_add)
    must collapse the two forms or a binding can silently never match.
    Custom-emoji keys ("<:name:id>") contain no VS16; this is a no-op there.
    """
    return emoji.replace(_VS16, "")


def parse_emoji_key(raw: str) -> str:
    """Canonicalize user-typed emoji text into a binding key, or raise ValueError.

    The key must equal the reaction-time lookup key, so custom emoji
    round-trip through PartialEmoji (yielding ``<:name:id>`` /
    ``<a:name:id>``) and unicode emoji are stored VS16-normalized
    (see normalize_emoji_key).

    Unicode validation is a shape heuristic, not a Unicode-database check:
    every char must sit above the plain-ASCII range words are written in
    (letters, digits, punctuation), except keycap bases — and at least one
    char must be a genuine high codepoint, so a bare keycap base like "5"
    (which only ever arrives from reactions as 5⃣) can't become a binding
    that never fires. This rejects the realistic failure mode — someone
    typing a word like "airhorn" into the emoji field — while accepting
    flags, skin tones, ZWJ sequences, and keycaps. An exotic non-emoji
    symbol slipping through is harmless: the binding just never matches
    a real reaction.
    """
    candidate = normalize_emoji_key(raw.strip())
    if not candidate:
        raise ValueError("Emoji cannot be empty.")
    partial = discord.PartialEmoji.from_str(candidate)
    if partial.id is not None:
        return str(partial)
    if len(candidate) > _MAX_EMOJI_KEY_LENGTH:
        raise ValueError(f"'{raw}' doesn't look like a single emoji.")
    for ch in candidate:
        if ord(ch) < 0x2000 and ch not in _KEYCAP_BASES:
            raise ValueError(
                f"'{raw}' doesn't look like an emoji. Use a standard emoji "
                "or a custom emoji from this server."
            )
    if not any(ord(ch) >= 0x2000 for ch in candidate):
        raise ValueError(
            f"'{raw}' doesn't look like an emoji. Use a standard emoji "
            "or a custom emoji from this server."
        )
    return candidate


def _matches_ref(ref: str, obj_id: int, name: str | None) -> bool:
    """True if `ref` names this guild, channel or member, by snowflake id
    or name.

    Config accepts either form so an admin can write `Lounge` without
    turning on developer mode, while ids stay available for channels whose
    names drift. An all-digit ref is only ever read as an id, so a channel
    literally named "1234" has to be configured by its id.
    """
    ref = ref.strip()
    if not ref:
        return False
    if ref.isdigit():
        return int(ref) == obj_id
    return name is not None and ref.casefold() == name.casefold()


def _has_humans(channel: discord.abc.GuildChannel) -> bool:
    """Whether anyone but bots is in `channel`; other bots are no company."""
    return any(not m.bot for m in channel.members)


def _admin_check() -> app_commands.check:
    """Check that the invoking user has the configured admin role."""

    async def predicate(interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member):
            return False
        if not any(r.name == config.ADMIN_ROLE for r in interaction.user.roles):
            raise app_commands.MissingRole(config.ADMIN_ROLE)
        return True

    return app_commands.check(predicate)


class Soundboard(commands.Cog):
    # Class-level Group is the discord.py pattern for Cog-scoped grouped
    # commands: methods decorated with @tag_group.command get registered as
    # /tag <subcommand> when the Cog is added. See discord.py docs:
    # https://discordpy.readthedocs.io/en/stable/interactions/api.html#discord.app_commands.Group
    tag_group = app_commands.Group(
        name="tag",
        description="Manage sound tags",
    )

    def __init__(
        self,
        bot: commands.Bot,
        store: SoundStore,
        boards: BoardTracker | None = None,
    ) -> None:
        self.bot = bot
        self.store = store
        self.boards = boards if boards is not None else BoardTracker(None)
        self._orphans_purged = False
        # guild id -> that guild's live mixer. One per voice client: the
        # bot can sit in voice in several servers at once, and a shared
        # mixer would play every server's sounds into the last-joined one.
        self.mixers: dict[int, MixerSource] = {}
        self.volume: float = config.DEFAULT_VOLUME / 100.0
        self.pcm_cache = PCMCache()
        # guild id -> monotonic time the bot was first seen alone in its
        # voice channel. Entries live only while the bot stays alone;
        # _disconnect_if_idle prunes them the moment company arrives.
        self._alone_since: dict[int, float] = {}
        # guild id -> monotonic time its voice client was first seen not
        # connected. Lives only while that stays true; see _voice_is_dead.
        self._down_since: dict[int, float] = {}
        # guild id -> where to rejoin, for a dead client reaped while people
        # were still in its channel. Lives until the rejoin succeeds or stops
        # making sense; see _rejoin_reaped_voice.
        self._pending_rejoins: dict[int, PendingRejoin] = {}
        # guild id -> monotonic deadline until which auto-join stays muted
        # after a deliberate exit. Pruned on the first arrival past it.
        self._autojoin_muted_until: dict[int, float] = {}
        # Guilds with a voice transition in flight: /join or auto-join
        # tearing down and connecting, or the idle loop reaping a dead
        # client. Only one may run per guild. A forced disconnect can wait
        # ~30s for Discord's confirmation, and discord.py's cleanup() then
        # deregisters by guild id, not by client -- so a second actor's late
        # teardown of the old client would orphan the one the first just
        # connected. For auto-join it also covers the window discord.py
        # happens to close by registering guild.voice_client synchronously
        # inside connect(), an ordering it never promised.
        self._voice_busy: set[int] = set()

    async def cog_load(self) -> None:
        self._save_loop.start()
        self._idle_check_loop.start()

    async def cog_unload(self) -> None:
        self._idle_check_loop.cancel()
        self._save_loop.cancel()
        self.store.save()

    @tasks.loop(seconds=60)
    async def _save_loop(self) -> None:
        """Persist play counts periodically."""
        self.store.save()

    # -- Voice management --

    @app_commands.command(name="join", description="Bot joins your voice channel")
    @_admin_check()
    async def join(self, interaction: discord.Interaction) -> None:
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "You must be in a voice channel.", ephemeral=True
            )
            return
        channel = interaction.user.voice.channel
        guild_id = interaction.guild.id
        # Defer first: the voice handshake routinely outlasts Discord's
        # 3-second acknowledgement window, and a late reply 404s as
        # "Unknown interaction" even though the join succeeded.
        await interaction.response.defer()
        # Checked after the defer, with no await between it and claiming the
        # guild, so an auto-join cannot slip in during the round trip. A
        # client mid-transition is not connected and has no mixer, exactly
        # like a dead one below, and scrapping it would fail that connect().
        if guild_id in self._voice_busy:
            await interaction.followup.send(
                "Already joining a voice channel; try again in a moment."
            )
            return
        self._voice_busy.add(guild_id)
        try:
            vc = interaction.guild.voice_client
            # move_to() only re-points a live connection; on a dead one it
            # sends the gateway move, Discord shows the bot in the channel,
            # and nothing ever re-runs the voice handshake -- so every play
            # then fails with "use /join first". A client with no mixer is
            # just as mute, and _connect_voice is the only place that puts
            # one on the air. /join is the user saying "make it work", so
            # either kind is scrapped and replaced rather than trusted. On a
            # bot Discord already dropped, the forced disconnect sits out
            # discord.py's 30s wait for a confirmation that never comes, so
            # this /join can take that long -- the deferral covers it.
            if vc is not None and (
                not vc.is_connected() or guild_id not in self.mixers
            ):
                await self._teardown_voice(vc, force=True)
                vc = None
            if vc is not None:
                await vc.move_to(channel)
            else:
                await self._connect_voice(channel)
        finally:
            self._voice_busy.discard(guild_id)
        # /join is the exact opposite intent to the /leave that armed any
        # mute, so clear it: otherwise a later auto-leave would be followed
        # by auto-join mysteriously refusing to fire.
        self._unmute_autojoin(interaction.guild.id)
        await interaction.followup.send(f"Joined **{channel.name}**.")

    @app_commands.command(name="leave", description="Bot leaves the voice channel")
    @_admin_check()
    async def leave(self, interaction: discord.Interaction) -> None:
        # Before the not-in-voice check: between rejoin retries the bot is
        # out of voice, and a retry pulling it back after "stay out" would
        # make /leave look broken.
        self._pending_rejoins.pop(interaction.guild.id, None)
        vc = interaction.guild.voice_client
        if not vc:
            await interaction.response.send_message(
                "Not in a voice channel.", ephemeral=True
            )
            return
        # Defer for the same reason as /join: disconnect() waits on the
        # gateway to confirm, which can outlast the 3-second window.
        await interaction.response.defer()
        # Mute before tearing down, not after: without it the next arrival in
        # a watched channel would drag the bot straight back in and /leave
        # would look broken. Arming first also holds if disconnect() raises,
        # and does not lean on discord.py clearing guild.voice_client only
        # after its own await.
        self._mute_autojoin(interaction.guild, time.monotonic())
        await self._teardown_voice(vc)
        await interaction.followup.send("Left the voice channel.")

    async def _connect_voice(
        self,
        channel: "discord.VoiceChannel | discord.StageChannel",
        *,
        timeout: float | None = None,
    ) -> discord.VoiceClient:
        """Connect to `channel` and put that guild's mixer on the air.

        The counterpart to _teardown_voice, shared by /join and auto-join,
        and keyed off channel.guild exactly as that one keys off vc.guild:
        _play_sound looks the mixer up by guild id, so it has to be
        registered before the voice client starts playing.

        `timeout` overrides connect()'s own handshake timeout when given.
        """
        if timeout is None:
            vc = await channel.connect(cls=SoundboardVoiceClient)
        else:
            vc = await channel.connect(cls=SoundboardVoiceClient, timeout=timeout)
        self._start_mixer(vc, channel.guild.id)
        return vc

    def _start_mixer(self, vc: discord.VoiceClient, guild_id: int) -> MixerSource:
        """Put a fresh mixer on the air as `guild_id`'s live one."""
        mixer = MixerSource(volume=self.volume)
        vc.play(mixer)
        self.mixers[guild_id] = mixer
        return mixer

    async def _teardown_voice(
        self, vc: discord.VoiceProtocol, *, force: bool = False
    ) -> None:
        """Stop the mixer and disconnect — the one true voice teardown.

        Shared by /leave and the idle auto-leave so both paths get the
        mixer-race handling that _start_playback's re-check depends on
        (mixer dropped *before* the disconnect await).

        Pass force=True for a client that is no longer connected: without
        it discord.py skips the disconnect entirely and only deregisters
        the client, so a bot Discord still shows in a channel would stay
        there as a ghost and the half-open socket would never be closed.
        """
        mixer = self.mixers.pop(vc.guild.id, None)
        if mixer is not None:
            mixer.stop()
            mixer.cleanup()
        # The dead-client clock belongs to this client, not the guild: left
        # behind, the replacement would inherit it and be judged dead while
        # still handshaking.
        self._down_since.pop(vc.guild.id, None)
        await vc.disconnect(force=force)

    @tasks.loop(seconds=30)
    async def _idle_check_loop(self) -> None:
        await self._disconnect_if_idle(time.monotonic())

    async def _disconnect_if_idle(self, now: float) -> None:
        """Auto-leave any voice channel the bot has sat alone in too long.

        "Alone" means no non-bot members in the channel — other bots don't
        count as company. `now` is monotonic time, passed in (rather than
        read here) so tests can drive the clock explicitly.

        Also reaps voice clients that have stayed disconnected past
        DEAD_VOICE_GRACE, whatever IDLE_TIMEOUT says: a dead client left
        registered blocks auto-join and makes every play fail until a
        restart, which is a fault to clear, not an idle-policy choice. The
        rejoin that follows puts the bot back where people are still
        waiting.
        """
        await self._reap_dead_voice(now)
        await self._rejoin_reaped_voice(now)
        if config.IDLE_TIMEOUT <= 0:
            return
        alone: set[int] = set()
        for vc in list(self.bot.voice_clients):
            channel = getattr(vc, "channel", None)
            if not vc.is_connected() or channel is None:
                continue
            if _has_humans(channel):
                continue
            guild_id = vc.guild.id
            first_alone = self._alone_since.setdefault(guild_id, now)
            if now - first_alone >= config.IDLE_TIMEOUT:
                logger.info(
                    "auto-leaving voice channel %s: alone for %.0fs",
                    channel.name,
                    now - first_alone,
                )
                await self._teardown_voice(vc)
                continue  # just disconnected -> drop its timer below
            alone.add(guild_id)
        # Keep timers only for guilds still alone-and-connected this pass.
        # Everything else (someone came back, /leave ran, we auto-left)
        # resets, so the next empty stretch starts a fresh countdown.
        self._alone_since = {
            gid: t for gid, t in self._alone_since.items() if gid in alone
        }

    def _voice_is_dead(self, vc: discord.VoiceProtocol, now: float) -> bool:
        """Whether `vc` has been not-connected for DEAD_VOICE_GRACE.

        The first not-connected sighting starts the clock and a connected
        one clears it, so a client discord.py reconnects in the meantime
        is never mistaken for dead on a stale timestamp.
        """
        guild_id = vc.guild.id
        if vc.is_connected():
            self._down_since.pop(guild_id, None)
            return False
        first_down = self._down_since.setdefault(guild_id, now)
        return now - first_down >= DEAD_VOICE_GRACE

    async def _reap_dead_voice(self, now: float) -> None:
        """Tear down every voice client dead past its grace period.

        Guilds mid-transition are skipped: whoever holds them is already
        replacing the client, and a second teardown would race theirs.

        A client reaped with people still in its channel is queued for
        _rejoin_reaped_voice: the drop was the network's doing, not theirs.
        """
        for vc in list(self.bot.voice_clients):
            guild_id = vc.guild.id
            if guild_id in self._voice_busy:
                continue
            if not self._voice_is_dead(vc, now):
                continue
            logger.warning(
                "tearing down voice client in guild_id=%s: "
                "not connected for %.0fs",
                guild_id, now - self._down_since[guild_id],
            )
            # Read before the teardown, which deregisters the client. A muted
            # guild is skipped: a person told the bot to go away there, and
            # a dead connection is no reason to overrule them.
            channel = getattr(vc, "channel", None)
            if (
                channel is not None
                and _has_humans(channel)
                and not self._autojoin_muted(guild_id, now)
            ):
                self._pending_rejoins[guild_id] = PendingRejoin(
                    channel.id, now + DEAD_VOICE_REJOIN_WINDOW,
                )
            self._voice_busy.add(guild_id)
            try:
                await self._teardown_voice(vc, force=True)
            except Exception:
                # tasks.loop stops for good on most exceptions, which would
                # end idle auto-leave and reaping until a restart. These are
                # half-broken clients by definition; log and move on.
                logger.exception(
                    "tearing down dead voice client in guild_id=%s failed",
                    guild_id,
                )
            finally:
                self._voice_busy.discard(guild_id)
        # Drop clocks for clients discord.py cleaned up itself, so the
        # guild's next connection starts fresh rather than inheriting an
        # old first sighting.
        registered = {vc.guild.id for vc in self.bot.voice_clients}
        for guild_id in self._down_since.keys() - registered:
            del self._down_since[guild_id]

    async def _rejoin_reaped_voice(self, now: float) -> None:
        """Get the bot back into channels it was reaped out of.

        _reap_dead_voice records a pending rejoin when it scraps a dead
        client with people still in its channel. Each idle pass, starting
        with the one that did the reaping, tries again until the bot is
        back, the rejoin stops making sense, or DEAD_VOICE_REJOIN_WINDOW
        runs out. Without this, auto-join only reacts to someone arriving,
        so a room that sat through a network drop lost the bot until
        somebody left and came back.
        """
        for guild_id in list(self._pending_rejoins):
            # Re-read rather than trust the snapshot: a /leave can cancel an
            # entry while an earlier guild's connect is being awaited.
            pending = self._pending_rejoins.get(guild_id)
            if pending is None:
                continue
            try:
                await self._try_rejoin(guild_id, pending, now)
            except Exception:
                # Same reasoning as in _reap_dead_voice: tasks.loop stops for
                # good on most exceptions. The network failures connect()
                # is expected to raise are handled inside; anything else is
                # a bug that retrying every tick would only repeat.
                logger.exception("rejoining voice in guild_id=%s failed", guild_id)
                self._pending_rejoins.pop(guild_id, None)

    async def _try_rejoin(
        self, guild_id: int, pending: PendingRejoin, now: float
    ) -> None:
        """One attempt at a pending rejoin; see _rejoin_reaped_voice."""
        channel = self.bot.get_channel(pending.channel_id)
        # Any of these means the reason to rejoin has gone: the channel was
        # deleted, the bot is already back (an auto-join or /join got there
        # first, and a rejoin would drag it away from where they put it), or
        # the room emptied and idle auto-leave would only walk out again.
        if (
            channel is None
            or channel.guild.voice_client is not None
            or not _has_humans(channel)
        ):
            del self._pending_rejoins[guild_id]
            return
        if now >= pending.deadline:
            logger.info(
                "giving up on rejoining %s in guild_id=%s", channel.name, guild_id
            )
            del self._pending_rejoins[guild_id]
            return
        # Someone else is mid-transition here; connecting alongside them is
        # the race _voice_busy exists to stop. Their outcome decides the
        # next pass: back in voice drops this, still out retries it.
        if guild_id in self._voice_busy:
            return
        self._voice_busy.add(guild_id)
        try:
            logger.info(
                "rejoining %s after dead voice in guild_id=%s",
                channel.name, guild_id,
            )
            vc = await self._connect_voice(
                channel, timeout=DEAD_VOICE_REJOIN_CONNECT_TIMEOUT
            )
            # /leave does not wait on _voice_busy, so it can cancel this
            # entry while the connect is in flight. "Stay out" came last, so
            # it wins: undo the connect while still holding the guild.
            if self._pending_rejoins.pop(guild_id, None) is None:
                logger.info(
                    "/leave ran during rejoin of %s in guild_id=%s; leaving",
                    channel.name, guild_id,
                )
                await self._teardown_voice(vc)
                return
        except (discord.DiscordException, asyncio.TimeoutError, OSError) as exc:
            # The usual cause is the network still being down, so keep the
            # entry and let the next pass try again.
            logger.warning(
                "rejoin of %s in guild_id=%s failed: %s",
                channel.name, guild_id, exc,
            )
            return
        except asyncio.CancelledError:
            # discord.py cancels its own in-flight connector when a channel
            # move or voice-server update lands mid-handshake, and that
            # surfaces here. It is no Exception, so _rejoin_reaped_voice's
            # guard would let it end the tasks.loop for good. Only a
            # cancellation aimed at this task (cog_unload) may propagate.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            logger.warning(
                "rejoin of %s in guild_id=%s was cancelled by discord.py",
                channel.name, guild_id,
            )
            return
        finally:
            self._voice_busy.discard(guild_id)
        # A watched channel should come back with its board. The teardown's
        # leave update normally deleted the old one already, and has been
        # handled by now: discord.py's disconnect() waits for it and
        # dispatches our listener before that wait resumes. With the
        # gateway down as well, though, no update ever arrives and the old
        # board is still on record, so sweep it here rather than leave a
        # dead board beside the new one. A confirmation replayed after this
        # (a late gateway RESUME) would still read as an external
        # disconnect; /join and auto-join replacing a dead client share
        # that hazard.
        if self._is_watched(channel):
            stale = self.boards.pop_guild(guild_id)
            if stale:
                await self._delete_boards(stale)
            await self._post_autojoin_board(channel.guild)

    # -- Voice-state reactions --

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Route every voice-state change to the half that cares about it.

        discord.py funnels all of them through this one listener: the
        bot's own updates drive cleanup after it leaves, everyone else's
        drive auto-join.
        """
        if self.bot.user is not None and member.id == self.bot.user.id:
            await self._handle_own_voice_change(member, before, after)
            return
        joined = await self._maybe_autojoin(member, before, after, time.monotonic())
        # After auto-join, so an arrival that pulls the bot into a channel
        # where others were already waiting still gets its sound -- and
        # before the board, whose page-by-page posting would delay it.
        await self._maybe_play_join_sound(member, before, after)
        if joined:
            await self._post_autojoin_board(member.guild)

    async def _handle_own_voice_change(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Clean up after the bot leaves voice, unless it is coming back.

        A move between channels (after.channel set) changes nothing: the
        bot is still in voice to serve its boards.
        """
        if before.channel is None or after.channel is not None:
            return
        guild = member.guild
        # _teardown_voice drops the mixer first, so one still here means we
        # did not ask for this leave. While the client is registered that is
        # either a kick or discord.py reconnecting, and only the client
        # closing tells them apart: on_voice_client_closed takes it from
        # there. Cleaning up on a reconnect would leave a connected bot that
        # can't play anything.
        if guild.id in self.mixers and guild.voice_client is not None:
            return
        await self._clean_up_after_exit(guild)

    @commands.Cog.listener()
    async def on_voice_client_closed(self, guild: discord.Guild) -> None:
        """Clean up once discord.py discards a client we did not tear down.

        Dispatched by SoundboardVoiceClient. With no mixer left the exit was
        our own teardown, or a connect that never got as far as playing, and
        the bot's leave update covers whatever cleanup that needs.
        """
        if guild.id in self.mixers:
            await self._clean_up_after_exit(guild)

    async def _clean_up_after_exit(self, guild: discord.Guild) -> None:
        """Delete the guild's boards, and mute auto-join if this exit was
        not the bot's own doing.
        """
        guild_id = guild.id
        # _teardown_voice drops the mixer *before* awaiting the disconnect,
        # so a mixer still parked here means this exit did not come from our
        # own teardown: someone hit Disconnect on the bot, the channel was
        # deleted, the bot was removed from the guild, or the voice
        # connection failed terminally. Discord does not say which, so treat
        # them all as deliberate — mute rather than bounce straight back
        # into a channel something just ejected us from — and clean up the
        # mixer no teardown got to.
        #
        # The voice client itself is left to discord.py: it handles this same
        # update in a task of its own and force-disconnects and deregisters
        # the client. A disconnect from here would race that, and would sit
        # out its 30s wait for a confirmation Discord already sent. The rare
        # client discord.py fails to clear is caught by _reap_dead_voice.
        stray = self.mixers.pop(guild_id, None)
        if stray is not None:
            stray.stop()
            stray.cleanup()
            self._mute_autojoin(guild, time.monotonic())
            logger.info(
                "voice ended outside teardown in guild_id=%s; "
                "muting auto-join", guild_id,
            )
        boards = self.boards.pop_guild(guild_id)
        if boards:
            logger.info(
                "left voice in guild_id=%s; deleting %d board(s)",
                guild_id, len(boards),
            )
            await self._delete_boards(boards)

    # -- Join sounds --

    def _join_sound_tag(self, member: discord.Member) -> str | None:
        """The JOIN_SOUNDS tag for `member`, matched by username or id."""
        for ref, tag in config.JOIN_SOUNDS.items():
            if _matches_ref(ref, member.id, member.name):
                return tag
        return None

    async def _maybe_play_join_sound(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Announce a JOIN_SOUNDS member with a random sound of their tag.

        Only when they arrive in the bot's own channel and another human is
        already there: walking into an empty room has nobody to announce to.
        Fires on every arrival, so hopping out and back in replays it.
        """
        if member.bot:
            return
        channel = after.channel
        if channel is None or channel == before.channel:
            return
        tag = self._join_sound_tag(member)
        if tag is None:
            return
        # Re-read where they are now: an auto-join just ahead of this can
        # take seconds, and they may have left again in the meantime.
        if member.voice is None or member.voice.channel != channel:
            return
        # A voice client still mid-handshake (another arrival's auto-join)
        # counts as not there yet; that arrival simply goes unannounced.
        vc = member.guild.voice_client
        if vc is None or not vc.is_connected() or vc.channel != channel:
            return
        if not any(not m.bot and m.id != member.id for m in channel.members):
            return
        sounds = self.store.list_sounds(tag=tag)
        if not sounds:
            logger.info("no sounds tagged %r for %s's join sound", tag, member)
            return
        name, _ = random.choice(sounds)
        error = await self._start_playback(vc, name)
        if error is not None:
            logger.info("join sound for %s skipped: %s", member, error)
            return
        logger.info("join sound=%s for %s in %s", name, member, channel.name)

    # -- Auto-join --

    def _mute_autojoin(self, guild: discord.Guild, now: float) -> None:
        """Hold auto-join off in `guild` for AUTO_JOIN_COOLDOWN seconds.

        A no-op when the cooldown is 0, and when `guild` is not the one
        auto-join covers: /leave runs on every server, and a deadline for a
        guild that can never auto-join would sit there unread forever, since
        _autojoin_muted only ever prunes the guild it is asked about.
        """
        if config.AUTO_JOIN_COOLDOWN <= 0 or not self._is_autojoin_guild(guild):
            return
        self._autojoin_muted_until[guild.id] = now + config.AUTO_JOIN_COOLDOWN

    def _unmute_autojoin(self, guild_id: int) -> None:
        """Re-arm auto-join in `guild_id` now, whatever time was left."""
        self._autojoin_muted_until.pop(guild_id, None)

    def _autojoin_muted(self, guild_id: int, now: float) -> bool:
        """Whether auto-join is still muted in `guild_id`, pruning if not."""
        until = self._autojoin_muted_until.get(guild_id)
        if until is None:
            return False
        if now >= until:
            del self._autojoin_muted_until[guild_id]
            return False
        return True

    def _is_autojoin_guild(self, guild: discord.Guild) -> bool:
        """Whether auto-join is turned on and covers `guild`.

        Either setting left empty disables the feature: a channel list with
        no guild scope is ambiguous, not a licence to join every server.
        """
        if not config.AUTO_JOIN_GUILD or not config.AUTO_JOIN_CHANNELS:
            return False
        return _matches_ref(config.AUTO_JOIN_GUILD, guild.id, guild.name)

    def _is_watched(self, channel: discord.abc.GuildChannel) -> bool:
        """Whether `channel` is one of the auto-join channels."""
        if not self._is_autojoin_guild(channel.guild):
            return False
        return any(
            _matches_ref(ref, channel.id, channel.name)
            for ref in config.AUTO_JOIN_CHANNELS
        )

    async def _maybe_autojoin(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
        now: float,
    ) -> bool:
        """Join a watched voice channel the moment a human lands in it.

        Returns True when this arrival connected the bot, so the caller can
        follow up with the auto-join board.

        `now` is monotonic time, passed in (rather than read here) so tests
        can drive the mute window explicitly, as _disconnect_if_idle does.

        The bot stays put if it is already in voice in that guild: chasing
        the newest arrival would yank it away from whoever is mid-session
        in another channel.
        """
        if member.bot:
            return False
        channel = after.channel
        # Mutes, deafens and go-live all fire with the channel unchanged;
        # none of them is an arrival.
        if channel is None or channel == before.channel:
            return False
        if not self._is_watched(channel):
            return False
        guild = member.guild
        # Deliberately `is not None`, not the is_connected() this file uses
        # elsewhere: discord.py registers the voice client before the
        # handshake finishes, and that window is exactly when a second
        # arrival has to be turned away. is_connected() would reopen the
        # double-connect race. The one exception is a client not connected
        # for longer than any handshake or reconnect takes: that is a
        # leftover, and honouring it would block auto-join for good.
        vc = guild.voice_client
        if vc is not None and not self._voice_is_dead(vc, now):
            return False
        if self._autojoin_muted(guild.id, now):
            return False
        if guild.id in self._voice_busy:
            return False
        self._voice_busy.add(guild.id)
        try:
            # Inside the busy guard: a forced disconnect can await
            # Discord's confirmation, and a second arrival in that window
            # must not tear down and connect alongside this one.
            if vc is not None:
                await self._teardown_voice(vc, force=True)
            logger.info(
                "auto-joining %s for %s in guild_id=%s",
                channel.name, member, guild.id,
            )
            await self._connect_voice(channel)
        except (discord.DiscordException, asyncio.TimeoutError, OSError) as exc:
            # connect() fails for reasons outside the bot's control: no
            # Connect permission, a full channel, a handshake that times
            # out. Raising here would only print a traceback per arrival,
            # so log the cause and let the next arrival retry.
            logger.warning(
                "auto-join of %s in guild_id=%s failed: %s",
                channel.name, guild.id, exc,
            )
            return False
        finally:
            self._voice_busy.discard(guild.id)
        return True

    async def _post_autojoin_board(self, guild: discord.Guild) -> None:
        """Post the full board to AUTO_JOIN_BOARD_CHANNEL, as if someone
        had run /board there.

        Recorded in self.boards like any /board, so leaving voice deletes it
        and each auto-join starts from one fresh board rather than a pile.
        Failures are logged, not raised: the bot is already in voice and
        working, and a missing board is not worth a listener traceback.
        """
        ref = config.AUTO_JOIN_BOARD_CHANNEL
        if not ref:
            return
        channel = next(
            (c for c in guild.text_channels if _matches_ref(ref, c.id, c.name)),
            None,
        )
        if channel is None:
            logger.warning(
                "auto-join board channel %r not found in guild_id=%s", ref, guild.id
            )
            return
        sounds = self.store.list_sounds()
        if not sounds:
            return
        try:
            for embed, view in self._board_pages(sounds):
                message = await channel.send(embed=embed, view=view)
                # The send is a yield point: if the bot left voice meanwhile,
                # the leave cleanup has already run and would never see
                # this board, so delete it now rather than record a page of
                # dead buttons nothing will clean up.
                if guild.id not in self.mixers:
                    await self._delete_boards([(channel.id, message.id)])
                    return
                self.boards.add(guild.id, channel_id=channel.id, message_id=message.id)
        except discord.HTTPException as exc:
            # Typically Forbidden: no Send Messages or Embed Links there.
            logger.warning(
                "could not post auto-join board in %s (guild_id=%s): %s",
                channel.name, guild.id, exc,
            )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # on_ready repeats on every gateway reconnect; purge once per process.
        if not self._orphans_purged:
            self._orphans_purged = True
            await self._purge_orphaned_boards()

    async def _purge_orphaned_boards(self) -> None:
        """Delete boards left behind by a previous process.

        At startup the bot isn't in voice and BoardView isn't persistent,
        so every board still on record is dead.
        """
        boards = self.boards.pop_all()
        if boards:
            logger.info("deleting %d board(s) orphaned by restart", len(boards))
            await self._delete_boards(boards)

    async def _delete_boards(self, boards: list[BoardRef]) -> None:
        # Delete via the bot token, not the interaction webhook: followup
        # tokens expire after 15 minutes, far sooner than boards do.
        for channel_id, message_id in boards:
            message = self.bot.get_partial_messageable(channel_id).get_partial_message(
                message_id
            )
            try:
                await message.delete()
            except discord.NotFound:
                pass  # someone already deleted it by hand
            except discord.HTTPException as exc:
                logger.warning(
                    "could not delete board message %s in channel %s: %s",
                    message_id, channel_id, exc,
                )

    # -- Playback helpers --

    def _ensure_voice(self, interaction: discord.Interaction) -> discord.VoiceClient:
        """Return the live voice client, or raise ValueError with a
        user-facing reason.

        Beyond "is the bot connected?", the invoking user must be in the
        bot's own voice channel (issue #17) — same rule as Discord's native
        soundboard. Otherwise anyone in the guild could remote-spam sounds
        from a text channel at whoever is actually sitting in voice.
        """
        vc = interaction.guild.voice_client
        if not vc or not vc.is_connected():
            raise ValueError("Bot is not in a voice channel. Use `/join` first.")
        user_voice = getattr(interaction.user, "voice", None)
        user_channel = user_voice.channel if user_voice else None
        if user_channel is None:
            raise ValueError("You need to be in a voice channel to play sounds.")
        if user_channel != vc.channel:
            raise ValueError(
                f"You need to be in #{vc.channel.name} to play sounds — "
                f"you're in #{user_channel.name}."
            )
        return vc

    async def _start_playback(self, vc: discord.VoiceClient, name: str) -> str | None:
        """Decode `name` and feed it to the live mixer.

        Returns None on success, or a short user-facing failure reason.
        Shared core between interaction-driven playback (_play_sound turns
        the reason into an ephemeral reply) and reaction-triggered playback
        (which logs the reason and stays silent, per issue #9).
        """
        entry = self.store.get(name)
        if not entry:
            return f"Sound **{name}** not found."

        # First play for a file pays the ffmpeg decode cost; every subsequent
        # press is an in-memory slice. Done via to_thread so a cold miss
        # doesn't block the event loop.
        try:
            pcm_bytes = await asyncio.to_thread(self.pcm_cache.get, entry["file"])
        except ValueError as exc:
            logger.warning("decode failed for %s: %s", name, exc)
            return f"Failed to decode **{name}**."

        # The to_thread await above is a yield point: a concurrent /leave can
        # tear down the mixer and disconnect the voice client before we get
        # back here. Look the mixer up only now — otherwise we'd silently
        # drop the sound and leak an orphan mixer.
        mixer = self.mixers.get(vc.guild.id)
        if mixer is None or not vc.is_connected():
            logger.info("voice torn down during decode, dropping sound=%s", name)
            return "Voice connection lost while loading sound."
        # discord.py's audio thread can give up during a reconnect, leaving a
        # connected client that nothing is playing through. stop() clears the
        # dead thread, which discord.py still counts as playing.
        if mixer.stopped:
            logger.info(
                "audio thread ended in guild_id=%s; restarting it", vc.guild.id
            )
            vc.stop()
            mixer = self._start_mixer(vc, vc.guild.id)

        mixer.add(CachedPCMSource(pcm_bytes))
        self.store.increment_play_count(name)
        return None

    async def _play_sound(
        self, interaction: discord.Interaction, name: str, *, suppress_reply: bool = False
    ) -> None:
        try:
            vc = self._ensure_voice(interaction)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        error = await self._start_playback(vc, name)
        if error is not None:
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(error, ephemeral=True)
                except discord.HTTPException:
                    logger.warning(
                        "failed to send error reply for sound=%s: %s", name, error
                    )
            return

        logger.info(
            "play sound=%s user=%s guild=%s channel=%s",
            name,
            interaction.user,
            interaction.guild,
            getattr(interaction.user.voice, "channel", None),
        )
        if not suppress_reply:
            await interaction.response.send_message(
                f"Playing **{name}**", ephemeral=True
            )

    # -- Reaction-triggered playback (issue #9) --

    @commands.Cog.listener()
    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        """Play the bound sound when a bound emoji reaction is added.

        Every early-out is silent by design (issue #9): reactions carry no
        interaction to reply to, and a binding miss is the overwhelmingly
        common case — most reactions have nothing to do with the bot.
        """
        if payload.guild_id is None:
            return
        # Fail closed while the user cache is unpopulated: better to drop a
        # reaction during the not-ready window than let the bot's own
        # reaction self-trigger playback.
        if self.bot.user is None or payload.user_id == self.bot.user.id:
            return
        name = self.store.get_emoji_binding(
            payload.guild_id, normalize_emoji_key(str(payload.emoji))
        )
        if name is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        vc = guild.voice_client if guild is not None else None
        if vc is None or not vc.is_connected() or payload.guild_id not in self.mixers:
            return  # bot not in voice -> ignore silently
        # Same-VC gate (issue #17), silent like every other reaction-path
        # miss. channel.members is voice-state-cache backed, so it lists
        # exactly who is sitting in the bot's channel right now.
        if not any(m.id == payload.user_id for m in vc.channel.members):
            return
        error = await self._start_playback(vc, name)
        if error is not None:
            logger.info(
                "reaction play failed sound=%s guild_id=%s: %s",
                name, payload.guild_id, error,
            )
            return
        logger.info(
            "play sound=%s trigger=reaction emoji=%s user_id=%s guild_id=%s",
            name, payload.emoji, payload.user_id, payload.guild_id,
        )

    # -- Sound name autocomplete --

    async def _sound_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        # If a tag was already typed in the same interaction, restrict to sounds
        # carrying that tag. Namespace returns None (not AttributeError) for
        # absent options, so commands without a `tag` field fall through cleanly.
        tag = getattr(interaction.namespace, "tag", None)
        if tag:
            tagged = {n for n, _ in self.store.list_sounds(tag=tag)}
            matches = [(n, e) for n, e in self.store.search(current) if n in tagged]
        else:
            matches = self.store.search(current)
        return [
            app_commands.Choice(name=n, value=n) for n, _ in matches[:25]
        ]

    # -- Tag autocomplete --

    async def _global_tag_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete from the global set of tags currently in use."""
        current_lower = current.lower()
        matches = [t for t, _ in self.store.global_tags() if current_lower in t]
        return [app_commands.Choice(name=t, value=t) for t in matches[:25]]

    async def _sound_tag_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete tags actually present on the currently-typed sound.

        Reads the `sound` option from the same interaction's namespace.
        """
        sound_name = getattr(interaction.namespace, "sound", None)
        if not sound_name:
            return []
        try:
            tags = self.store.list_tags(sound_name)
        except KeyError:
            return []
        current_lower = current.lower()
        matches = [t for t in tags if current_lower in t]
        return [app_commands.Choice(name=t, value=t) for t in matches[:25]]

    # -- Commands --

    @app_commands.command(name="play", description="Play a sound")
    @app_commands.describe(name="Sound name", tag="Optional tag filter for autocomplete")
    @app_commands.autocomplete(name=_sound_autocomplete, tag=_global_tag_autocomplete)
    @_admin_check()
    async def play(
        self,
        interaction: discord.Interaction,
        name: str,
        tag: str | None = None,
    ) -> None:
        # `tag` is intentionally consumed only by _sound_autocomplete via
        # interaction.namespace.tag — it scopes the name autocomplete to
        # sounds carrying that tag. The function body never reads it; the
        # explicit `del` keeps a future maintainer from helpfully removing
        # the parameter and breaking the autocomplete coupling.
        del tag
        await self._play_sound(interaction, name)

    @app_commands.command(name="random", description="Play a random sound")
    @app_commands.describe(
        category="Optional category filter",
        tag="Optional tag filter",
    )
    @app_commands.autocomplete(tag=_global_tag_autocomplete)
    @_admin_check()
    async def random_sound(
        self,
        interaction: discord.Interaction,
        category: str | None = None,
        tag: str | None = None,
    ) -> None:
        sounds = self.store.list_sounds(category=category, tag=tag)
        if not sounds:
            await interaction.response.send_message(
                "No sounds found.", ephemeral=True
            )
            return
        name, _ = random.choice(sounds)
        await self._play_sound(interaction, name)

    @app_commands.command(name="volume", description="Set playback volume (0-100)")
    @app_commands.describe(level="Volume percentage (0-100)")
    @_admin_check()
    async def volume(self, interaction: discord.Interaction, level: int) -> None:
        if not 0 <= level <= 100:
            await interaction.response.send_message(
                "Volume must be between 0 and 100.", ephemeral=True
            )
            return
        self.volume = level / 100.0
        # Volume is one global knob. Each mixer holds its own copy so
        # read() can apply it without reaching back into the cog per frame.
        for mixer in self.mixers.values():
            mixer.volume = self.volume
        await interaction.response.send_message(f"Volume set to **{level}%**.")

    # -- Board --

    @app_commands.command(name="board", description="Show sound button board")
    @app_commands.describe(tag="Optional tag filter")
    @app_commands.autocomplete(tag=_global_tag_autocomplete)
    @_admin_check()
    async def board(
        self, interaction: discord.Interaction, tag: str | None = None
    ) -> None:
        sounds = self.store.list_sounds(tag=tag)
        if not sounds:
            await interaction.response.send_message(
                "No sounds in the library.", ephemeral=True
            )
            return
        # Defer so we can send multiple followup messages, one per board chunk.
        await interaction.response.defer()
        for embed, view in self._board_pages(sounds):
            await self._send_board(interaction, embed, view)

    async def _send_board(
        self,
        interaction: discord.Interaction,
        embed: discord.Embed,
        view: "BoardView",
    ) -> None:
        """Post one board message and record it for deletion when the bot
        leaves voice. The interaction must already be deferred."""
        message = await interaction.followup.send(embed=embed, view=view)
        if interaction.guild_id is not None:
            self.boards.add(
                interaction.guild_id,
                channel_id=interaction.channel_id,
                message_id=message.id,
            )

    async def _send_ranked_board(
        self,
        interaction: discord.Interaction,
        title: str,
        ranked: list[tuple[str, str]],
    ) -> None:
        """Post a numbered list of (sound name, detail) with play buttons."""
        await interaction.response.defer()
        lines = [
            f"{idx}. `{name}` — {detail}"
            for idx, (name, detail) in enumerate(ranked, start=1)
        ]
        embed = discord.Embed(title=title, description="\n".join(lines))
        await self._send_board(interaction, embed, BoardView(self, ranked))

    @app_commands.command(
        name="recent", description="Show the 10 most recently added sounds"
    )
    @_admin_check()
    async def recent(self, interaction: discord.Interaction) -> None:
        recent = self.store.recent_sounds()
        if not recent:
            await interaction.response.send_message(
                "No sounds in the library.", ephemeral=True
            )
            return
        await self._send_ranked_board(
            interaction,
            "Recently Added Sounds",
            [
                (name, discord.utils.format_dt(added, style="R"))
                for name, added in recent
            ],
        )

    @app_commands.command(
        name="popular", description="Show the 10 most played sounds"
    )
    @_admin_check()
    async def popular(self, interaction: discord.Interaction) -> None:
        _, top = self.store.play_stats()
        if not top:
            await interaction.response.send_message(
                "No plays recorded yet.", ephemeral=True
            )
            return
        await self._send_ranked_board(
            interaction,
            "Most Popular Sounds",
            [(name, _format_plays(count)) for name, count in top],
        )

    def _board_pages(self, sounds) -> list[tuple[discord.Embed, "BoardView"]]:
        """One (embed, view) per board message, SOUNDS_PER_BOARD buttons each."""
        pages = paginate(sounds, per_page=SOUNDS_PER_BOARD)
        return [
            (
                discord.Embed(
                    title="Soundboard" if len(pages) == 1 else f"Soundboard ({idx}/{len(pages)})",
                ),
                BoardView(self, page_sounds),
            )
            for idx, page_sounds in enumerate(pages, start=1)
        ]

    # -- CRUD commands --

    @app_commands.command(name="addsound", description="Add a new sound")
    @app_commands.describe(
        name="Sound name",
        file="Audio file to upload",
        category="Optional category",
        tags="Optional comma-separated tags (e.g. meme,funny,dave)",
    )
    @_admin_check()
    async def addsound(
        self,
        interaction: discord.Interaction,
        name: str,
        file: discord.Attachment,
        category: str | None = None,
        tags: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        # Shared pre-save checks (same as the web upload route): validate
        # name/tags, explain name collisions, and refuse any destination
        # file that's already taken — all before any bytes are downloaded.
        try:
            dest, tag_list = precheck_upload(
                self.store,
                config.SOUNDS_DIR,
                name=name,
                tags=tags,
                filename=file.filename,
                markdown=True,
            )
        except UploadRejected as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        # Auto-tag with the guild so the new sound shows up on this
        # server's tag-filtered board immediately. Same convention as
        # /importsounds; explicit user tags ride along unchanged.
        if interaction.guild is not None:
            try:
                guild_tag = SoundStore.sanitize_tag(interaction.guild.name)
                if guild_tag not in tag_list:
                    tag_list.append(guild_tag)
            except ValueError:
                logger.warning(
                    "guild name %r could not be sanitized into a tag; "
                    "sound will be added without the guild auto-tag",
                    interaction.guild.name,
                )
        # Atomically claim the file: the web panel uploads on other
        # threads, so another upload with the same filename can pass the
        # same checks before either one writes.
        try:
            reserve_upload_path(dest)
        except UploadRejected as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        try:
            await file.save(dest)
        except BaseException:
            # We own dest (reserved above); don't orphan a partial file
            # that the next scan_folder would register as a broken sound.
            dest.unlink(missing_ok=True)
            raise
        try:
            # Shared ingest pipeline (video-extract, validate, normalize,
            # cache-invalidate, register) — same code path as the web
            # panel's upload route. to_thread keeps the ffmpeg subprocess
            # work off the event loop. On ValueError the pipeline has
            # already unlinked dest, which is safe: we reserved it.
            dest, gain, trimmed_from = await asyncio.to_thread(
                process_upload,
                dest,
                store=self.store,
                pcm_cache=self.pcm_cache,
                name=name,
                category=category,
                tags=tag_list,
                uploaded_by=str(interaction.user),
                max_duration=config.MAX_DURATION,
                target_lufs=config.TARGET_LUFS,
            )
            # Single save after the batch — add_tag mutates only in-memory state.
            self.store.save()
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        msg = f"Added sound **{name}**."
        if trimmed_from is not None:
            msg += (
                f" Trimmed to the first {config.MAX_DURATION:.1f}s"
                f" (was {trimmed_from:.1f}s)."
            )
        if gain is not None:
            msg += f" Normalized {gain:+.1f} dB."
        if tag_list:
            msg += f" Tagged: {', '.join(f'`{t}`' for t in tag_list)}."
        await interaction.followup.send(msg)

    @app_commands.command(name="removesound", description="Remove a sound")
    @app_commands.describe(name="Sound name")
    @app_commands.autocomplete(name=_sound_autocomplete)
    @_admin_check()
    async def removesound(
        self, interaction: discord.Interaction, name: str
    ) -> None:
        entry = self.store.get(name)
        try:
            self.store.remove(name)
            self.store.save()
        except KeyError:
            await interaction.response.send_message(
                f"Sound **{name}** not found.", ephemeral=True
            )
            return
        # Drop any cached PCM so a re-add under the same filename doesn't
        # serve stale bytes. `entry` was fetched before remove(), so we
        # still have the path even though the store entry is gone.
        if entry is not None:
            self.pcm_cache.invalidate(entry["file"])
        await interaction.response.send_message(f"Removed sound **{name}**.")

    @app_commands.command(name="renamesound", description="Rename a sound")
    @app_commands.describe(old="Current name", new="New name")
    @app_commands.autocomplete(old=_sound_autocomplete)
    @_admin_check()
    async def renamesound(
        self, interaction: discord.Interaction, old: str, new: str
    ) -> None:
        # No pcm_cache interaction needed: store.rename swaps the dict key
        # in metadata but leaves the file on disk at the same path, and the
        # cache is keyed by file path. The same bytes are still correct
        # under the new name.
        try:
            self.store.rename(old, new)
            self.store.save()
        except (KeyError, ValueError) as exc:
            await interaction.response.send_message(user_message(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Renamed **{old}** to **{new}**."
        )

    @app_commands.command(
        name="importsounds",
        description="Import sounds from Discord's built-in soundboard",
    )
    @_admin_check()
    async def importsounds(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send(
                "This command can only be used in a server.", ephemeral=True
            )
            return

        # Sanitize the guild name once — this is the auto-tag we apply to
        # every imported AND every pre-existing sound matched on re-import.
        try:
            guild_tag = SoundStore.sanitize_tag(guild.name)
        except ValueError:
            guild_tag = None
            logger.warning(
                "guild name %r could not be sanitized into a tag; importing without auto-tag",
                guild.name,
            )

        try:
            sounds = await guild.fetch_soundboard_sounds()
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Failed to fetch soundboard sounds: {exc}", ephemeral=True
            )
            return

        if not sounds:
            await interaction.followup.send(
                "No sounds found in Discord's soundboard.", ephemeral=True
            )
            return

        imported = []
        tagged_existing = []
        already_tagged = []
        file_conflict = []
        path_conflict = []
        failed = []
        for sound in sounds:
            try:
                key = SoundStore.sanitize_name(sound.name)
            except ValueError:
                key = f"sound_{sound.id}"
            existing_entry = self.store.get(key)
            dest = config.SOUNDS_DIR / f"{key}.ogg"
            bucket = classify_import_sound(
                existing_entry, dest.exists(), guild_tag
            )
            if bucket == "tagged_existing":
                self.store.add_tag(key, guild_tag)
                tagged_existing.append(key)
                continue
            if bucket == "already_tagged":
                already_tagged.append(key)
                continue
            if bucket == "file_conflict":
                file_conflict.append(key)
                continue
            # bucket == "needs_download". Even though `key` doesn't have a
            # store entry, the dest path could still be owned by an entry
            # under a different name (dangling pointer, manual JSON edit,
            # etc.). Don't silently overwrite — same guard addsound uses.
            other_owner = self.store.find_by_path(dest)
            if other_owner is not None:
                path_conflict.append(f"{key} (owned by '{other_owner}')")
                continue
            # Claim the file atomically: a web upload with the same
            # filename can land between classification and the download.
            try:
                reserve_upload_path(dest)
            except UploadRejected:
                file_conflict.append(key)
                continue
            try:
                try:
                    await sound.save(dest)
                except BaseException:
                    # We reserved dest, so it's ours to drop on any
                    # failure, including ones the per-sound handler below
                    # doesn't catch (cancellation, unexpected errors) that
                    # would otherwise leave the placeholder blocking the
                    # filename.
                    dest.unlink(missing_ok=True)
                    raise
                # Same ingest pipeline as /addsound — imported soundboard
                # sounds arrive at whatever level they were uploaded to
                # Discord at, so they get the same validation and
                # upload-time normalization.
                await asyncio.to_thread(
                    process_upload,
                    dest,
                    store=self.store,
                    pcm_cache=self.pcm_cache,
                    name=key,
                    category=DISCORD_IMPORT_CATEGORY,
                    tags=[guild_tag] if guild_tag else [],
                    uploaded_by=str(interaction.user),
                    max_duration=config.MAX_DURATION,
                    target_lufs=config.TARGET_LUFS,
                )
                imported.append(key)
            except (discord.HTTPException, ValueError, OSError) as exc:
                dest.unlink(missing_ok=True)
                failed.append(f"{key}: {exc}")
                logger.warning("Failed to import soundboard sound %s: %s", key, exc)

        if imported or tagged_existing:
            self.store.save()
        parts = [f"**Imported {len(imported)}** sound(s)."]
        if guild_tag:
            parts[0] += f" Auto-tag: `{guild_tag}`."
        if tagged_existing:
            names = ", ".join(tagged_existing)
            parts.append(
                f"Tagged existing {len(tagged_existing)}: {names}"
            )
        if already_tagged:
            names = ", ".join(already_tagged)
            parts.append(
                f"Already tagged {len(already_tagged)}: {names}"
            )
        if file_conflict:
            names = ", ".join(file_conflict)
            parts.append(
                f"File conflict {len(file_conflict)} (a different file with that name exists on disk): {names}"
            )
        if path_conflict:
            names = ", ".join(path_conflict)
            parts.append(
                f"Path conflict {len(path_conflict)} (another sound entry already owns that file): {names}"
            )
        if failed:
            parts.append(f"Failed {len(failed)}: {', '.join(failed)}")
        msg = "\n".join(parts)
        if len(msg) > _MAX_SUMMARY_LENGTH:
            msg = msg[:_MAX_SUMMARY_LENGTH] + "\n... (truncated)"
        await interaction.followup.send(msg, ephemeral=True)

    @app_commands.command(name="listsounds", description="List all sounds")
    @app_commands.describe(
        category="Optional category filter",
        page="Page number (default 1)",
    )
    @_admin_check()
    async def listsounds(
        self,
        interaction: discord.Interaction,
        category: str | None = None,
        page: int = 1,
    ) -> None:
        sounds = self.store.list_sounds(category=category)
        if not sounds:
            await interaction.response.send_message(
                "No sounds found.", ephemeral=True
            )
            return
        pages = paginate(sounds, per_page=20)
        # Clamp page to valid range
        page_idx = max(0, min(page - 1, len(pages) - 1))
        lines = []
        for name, entry in pages[page_idx]:
            cat = entry.get("category") or "\u2014"
            plays = entry.get("play_count", 0)
            lines.append(f"`{name}` | {cat} | {plays} plays")
        embed = discord.Embed(
            title="Sound Library",
            description="\n".join(lines),
        )
        embed.set_footer(text=f"Page {page_idx + 1} of {len(pages)}")
        await interaction.response.send_message(embed=embed)

    # -- /tag commands --

    @tag_group.command(name="add", description="Add a tag to a sound")
    @app_commands.describe(sound="Sound name", tag="Tag to add")
    @app_commands.autocomplete(sound=_sound_autocomplete, tag=_global_tag_autocomplete)
    @_admin_check()
    async def tag_add(
        self, interaction: discord.Interaction, sound: str, tag: str
    ) -> None:
        try:
            self.store.add_tag(sound, tag)
            self.store.save()
        except KeyError:
            await interaction.response.send_message(
                f"Sound **{sound}** not found.", ephemeral=True
            )
            return
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Tagged **{sound}** with `{tag}`.", ephemeral=True
        )

    @tag_group.command(name="remove", description="Remove a tag from a sound")
    @app_commands.describe(sound="Sound name", tag="Tag to remove")
    @app_commands.autocomplete(sound=_sound_autocomplete, tag=_sound_tag_autocomplete)
    @_admin_check()
    async def tag_remove(
        self, interaction: discord.Interaction, sound: str, tag: str
    ) -> None:
        try:
            self.store.remove_tag(sound, tag)
            self.store.save()
        except (KeyError, ValueError) as exc:
            # remove_tag raises KeyError when the sound doesn't exist and
            # ValueError when the tag isn't on the sound.
            await interaction.response.send_message(user_message(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Removed `{tag}` from **{sound}**.", ephemeral=True
        )

    @tag_group.command(
        name="list", description="List tags on a sound, or all tags globally"
    )
    @app_commands.describe(sound="Optional sound name; omit to list all tags")
    @app_commands.autocomplete(sound=_sound_autocomplete)
    @_admin_check()
    async def tag_list(
        self, interaction: discord.Interaction, sound: str | None = None
    ) -> None:
        if sound is not None:
            try:
                tags = self.store.list_tags(sound)
            except KeyError:
                await interaction.response.send_message(
                    f"Sound **{sound}** not found.", ephemeral=True
                )
                return
            if not tags:
                await interaction.response.send_message(
                    f"**{sound}** has no tags.", ephemeral=True
                )
                return
            tag_str = ", ".join(f"`{t}`" for t in tags)
            await interaction.response.send_message(
                f"Tags on **{sound}**: {tag_str}", ephemeral=True
            )
            return

        # Global listing
        all_tags = self.store.global_tags()
        if not all_tags:
            await interaction.response.send_message(
                "No tags in the library yet.", ephemeral=True
            )
            return
        lines = [f"`{t}` ({n})" for t, n in all_tags]
        embed = discord.Embed(
            title="Tags",
            description="\n".join(lines),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # -- Stats --

    @app_commands.command(
        name="stats", description="Sound library statistics"
    )
    @_admin_check()
    async def stats(self, interaction: discord.Interaction) -> None:
        total, top = self.store.play_stats()
        sound_count = len(self.store.list_sounds())
        if total == 0:
            await interaction.response.send_message(
                "No plays recorded yet.", ephemeral=True
            )
            return
        lines = [
            f"{idx}. `{name}` — {_format_plays(count)}"
            for idx, (name, count) in enumerate(top, start=1)
        ]
        embed = discord.Embed(
            title="Most Played Sounds",
            description="\n".join(lines),
        )
        embed.set_footer(
            text=f"{sound_count} sounds • {total} total plays"
        )
        await interaction.response.send_message(embed=embed)

    # -- Emoji binding commands (issue #9) --

    async def _bound_emoji_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete /unbindemoji from this guild's current bindings.

        Choices display as "emoji → sound" but the submitted value is the
        bare emoji key, matching what unbind_emoji expects.
        """
        if interaction.guild is None:
            return []
        current_lower = current.lower()
        return [
            app_commands.Choice(name=f"{emoji} → {sound}", value=emoji)
            for emoji, sound in self.store.list_emoji_bindings(interaction.guild.id)
            if current_lower in sound or current_lower in emoji
        ][:25]

    @app_commands.command(
        name="bindemoji",
        description="Bind an emoji so reacting with it plays a sound",
    )
    @app_commands.describe(
        sound="Sound to play",
        emoji="Emoji to bind (standard or this server's custom emoji)",
    )
    @app_commands.autocomplete(sound=_sound_autocomplete)
    @app_commands.guild_only()
    @_admin_check()
    async def bindemoji(
        self, interaction: discord.Interaction, sound: str, emoji: str
    ) -> None:
        try:
            emoji_key = parse_emoji_key(emoji)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        try:
            previous = self.store.bind_emoji(interaction.guild.id, emoji_key, sound)
            self.store.save()
        except KeyError:
            await interaction.response.send_message(
                f"Sound **{sound}** not found.", ephemeral=True
            )
            return
        if previous is not None and previous != sound.lower():
            msg = f"Rebound {emoji_key} from **{previous}** to **{sound.lower()}**."
        else:
            msg = (
                f"Bound {emoji_key} to **{sound.lower()}**. "
                "Reacting with it on any message plays the sound."
            )
        await interaction.response.send_message(msg)

    @app_commands.command(
        name="unbindemoji", description="Remove an emoji-to-sound binding"
    )
    @app_commands.describe(emoji="Bound emoji to remove")
    @app_commands.autocomplete(emoji=_bound_emoji_autocomplete)
    @app_commands.guild_only()
    @_admin_check()
    async def unbindemoji(
        self, interaction: discord.Interaction, emoji: str
    ) -> None:
        # Unlike bind, a parse failure falls back to the raw string: an
        # already-stored binding must always be removable, even if the
        # shape heuristic tightens later and would no longer accept its key.
        try:
            emoji_key = parse_emoji_key(emoji)
        except ValueError:
            emoji_key = normalize_emoji_key(emoji.strip())
        try:
            sound = self.store.unbind_emoji(interaction.guild.id, emoji_key)
            self.store.save()
        except KeyError as exc:
            await interaction.response.send_message(user_message(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Unbound {emoji_key} (was **{sound}**)."
        )

    @app_commands.command(
        name="listbindings",
        description="List this server's emoji-to-sound bindings",
    )
    @app_commands.guild_only()
    @_admin_check()
    async def listbindings(self, interaction: discord.Interaction) -> None:
        bindings = self.store.list_emoji_bindings(interaction.guild.id)
        if not bindings:
            await interaction.response.send_message(
                "No emoji bindings yet. Use `/bindemoji` to create one.",
                ephemeral=True,
            )
            return
        lines = [f"{emoji} → **{sound}**" for emoji, sound in bindings]
        embed = discord.Embed(
            title="Emoji Bindings",
            description="\n".join(lines),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


class BoardView(discord.ui.View):
    def __init__(self, cog: Soundboard, sounds) -> None:
        # timeout=None: buttons stay active until the bot restarts. Views aren't
        # persistent, so boards go dead on restart — which is why the cog
        # deletes every recorded board at startup (_purge_orphaned_boards).
        super().__init__(timeout=None)
        self.cog = cog
        for name, _ in sounds:
            btn = discord.ui.Button(label=name, style=discord.ButtonStyle.primary)
            btn.callback = self._make_callback(name)
            self.add_item(btn)

    def _make_callback(self, name: str):
        async def callback(interaction: discord.Interaction):
            await self.cog._play_sound(interaction, name, suppress_reply=True)
            if not interaction.response.is_done():
                await interaction.response.defer()

        return callback


async def sync_guild_commands(
    tree: app_commands.CommandTree, guild: discord.abc.Snowflake
) -> None:
    """Copy the global command set into one guild and push it.

    Guild-scoped syncs take effect immediately, unlike global syncs which can
    take up to an hour to propagate. This is what makes the bot's commands show
    up in a server the moment it is present there — at startup and the instant
    the bot is invited to a new server (see ``on_guild_join``).
    """
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)


async def deploy_commands(
    tree: app_commands.CommandTree,
    http: "discord.http.HTTPClient",
    application_id: int,
    guilds: "list[discord.abc.Snowflake]",
) -> None:
    """Make commands available instantly across every connected guild.

    Each guild is synced individually (instant), then any leftover *global*
    registrations are deleted so commands don't appear twice. The global wipe
    goes through the HTTP layer rather than ``tree.clear_commands(guild=None)``
    on purpose: clearing the in-memory global tree would leave
    ``copy_global_to`` with nothing to copy for guilds joined later at runtime.
    This deletes Discord's global copies while keeping the in-memory command
    set intact so ``sync_guild_commands`` keeps working for future joins.
    """
    for guild in guilds:
        await sync_guild_commands(tree, guild)
    await http.bulk_upsert_global_commands(application_id, [])


def install_shutdown_handler(
    bot: commands.Bot, loop: asyncio.AbstractEventLoop
) -> bool:
    """Make SIGTERM close the bot gracefully. Returns False if unsupported.

    `docker stop` sends SIGTERM, whose default action kills the process
    on the spot — skipping Bot.close(), which is what unloads the cog
    and runs its final store.save(). (Ctrl+C already works: bot.run()
    turns KeyboardInterrupt into a clean close.) Windows event loops
    don't support signal handlers; there, Ctrl+C remains the clean path.
    """

    def on_sigterm() -> None:
        logger.info("SIGTERM received; shutting down")
        # Keep a reference so the close task can't be garbage-collected.
        bot.shutdown_task = asyncio.ensure_future(bot.close())

    try:
        loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    except (NotImplementedError, RuntimeError):
        return False
    return True


def create_bot() -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    bot = commands.Bot(command_prefix="!", intents=intents)

    store = SoundStore(
        metadata_path=config.METADATA_FILE,
        sounds_dir=config.SOUNDS_DIR,
    )

    async def setup_hook():
        if not install_shutdown_handler(bot, asyncio.get_running_loop()):
            logger.info("SIGTERM handler unsupported here; use Ctrl+C to stop cleanly")
        config.SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
        store.scan_folder()
        store.save()
        cog = Soundboard(bot, store, BoardTracker(config.BOARDS_FILE))
        await bot.add_cog(cog)
        # Command sync happens in on_ready, not here: bot.guilds is empty until
        # the gateway delivers guild data after READY, and we sync per-guild.

        # Web admin panel — runs on this same event loop, sharing the
        # same SoundStore and PCMCache instances (sounds.json has no
        # cross-process locking, so a separate web process could corrupt
        # it). No WEB_TOKEN -> maybe_create_web_app returns None and the
        # panel simply does not exist.
        web_app = maybe_create_web_app(
            store,
            cog.pcm_cache,
            token=config.WEB_TOKEN,
            sounds_dir=config.SOUNDS_DIR,
            max_duration=config.MAX_DURATION,
            target_lufs=config.TARGET_LUFS,
        )
        if web_app is None:
            logger.info("WEB_TOKEN not set; web admin panel disabled")
        else:
            server = build_web_server(
                web_app, host=config.WEB_HOST, port=config.WEB_PORT
            )

            def log_web_exit(task: asyncio.Task) -> None:
                # Surface mid-serve crashes — otherwise the task
                # exception is swallowed and the panel silently goes
                # missing. (Startup failures like a bound port are
                # handled inside serve_web_app, which must contain
                # uvicorn's SystemExit before it reaches the loop.)
                if not task.cancelled() and task.exception() is not None:
                    logger.error(
                        "web admin panel stopped", exc_info=task.exception()
                    )

            # Keep a reference on the bot so the task isn't GC'd.
            bot.web_server_task = asyncio.create_task(serve_web_app(server))
            bot.web_server_task.add_done_callback(log_web_exit)
            logger.info(
                "starting web admin panel on %s:%d",
                config.WEB_HOST,
                config.WEB_PORT,
            )

    bot.setup_hook = setup_hook

    commands_deployed = False

    @bot.event
    async def on_ready():
        nonlocal commands_deployed
        logger.info("Connected as %s", bot.user)
        # on_ready fires again on every reconnect; only deploy commands once.
        if config.SYNC_COMMANDS and not commands_deployed:
            try:
                await deploy_commands(
                    bot.tree, bot.http, bot.application_id, list(bot.guilds)
                )
                commands_deployed = True
                logger.info("deployed commands to %d guild(s)", len(bot.guilds))
            except Exception:
                logger.exception("command deploy failed; will retry on next ready")
        # One-shot v1 -> v2 tag backfill against connected soundboards.
        try:
            await run_migration_if_needed(store, list(bot.guilds))
        except Exception:
            logger.exception(
                "tag migration failed; startup snapshot was v%d, will retry next startup",
                store.startup_version,
            )

    @bot.event
    async def on_guild_join(guild: discord.Guild):
        # Sync the moment we're invited so commands appear without a restart.
        logger.info("joined guild %s (id=%s); syncing commands", guild.name, guild.id)
        if config.SYNC_COMMANDS:
            try:
                await sync_guild_commands(bot.tree, guild)
            except Exception:
                logger.exception("failed to sync commands to new guild id=%s", guild.id)

    return bot
