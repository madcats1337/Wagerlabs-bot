"""
Redis Subscriber for Discord Bot
Listens for events from the Admin Dashboard and triggers bot actions

Add this to your bot's main file after the bot is initialized:

    from redis_subscriber import start_redis_subscriber

    @bot.event
    async def on_ready():
        print(f'Bot logged in as {bot.user}')
        # Start Redis subscriber
        asyncio.create_task(start_redis_subscriber(bot))
"""

import asyncio
import json
import logging
import os
import tempfile
import time
from datetime import datetime

import discord
import redis
from sqlalchemy import create_engine, text  # type: ignore

from features.games.guess_the_balance import gtb_rank_marker
from features.linking.panel_embed_config import HR_REGEX
from utils.log_context import server_context
from utils.redis_signing import signing_enabled, verify_payload
from utils.server_urls import get_server_base_url, get_server_public_page_url

logger = logging.getLogger(__name__)

DATABASE_URL = os.getenv("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = None
if DATABASE_URL:
    try:
        engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    except Exception as e:
        logger.warning(f"⚠️  Failed to initialize DB engine in redis_subscriber: {e}")
        engine = None

_engine = None


def get_engine():
    """Return a single shared SQLAlchemy engine for the bot database.

    Reuses the module-level ``engine`` created at import when available, otherwise
    lazily builds and caches one. Never creates a new engine/pool per call - event
    handlers used to ``create_engine`` per raffle draw / leaderboard post, leaking a
    connection pool every time.
    """
    global _engine
    if engine is not None:
        return engine
    if _engine is not None:
        return _engine

    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("DATABASE_URL is not set; cannot query point_settings")

    # SQLAlchemy expects postgresql://
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)

    _engine = create_engine(database_url, pool_pre_ping=True)
    return _engine


# Every channel the subscriber listens on. ONE list, used by both the initial
# subscribe and the resubscribe-after-error path.
#
# These were previously two hand-maintained copies and they drifted, silently:
# `dashboard:giveaway_verified` was added only to the resubscribe copy, so a bot
# that never hit a listener error was never subscribed to it at all and captcha
# passes were published to nobody (giveaway auto-entry did nothing). `bot_events`
# drifted the other way. A new channel goes HERE and nowhere else — adding one to
# a single call site is the bug this constant exists to prevent.
SUBSCRIBED_CHANNELS = (
    "dashboard:slot_requests",
    "dashboard:timed_messages",
    "dashboard:gtb",
    "dashboard:management",
    "dashboard:raffle",
    "dashboard:commands",
    "dashboard:point_shop",
    "dashboard:notifications",
    "dashboard:bot_settings",
    "dashboard:giveaway",
    "dashboard:stream_notification",
    "dashboard:subscriptions",
    "dashboard:tournament",
    "dashboard:clips",
    "dashboard:giveaway_verified",
    "dashboard:trivia",
    # bot_events: Twitch chat (via EventSub webhook in the Gunicorn process) is
    # forwarded here for the bot to process. Kick chat still uses the direct
    # WebSocket (not this channel).
    "bot_events",
)


def build_raffle_kick_message(winner: dict, prize_description: str) -> str:
    """Build the Kick-chat announcement line for a raffle winner.

    Shared by the post-animation reveal (handle_raffle_event → animation_complete)
    and the on-demand re-announce (handle_raffle_event → announce_winner) so both
    paths produce identical chat output.
    """
    name = winner.get("winner_kick_name", "Unknown")
    ticket = winner.get("winning_ticket", "?")
    prize = prize_description or "Monthly Raffle Prize"
    return f"🎉 Raffle Winner: {name} won {prize}! Ticket #{ticket}. Congratulations! 🎊"


class RedisSubscriber:
    def __init__(self, bot, send_message_callback=None):
        self.bot = bot
        self.send_message_callback = send_message_callback
        self.redis_url = os.getenv("REDIS_URL")
        self.enabled = False
        self.last_shop_sync = 0  # Timestamp for debouncing shop sync
        # Per-(guild,item) cooldown for restock DM fan-outs, so a burst of
        # item edits that each cross 0->positive can't spam viewers.
        self._last_restock_dm = {}
        # Per-guild asyncio.Event fired when the slot-request-picker OBS widget
        # reports its reveal animation landed (action="slot_reveal_landed").
        # A pending pick that opted into the widget delay waits on this Event
        # (with a backstop timeout) so the chat/Discord announcement fires in
        # sync with the on-stream reveal instead of on a fixed timer.
        self._slot_reveal_events = {}
        self._clip_create_tasks = set()
        self._clip_optimization_tasks = set()
        try:
            clip_optimization_concurrency = max(1, int(os.getenv("CLIP_OPTIMIZATION_CONCURRENCY", "1")))
        except ValueError:
            logger.warning("Invalid CLIP_OPTIMIZATION_CONCURRENCY; defaulting to 1")
            clip_optimization_concurrency = 1
        self._clip_optimization_semaphore = asyncio.Semaphore(clip_optimization_concurrency)

        # Ensure point_sales has columns for tracking Discord order notification messages
        try:
            if engine is not None:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                        ALTER TABLE point_sales
                        ADD COLUMN IF NOT EXISTS discord_notification_channel_id BIGINT
                    """
                        )
                    )
                    conn.execute(
                        text(
                            """
                        ALTER TABLE point_sales
                        ADD COLUMN IF NOT EXISTS discord_notification_message_id BIGINT
                    """
                        )
                    )
        except Exception as e:
            logger.warning(f"⚠️  Failed to ensure point_sales notification columns: {e}")

        if self.redis_url:
            if "://" not in self.redis_url:
                self.redis_url = f"redis://{self.redis_url}"
            try:
                self.client = redis.from_url(
                    self.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                )
                self.pubsub = self.client.pubsub()
                self.enabled = True
                logger.debug("✅ Redis subscriber initialized")
            except Exception as e:
                logger.warning(f"⚠️  Redis unavailable: {e}")
                self.enabled = False
        else:
            logger.warning("⚠️  REDIS_URL not set, dashboard events will not be received")

    async def announce_in_chat(self, message, guild_id=None):
        """Send a message to the server's active stream chat(s).

        Routes through send_stream_message (from __main__) so the announcement
        fans out to whichever platform(s) the server runs (Kick and/or Twitch).
        Falls back to the Kick-only callback if send_stream_message is unavailable.

        Args:
            message: Message to send
            guild_id: Discord server ID (if None, uses first available guild)
        """
        try:
            # If no guild_id provided, try to get from bot's first guild
            if guild_id is None and hasattr(self.bot, "guilds") and self.bot.guilds:
                guild_id = self.bot.guilds[0].id
            if guild_id is not None:
                guild_id = int(guild_id)

            # Prefer the platform-aware fan-out sender from the running entrypoint.
            import sys as _sys

            _main = _sys.modules.get("__main__")
            send_stream_message = getattr(_main, "send_stream_message", None)
            if send_stream_message is not None:
                sent = await send_stream_message(message, guild_id=guild_id)
                if sent:
                    logger.info(f"💬 Announced to active stream chat(s): {message}")
                else:
                    logger.warning(f"⚠️ Announcement returned no successful send (guild={guild_id}): {message}")
                return

            if self.send_message_callback:
                await self.send_message_callback(message, guild_id=guild_id)
                logger.info(f"💬 Sent to chat (fallback): {message}")
            else:
                logger.info(f"ℹ️  No chat sender available: {message}")
        except Exception as e:
            logger.warning(f"⚠️ Chat announcement not sent: {e}")
            logger.info(f"   Message was: {message}")
            import traceback

            traceback.print_exc()

    # ❌ WEBHOOK HANDLING DISABLED - Using direct Pusher WebSocket instead
    # NOTE: The previous webhook handler implementation was intentionally removed
    # because it was disabled and must not run at import/class-definition time.

    def _slot_reveal_event(self, guild_id):
        """Get (creating if needed) the per-guild reveal Event."""
        ev = self._slot_reveal_events.get(guild_id)
        if ev is None:
            ev = asyncio.Event()
            self._slot_reveal_events[guild_id] = ev
        return ev

    async def _wait_for_slot_reveal(self, guild_id, backstop_seconds):
        """Wait until the slot-picker widget reports its reveal landed, or until
        the backstop timeout elapses — whichever comes first. Returns True if the
        widget trigger fired, False if we fell through on the timeout.

        The Event is cleared before waiting so a stale set from a previous pick
        can't short-circuit this one, and removed afterward so guilds that stop
        using the widget don't accumulate Events."""
        ev = self._slot_reveal_event(guild_id)
        ev.clear()
        try:
            await asyncio.wait_for(ev.wait(), timeout=backstop_seconds)
            logger.info(f"✅ [BOT-REDIS] Slot reveal trigger received for guild {guild_id}; announcing now")
            return True
        except asyncio.TimeoutError:
            logger.info(
                f"⏰ [BOT-REDIS] No slot reveal trigger within {backstop_seconds}s for guild {guild_id}; "
                f"announcing on backstop"
            )
            return False
        finally:
            self._slot_reveal_events.pop(guild_id, None)

    async def handle_slot_requests_event(self, action, data):
        """Handle slot request events from dashboard"""
        logger.info(f"📥 Slot Requests Event: {action}")

        # Extract discord_server_id from event data and convert to int
        guild_id = data.get("discord_server_id")
        if guild_id is not None:
            guild_id = int(guild_id)

        if action == "toggle":
            enabled = data.get("enabled")
            # Announce in Kick chat
            if enabled:
                await self.announce_in_chat(
                    '✅ Slot requests are now ENABLED! Use !call "slot name" or !sr "slot name"', guild_id=guild_id
                )
            else:
                await self.announce_in_chat("❌ Slot requests have been DISABLED", guild_id=guild_id)

            # Post update to Discord slot calls channel if available
            if hasattr(self.bot, "slot_calls_channel_id") and self.bot.slot_calls_channel_id:
                try:
                    channel = self.bot.get_channel(self.bot.slot_calls_channel_id)
                    if channel:
                        emoji = "✅" if enabled else "❌"
                        status = "ENABLED" if enabled else "DISABLED"
                        await channel.send(f"{emoji} **Slot Requests {status}** (changed via dashboard)")
                except Exception as e:
                    logger.info(f"Failed to send Discord notification: {e}")

            # Update guild-specific tracker (preferred approach for multi-server)
            tracker = None
            if guild_id and hasattr(self.bot, "slot_call_trackers_by_guild"):
                tracker = self.bot.slot_call_trackers_by_guild.get(guild_id)

            # Fallback to global tracker if no guild-specific one exists
            if not tracker and hasattr(self.bot, "slot_call_tracker"):
                tracker = self.bot.slot_call_tracker

            if tracker:
                try:
                    # Reload enabled state from database for the correct guild_id
                    # The tracker's server_id should already be set correctly
                    tracker.enabled = tracker._load_enabled_state()
                    tracker.max_requests_per_user = tracker._load_max_requests()
                    logger.info(
                        f"✅ Updated slot_call_tracker enabled state to: {tracker.enabled} for server {guild_id}"
                    )
                except Exception as e:
                    logger.warning(f"⚠️ Failed to update slot_call_tracker: {e}")

            # Update panel tracker (if panel exists for this guild)
            panel = None
            if guild_id and hasattr(self.bot, "slot_panels_by_guild"):
                panel = self.bot.slot_panels_by_guild.get(guild_id)

            if panel:
                try:
                    # Refresh tracker state from database before updating panel
                    if hasattr(panel, "tracker") and panel.tracker:
                        panel.tracker.enabled = panel.tracker._load_enabled_state()
                        panel.tracker.max_requests_per_user = panel.tracker._load_max_requests()
                        logger.info(
                            f"✅ Updated panel tracker enabled state to: {panel.tracker.enabled} for server {guild_id}"
                        )
                except Exception as e:
                    logger.warning(f"⚠️ Failed to update tracker via panel: {e}")

            # Update Discord panel (if it exists for this guild)
            if panel:
                try:
                    logger.info(
                        f"🔍 Panel IDs: message_id={panel.panel_message_id}, channel_id={panel.panel_channel_id}"
                    )
                    success = await panel.update_panel(force=True)
                    if success:
                        logger.info(f"✅ Slot request panel updated in Discord for guild {guild_id}")
                    else:
                        logger.info(
                            f"ℹ️  Slot panel not created yet for guild {guild_id} (Discord admin: use !slotpanel to create)"
                        )
                except Exception as e:
                    logger.warning(f"⚠️ Failed to update slot panel: {e}")
                    import traceback

                    traceback.print_exc()

        elif action == "pick":
            slot_id = data.get("id")
            slot_call = data.get("slot_call")
            username = data.get("username")
            guild_id = data.get("discord_server_id")
            if guild_id is not None:
                guild_id = int(guild_id)
            delay_announcement = data.get("delay_announcement", 0)

            logger.info(f"📥 [BOT-REDIS] Received 'pick' event with delay_announcement={delay_announcement}")

            # When the OBS widget is enabled, `delay_announcement` carries the
            # BACKSTOP timeout (seconds). Wait for the widget's reveal trigger and
            # announce the instant it lands (in sync with the on-stream reveal);
            # fall through on the backstop if the widget never reports (closed /
            # crashed / refreshed mid-spin). When 0, announce immediately.
            if delay_announcement > 0:
                logger.info(
                    f"⏳ [BOT-REDIS] Waiting for slot-picker reveal trigger (backstop {delay_announcement}s) for overlay animation"
                )
                await self._wait_for_slot_reveal(guild_id, delay_announcement)
            else:
                logger.info(f"⚡ [BOT-REDIS] No overlay, announcing immediately")

            # Announce the picked slot in Kick chat (tag the user)
            await self.announce_in_chat(f"🎰 PICKED: {slot_call} (requested by @{username})", guild_id=guild_id)

            # Post to Discord
            if hasattr(self.bot, "slot_calls_channel_id") and self.bot.slot_calls_channel_id:
                try:
                    channel = self.bot.get_channel(self.bot.slot_calls_channel_id)
                    if channel:
                        await channel.send(f"🎰 **PICKED**: {slot_call} (requested by {username})")
                except Exception as e:
                    logger.info(f"Failed to send Discord notification: {e}")

            # Update Discord panel for this guild
            panel = None
            if guild_id and hasattr(self.bot, "slot_panels_by_guild"):
                panel = self.bot.slot_panels_by_guild.get(guild_id)

            if panel:
                try:
                    # Refresh tracker state from database before updating panel
                    if hasattr(panel, "tracker") and panel.tracker:
                        panel.tracker.enabled = panel.tracker._load_enabled_state()  # Reload enabled state from DB
                        panel.tracker.max_requests_per_user = (
                            panel.tracker._load_max_requests()
                        )  # Reload max requests too
                    success = await panel.update_panel(force=True)
                    if success:
                        logger.info(f"✅ Slot request panel updated in Discord for guild {guild_id}")
                    else:
                        logger.info(f"ℹ️  Slot panel not created yet for guild {guild_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to update slot panel: {e}")

        elif action == "pick_with_reward":
            slot_id = data.get("slot_id")
            slot_call = data.get("slot_call")
            username = data.get("username")
            reward_type = data.get("reward_type")
            reward_amount = data.get("reward_amount")
            guild_id = data.get("discord_server_id")
            if guild_id is not None:
                guild_id = int(guild_id)
            delay_announcement = data.get("delay_announcement", 0)

            logger.info(
                f"📥 [BOT-REDIS] Received 'pick_with_reward' event with delay_announcement={delay_announcement}"
            )

            # Format reward type for display
            reward_type_display = "Bonus Buy" if reward_type == "bonus_buy" else reward_type.capitalize()

            # See the 'pick' handler: with the OBS widget on, `delay_announcement`
            # is the BACKSTOP timeout — wait for the widget reveal trigger, else
            # fall through on timeout. When 0, announce immediately.
            if delay_announcement > 0:
                logger.info(
                    f"⏳ [BOT-REDIS] Waiting for slot-picker reveal trigger (backstop {delay_announcement}s) for overlay animation"
                )
                await self._wait_for_slot_reveal(guild_id, delay_announcement)
            else:
                logger.info(f"⚡ [BOT-REDIS] No overlay, announcing immediately")

            # Announce the picked slot WITH reward in Kick chat (tag the user)
            amount = float(reward_amount)
            await self.announce_in_chat(
                f"🎰 PICKED: {slot_call} (requested by @{username}) 💰 WON ${amount:.2f} {reward_type_display}!",
                guild_id=guild_id,
            )

            # Post to Discord
            if hasattr(self.bot, "slot_calls_channel_id") and self.bot.slot_calls_channel_id:
                try:
                    channel = self.bot.get_channel(self.bot.slot_calls_channel_id)
                    if channel:
                        await channel.send(
                            f"🎰 **PICKED**: {slot_call} (requested by {username})\n💰 **WON**: ${amount:.2f} {reward_type_display}!"
                        )
                except Exception as e:
                    logger.info(f"Failed to send Discord notification: {e}")

            # Update Discord panel for this guild
            panel = None
            if guild_id and hasattr(self.bot, "slot_panels_by_guild"):
                panel = self.bot.slot_panels_by_guild.get(guild_id)

            if panel:
                try:
                    # Refresh tracker state from database before updating panel
                    if hasattr(panel, "tracker") and panel.tracker:
                        panel.tracker.enabled = panel.tracker._load_enabled_state()  # Reload enabled state from DB
                        panel.tracker.max_requests_per_user = (
                            panel.tracker._load_max_requests()
                        )  # Reload max requests too
                    success = await panel.update_panel(force=True)
                    if success:
                        logger.info(f"✅ Slot request panel updated in Discord for guild {guild_id}")
                    else:
                        logger.info(f"ℹ️  Slot panel not created yet for guild {guild_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to update slot panel: {e}")

        elif action == "slot_reveal_landed":
            # The slot-request-picker OBS widget reported its reveal animation
            # landed. Fire the per-guild Event so a pending pick that's waiting
            # (see _wait_for_slot_reveal) announces immediately, in sync with the
            # on-stream reveal. Harmless if no pick is waiting (nothing listens).
            guild_id = data.get("discord_server_id")
            if guild_id is not None:
                try:
                    guild_id = int(guild_id)
                except (TypeError, ValueError):
                    guild_id = None
            logger.info(f"🎬 [BOT-REDIS] Slot reveal landed for guild {guild_id}")
            if guild_id is not None:
                self._slot_reveal_event(guild_id).set()

        elif action == "update_max":
            max_requests = data.get("max_requests")
            guild_id = data.get("discord_server_id")

            # Convert guild_id to int (may come as string from JSON)
            if guild_id is not None:
                guild_id = int(guild_id)

            logger.info(f"📥 Updated max slot requests to {max_requests} for guild {guild_id}")

            # Update the per-guild tracker if available
            if guild_id and hasattr(self.bot, "slot_call_trackers_by_guild"):
                tracker = self.bot.slot_call_trackers_by_guild.get(guild_id)
                if tracker:
                    try:
                        tracker.max_requests_per_user = tracker._load_max_requests()
                        logger.info(
                            f"✅ Updated slot_call_tracker max_requests for guild {guild_id}: {tracker.max_requests_per_user}"
                        )
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update slot_call_tracker for guild {guild_id}: {e}")

            # Update Discord panel for the specific guild
            if guild_id and hasattr(self.bot, "slot_panels_by_guild"):
                panel = self.bot.slot_panels_by_guild.get(guild_id)
                if panel:
                    try:
                        # Refresh tracker state from database before updating panel
                        if hasattr(panel, "tracker") and panel.tracker:
                            panel.tracker.max_requests_per_user = panel.tracker._load_max_requests()
                            logger.info(
                                f"✅ Updated panel tracker max_requests for guild {guild_id}: {panel.tracker.max_requests_per_user}"
                            )
                        success = await panel.update_panel(force=True)
                        if success:
                            logger.info(f"✅ Slot request panel updated in Discord for guild {guild_id}")
                        else:
                            logger.info(f"ℹ️  Slot panel not created yet for guild {guild_id}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update slot panel for guild {guild_id}: {e}")

    async def handle_timed_messages_event(self, action, data):
        """Handle timed message events from dashboard"""
        logger.info(f"📥 Timed Messages Event: {action}")

        # Extract discord_server_id from event data
        guild_id = data.get("discord_server_id")

        # Convert guild_id to int (may come as string from JSON)
        if guild_id is not None:
            guild_id = int(guild_id)

        # Reload timed messages from database for the specific guild
        if hasattr(self.bot, "timed_messages_managers") and guild_id:
            manager = self.bot.timed_messages_managers.get(guild_id)
            if manager:
                try:
                    manager.reload_messages()
                    logger.info(f"✅ Timed messages reloaded for guild {guild_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to reload timed messages: {e}")
        elif hasattr(self.bot, "timed_messages_manager") and self.bot.timed_messages_manager:
            # Fallback for backwards compatibility (single global manager)
            try:
                self.bot.timed_messages_manager.reload_messages()
                logger.info(f"✅ Timed messages reloaded from database")
            except Exception as e:
                logger.warning(f"⚠️ Failed to reload timed messages: {e}")

        if action == "create":
            message_id = data.get("id")
            message = data.get("message")
            interval = data.get("interval_minutes")
            logger.info(f"✅ Created timed message #{message_id}: {message} (every {interval}m)")

        elif action == "update":
            message_id = data.get("id")
            logger.info(f"✅ Updated timed message #{message_id}")

        elif action == "delete":
            message_id = data.get("id")
            logger.info(f"✅ Deleted timed message #{message_id}")

        elif action == "toggle":
            message_id = data.get("id")
            enabled = data.get("enabled")
            status = "enabled" if enabled else "disabled"
            logger.info(f"✅ Timed message #{message_id} {status}")

    async def handle_gtb_event(self, action, data):
        """Handle Guess the Balance events from dashboard"""
        logger.info(f"📥 GTB Event: {action}")

        # Extract discord_server_id from event data and convert to int
        guild_id = data.get("discord_server_id")
        if guild_id is not None:
            guild_id = int(guild_id)

        if action == "open":
            session_id = data.get("session_id")
            winner_count = data.get("winner_count", 3) or 3
            # "winner" vs "winners" so a count of 1 reads correctly.
            winner_label = "winner" if winner_count == 1 else "winners"
            # Announce in Kick chat
            await self.announce_in_chat(
                f"💰 Guess the Balance session #{session_id} is now OPEN! "
                f"Use !gtb <amount> to guess — top {winner_count} {winner_label} win!",
                guild_id=guild_id,
            )

            # Announce in the Discord channel bound on the dashboard. This is
            # the interactive Components V2 panel: it carries a Submit Guess
            # button, so linked members can guess without leaving Discord.
            #
            # (This replaces a `self.bot.gtb_channel_id` block that could never
            # fire — that attribute was never assigned anywhere, so the Discord
            # notification silently did nothing. The channel is read per-guild
            # from bot_settings instead, which is also what makes it
            # multi-tenant.)
            try:
                from features.games.gtb_notification import post_notification

                await post_notification(self.bot, get_engine(), guild_id, session_id)
            except Exception as e:
                logger.warning(f"⚠️ Failed to post GTB session announcement: {e}")

            # Update Discord GTB panel for this guild
            if guild_id and hasattr(self.bot, "gtb_panels_by_guild"):
                gtb_panel = self.bot.gtb_panels_by_guild.get(guild_id)
                if gtb_panel:
                    try:
                        success = await gtb_panel.update_panel(force=True)
                        if success:
                            logger.info(f"✅ GTB panel updated in Discord for guild {guild_id}")
                        else:
                            logger.info(f"ℹ️  GTB panel not created yet for guild {guild_id}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update GTB panel: {e}")

        elif action == "close":
            session_id = data.get("session_id")
            # Announce in Kick chat
            await self.announce_in_chat(
                f"🔒 Guess the Balance session #{session_id} is now CLOSED! No more guesses allowed.", guild_id=guild_id
            )

            # Re-render the announcement in place: status flips to closed and
            # the Submit Guess button is dropped, so the message cannot take a
            # guess the session would reject anyway.
            try:
                from features.games.gtb_notification import refresh_notification

                await refresh_notification(self.bot, get_engine(), guild_id, session_id)
            except Exception as e:
                logger.warning(f"⚠️ Failed to refresh GTB session announcement: {e}")

            # Update Discord GTB panel for this guild
            if guild_id and hasattr(self.bot, "gtb_panels_by_guild"):
                gtb_panel = self.bot.gtb_panels_by_guild.get(guild_id)
                if gtb_panel:
                    try:
                        success = await gtb_panel.update_panel(force=True)
                        if success:
                            logger.info(f"✅ GTB panel updated in Discord for guild {guild_id}")
                        else:
                            logger.info(f"ℹ️  GTB panel not created yet for guild {guild_id}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update GTB panel: {e}")

        elif action == "set_result":
            session_id = data.get("session_id")
            result_amount = data.get("result_amount")
            winners = data.get("winners", [])  # Get winners from dashboard

            # Announce result in Kick chat
            await self.announce_in_chat(
                f"🎉 GTB Result: ${result_amount:,.2f}! Calculating winners...", guild_id=guild_id
            )

            # If winners were provided by dashboard, use them
            if winners and len(winners) > 0:
                # Small delay to ensure messages don't get combined
                await asyncio.sleep(1)

                # Announce every winner the dashboard scored (count is the
                # session's configured winner_count, already applied there).
                winner_messages = []
                for winner in winners:
                    rank_emoji = gtb_rank_marker(winner["rank"])
                    winner_messages.append(
                        f"{rank_emoji} {winner['username']}: ${winner['guess']:,.2f} (${winner['difference']:,.2f} off)"
                    )

                # Announce all winners in one message
                winner_text = f"🏆 Winners: " + " | ".join(winner_messages)
                logger.info(f"📢 Announcing winners in Kick chat: {winner_text}")
                await self.announce_in_chat(winner_text, guild_id=guild_id)
                logger.info(f"✅ Announced {len(winners)} GTB winners in Kick chat")
            else:
                # Fallback: Calculate winners using GTB manager if available
                if hasattr(self.bot, "gtb_manager") and self.bot.gtb_manager:
                    try:
                        logger.info(f"🔍 No winners provided, calling set_result with amount: ${result_amount:,.2f}")
                        success, message, calculated_winners = self.bot.gtb_manager.set_result(result_amount)
                        logger.info(
                            f"🔍 set_result returned - success: {success}, message: {message}, winners: {calculated_winners}"
                        )

                        if success and calculated_winners and len(calculated_winners) > 0:
                            # Small delay to ensure messages don't get combined
                            await asyncio.sleep(1)

                            # Announce every winner the bot's own scorer
                            # produced (honours the session winner_count).
                            winner_messages = []
                            for winner in calculated_winners:
                                rank_emoji = gtb_rank_marker(winner["rank"])
                                winner_messages.append(
                                    f"{rank_emoji} {winner['username']}: ${winner['guess']:,.2f} (${winner['difference']:,.2f} off)"
                                )

                            # Announce all winners in one message
                            winner_text = f"🏆 Winners: " + " | ".join(winner_messages)
                            logger.info(f"📢 Announcing winners in Kick chat: {winner_text}")
                            await self.announce_in_chat(winner_text, guild_id=guild_id)
                            logger.info(f"✅ Announced {len(calculated_winners)} GTB winners in Kick chat")
                        else:
                            logger.warning(
                                f"⚠️ GTB result set but no winners - success: {success}, message: {message}, winner count: {len(calculated_winners) if calculated_winners else 0}"
                            )
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to calculate GTB winners: {e}")
                        import traceback

                        traceback.print_exc()
                else:
                    logger.warning(f"⚠️ GTB manager not available and no winners provided in message")

            # Re-render the announcement with the final balance and winners.
            try:
                from features.games.gtb_notification import refresh_notification

                await refresh_notification(self.bot, get_engine(), guild_id, session_id)
            except Exception as e:
                logger.warning(f"⚠️ Failed to refresh GTB session announcement: {e}")

            # Update Discord GTB panel for this guild
            if guild_id and hasattr(self.bot, "gtb_panels_by_guild"):
                gtb_panel = self.bot.gtb_panels_by_guild.get(guild_id)
                if gtb_panel:
                    try:
                        success = await gtb_panel.update_panel(force=True)
                        if success:
                            logger.info(f"✅ GTB panel updated in Discord for guild {guild_id}")
                        else:
                            logger.info(f"ℹ️  GTB panel not created yet for guild {guild_id}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update GTB panel: {e}")

    async def handle_management_event(self, action, data):
        """Handle management events from dashboard"""
        logger.info(f"📥 Management Event: {action}")

        if action == "adjust_tickets":
            discord_id = data.get("discord_id")
            ticket_source = data.get("ticket_source")
            change = data.get("change")
            reason = data.get("reason")
            logger.info(f"Tickets adjusted for {discord_id}: {change} {ticket_source} tickets ({reason})")

        elif action == "start_period":
            start_date = data.get("start_date")
            end_date = data.get("end_date")
            server_id = data.get("discord_server_id")

            # Pull the global raffle title/prize (server-wide bot_settings) so the
            # announcement names the raffle and states the prize when configured.
            raffle_title = ""
            raffle_prize = ""
            if server_id is not None:
                try:
                    from bot import get_guild_settings

                    gs = get_guild_settings(int(server_id))
                    if gs is not None:
                        # The manager caches bot_settings; the dashboard saved
                        # title/prize moments ago and the settings-sync event may
                        # not have been processed yet — re-read from the DB so
                        # the announcement can't use stale values.
                        gs.refresh()
                        raffle_title = (gs.get("raffle_title", "") or "").strip()[:200]
                        raffle_prize = (gs.get("raffle_prize", "") or "").strip()[:500]
                except Exception as e:
                    logger.warning(f"[Raffle] Could not read raffle title/prize for start announcement: {e}")

            label = raffle_title or "New raffle period"
            msg = f"🎟️ {label} started! {start_date} to {end_date}"
            if raffle_prize:
                msg += f" — Prize: {raffle_prize}"
            await self.announce_in_chat(
                msg,
                guild_id=int(server_id) if server_id is not None else None,
            )

        elif action == "site_links_changed":
            # A streamer's site linked or unlinked Kick accounts through the
            # public API: give or take the Kick linked role, in a task of its
            # own (features/linking/site_link_roles.py).
            from features.linking.site_link_roles import schedule_site_link_roles

            schedule_site_link_roles(self.bot, get_engine(), data)

    async def handle_raffle_event(self, action, data):
        """Handle raffle events from dashboard"""
        logger.info(f"📥 Raffle Event: {action}")

        if action == "draw":
            request_id = data.get("request_id")
            period_id = data.get("period_id")
            winner_count = data.get("winner_count", 1)
            prize_description = data.get("prize_description", "")
            drawn_by_discord_id = data.get("drawn_by_discord_id")
            server_id = data.get("server_id")
            # Support for rerolls - exclude specific discord IDs
            initial_excluded_ids = data.get("excluded_discord_ids", [])
            is_reroll = data.get("is_reroll", False)

            logger.info(f"🎲 Processing raffle draw request {request_id} for period {period_id}")
            if is_reroll:
                logger.info(f"🔄 This is a REROLL - excluding IDs: {initial_excluded_ids}")

            try:
                from sqlalchemy import create_engine

                from raffle_system.draw import RaffleDraw

                # Reuse the shared engine (was create_engine per draw - leaked a pool).
                draw_handler = RaffleDraw(get_engine())

                # Convert initial excluded IDs to integers
                excluded_discord_ids = [int(eid) for eid in initial_excluded_ids if eid]

                if winner_count == 1:
                    # Single winner (or reroll)
                    winner = draw_handler.draw_winner(
                        period_id=period_id,
                        drawn_by_discord_id=drawn_by_discord_id,
                        prize_description=prize_description,
                        excluded_discord_ids=excluded_discord_ids if excluded_discord_ids else None,
                    )

                    if not winner:
                        result = {"success": False, "error": "No eligible participants found"}
                    else:
                        result = {"success": True, "winner": winner, "winners": [winner], "is_reroll": is_reroll}
                else:
                    # Multiple winners
                    winners = []

                    for i in range(winner_count):
                        winner = draw_handler.draw_winner(
                            period_id=period_id,
                            drawn_by_discord_id=drawn_by_discord_id,
                            # Suffix only when a prize was given — an empty prize
                            # must stay empty so draw_winner's global raffle_prize
                            # fallback applies instead of recording "(Winner 1/3)".
                            prize_description=(
                                f"{prize_description} (Winner {i+1}/{winner_count})"
                                if (prize_description or "").strip()
                                else ""
                            ),
                            excluded_discord_ids=excluded_discord_ids if excluded_discord_ids else None,
                            update_period=(i == 0),
                        )

                        if not winner:
                            if i == 0:
                                result = {"success": False, "error": "No eligible participants found"}
                                break
                            break

                        winners.append(winner)
                        excluded_discord_ids.append(winner["winner_discord_id"])

                    if winners:
                        result = {"success": True, "winners": winners, "winner": winners[0]}

                # Store result in Redis for dashboard to retrieve
                result_key = f"raffle_draw_result:{request_id}"
                self.client.setex(result_key, 30, json.dumps(result))  # Expire after 30 seconds
                logger.info(f"✅ Raffle draw completed, result stored in Redis")

                # Store pending announcements as a QUEUE - each winner announced individually when their animation completes
                if result.get("success"):
                    winners_list = result.get("winners", [])
                    queue_key = f"raffle_announcement_queue:{server_id}"

                    # Store winners as a list (queue) - each animation_complete pops one
                    # Include server_id in queue for multi-server announcement channel lookup
                    self.client.setex(
                        queue_key,
                        600,
                        json.dumps(
                            {
                                "winners_queue": winners_list,
                                "prize_description": prize_description,
                                "total_winners": len(winners_list),
                                "announced_count": 0,
                                "server_id": server_id,  # Store server_id for channel lookup
                            }
                        ),
                    )  # Expire after 10 minutes (streamer may take time between draws)
                    logger.info(
                        f"⏳ {len(winners_list)} winner(s) queued for announcement (server_id={server_id}), waiting for animation(s) to complete..."
                    )

            except Exception as e:
                logger.error(f"❌ Raffle draw failed: {e}")
                import traceback

                traceback.print_exc()
                result = {"success": False, "error": str(e)}
                result_key = f"raffle_draw_result:{request_id}"
                self.client.setex(result_key, 30, json.dumps(result))

        elif action == "animation_complete":
            # OBS widget animation finished for ONE winner - announce that winner now
            winner_kick_name = data.get("winner_kick_name")
            server_id = data.get("server_id")
            logger.info(f"🎬 [RAFFLE] Animation complete for winner: {winner_kick_name} (server_id={server_id})")

            try:
                # If server_id provided, use specific queue; otherwise search all (backwards compatibility)
                if server_id:
                    queue_keys = [f"raffle_announcement_queue:{server_id}"]
                else:
                    queue_keys = self.client.keys("raffle_announcement_queue:*")

                for key in queue_keys:
                    queue_data = self.client.get(key)
                    if queue_data:
                        queue = json.loads(queue_data)
                        winners_queue = queue.get("winners_queue", [])
                        prize_description = queue.get("prize_description", "")

                        if winners_queue:
                            # Pop the first winner from queue and announce
                            winner_to_announce = winners_queue.pop(0)
                            announced_count = queue.get("announced_count", 0) + 1
                            queue_server_id = queue.get("server_id", server_id)  # Get server_id from queue

                            logger.info(
                                f"✅ Announcing winner {announced_count}/{queue['total_winners']}: {winner_to_announce.get('winner_kick_name')} (server_id={queue_server_id})"
                            )

                            # Announce this single winner (pass server_id for multi-server support)
                            await self.announce_raffle_winners(
                                [winner_to_announce], prize_description, guild_id=queue_server_id
                            )

                            # Award leveling XP to the revealed winner (raffle win = 20 XP flat).
                            # Deliberately placed here, matching the reveal timing (draw -> queue
                            # -> OBS animation -> this point), not at the earlier draw_winner() call.
                            try:
                                from features.levels.engine import award_xp

                                w_discord_id = winner_to_announce.get("winner_discord_id")
                                if w_discord_id and queue_server_id:
                                    await award_xp(
                                        # NOT the module-level `engine`: this
                                        # function assigns that name further
                                        # down, which makes it local for the
                                        # whole scope and would raise
                                        # UnboundLocalError here.
                                        get_engine(),
                                        self.bot,
                                        int(queue_server_id),
                                        int(w_discord_id),
                                        20,
                                        source="raffle",
                                        username=winner_to_announce.get("winner_kick_name"),
                                    )
                            except Exception as e:
                                logger.warning(f"[levels] raffle XP award failed: {e}")

                            # Also announce in Kick chat. announce_in_chat swallows
                            # its own errors, so a Kick failure never blocks the
                            # Discord announce above.
                            kick_msg = build_raffle_kick_message(winner_to_announce, prize_description)
                            await self.announce_in_chat(kick_msg, guild_id=queue_server_id)

                            # Update queue in Redis
                            if winners_queue:
                                # More winners remaining
                                queue["winners_queue"] = winners_queue
                                queue["announced_count"] = announced_count
                                self.client.setex(key, 300, json.dumps(queue))
                            else:
                                # All winners announced, delete queue
                                self.client.delete(key)
                                logger.info(f"🎉 All {announced_count} winner(s) announced!")

                            break  # Only announce one winner per animation_complete event

            except Exception as e:
                logger.error(f"❌ Error handling animation_complete: {e}")
                import traceback

                traceback.print_exc()

        elif action == "announce_winner":
            # On-demand re-announce of a single historic winner (from the
            # Previous Winners table). No queue involved — announce directly to
            # both Discord and Kick chat.
            winner = data.get("winner") or {}
            prize_description = data.get("prize_description", "")
            server_id = data.get("server_id")
            logger.info(f"📢 [RAFFLE] Re-announce winner: {winner.get('winner_kick_name')} (server_id={server_id})")
            try:
                await self.announce_raffle_winners([winner], prize_description, guild_id=server_id)
                kick_msg = build_raffle_kick_message(winner, prize_description)
                await self.announce_in_chat(kick_msg, guild_id=server_id)
            except Exception as e:
                logger.error(f"❌ Error handling announce_winner: {e}")
                import traceback

                traceback.print_exc()

        elif action == "leaderboard_post":
            # Dashboard saved a new raffle leaderboard / announcement channel
            # ID. Re-initialize the auto-leaderboard so it posts a fresh
            # message in the new channel immediately instead of waiting for
            # the next periodic update tick.
            guild_id = data.get("guild_id")
            logger.info(f"📋 [RAFFLE] Leaderboard re-post requested (guild_id={guild_id})")
            try:
                from raffle_system.auto_leaderboard import setup_auto_leaderboard

                # Refresh settings first so the new channel ID is visible.
                if hasattr(self.bot, "settings_manager") and self.bot.settings_manager:
                    self.bot.settings_manager.refresh()

                # Reuse the shared engine (was create_engine per repost - leaked a pool).
                engine = get_engine()

                guild_key = int(guild_id) if guild_id is not None else None
                existing = getattr(self.bot, "auto_leaderboards", {}).get(guild_key)

                if existing:
                    # An AutoLeaderboard (and its periodic task) already exists
                    # for this guild from startup. Re-point it at the newly saved
                    # channel and re-initialize IN PLACE - calling
                    # setup_auto_leaderboard again would start a SECOND
                    # tasks.loop that can never be cancelled (the loop is a
                    # closure local), stacking one more updater per save.
                    new_channel_id = None
                    if hasattr(self.bot, "settings_manager") and self.bot.settings_manager:
                        new_channel_id = self.bot.settings_manager.raffle_leaderboard_channel_id
                    if new_channel_id and int(new_channel_id) != int(existing.channel_id or 0):
                        existing.channel_id = int(new_channel_id)
                        # Force a fresh message in the new channel instead of
                        # editing the old channel's message.
                        existing.message_id = None
                    if await existing.initialize():
                        await existing.update_leaderboard()
                        logger.info(f"✅ Leaderboard posted/refreshed for guild {guild_id}")
                    else:
                        logger.warning(f"⚠️ Could not initialize leaderboard for guild {guild_id}")
                else:
                    # First time for this guild: setup_auto_leaderboard reads the
                    # channel ID from settings_manager, initializes (posting or
                    # adopting a message) in its task's before_loop, and starts
                    # the periodic updater. It is async - must be awaited.
                    lb = await setup_auto_leaderboard(self.bot, engine, channel_id=None, server_id=guild_key)
                    if lb:
                        if not hasattr(self.bot, "auto_leaderboards"):
                            self.bot.auto_leaderboards = {}
                        self.bot.auto_leaderboards[guild_key] = lb
                        logger.info(f"✅ Leaderboard started for guild {guild_id}")
                    else:
                        logger.warning(f"⚠️ Auto-leaderboard not configured for guild {guild_id}")
            except Exception as e:
                logger.error(f"❌ Error handling leaderboard_post: {e}")
                import traceback

                traceback.print_exc()

    async def handle_tournament_event(self, action, data):
        """Handle bonus-buy tournament events from the dashboard.

        Currently the only action is `announce_winner`, fired when the OBS
        match-reveal animation lands. We announce the decided match to the
        server's stream chat (Kick/Twitch fan-out) and to Discord, and DM the
        loser an elimination notice when possible.
        """
        logger.info(f"🏆 Tournament Event: {action}")

        if action == "announce_elimination":
            await self._announce_elimination(data)
            return

        if action != "announce_winner":
            return

        # The dashboard forwards the widget's `match` object plus server id.
        match = data.get("match") or {}
        server_id = data.get("discord_server_id") or data.get("server_id")
        winner_side = data.get("winner_side")
        is_final = bool(data.get("is_final"))

        # Resolve winner / loser sides from the match payload.
        c1 = match.get("c1") or {}
        c2 = match.get("c2") or {}
        winner_cid = match.get("winner_competitor_id")
        if winner_cid is not None and c1.get("competitor_id") == winner_cid:
            winner, loser = c1, c2
        elif winner_cid is not None and c2.get("competitor_id") == winner_cid:
            winner, loser = c2, c1
        elif winner_side == "c1":
            winner, loser = c1, c2
        else:
            winner, loser = c2, c1

        w_name = winner.get("name") or winner.get("kick_username") or "Winner"
        l_name = loser.get("name") or loser.get("kick_username") or "Opponent"
        slot = winner.get("slot_name") or "their slot"
        payout = winner.get("payout")
        mult = winner.get("multiplier")

        def _money(v):
            try:
                return f"${float(v):,.2f}"
            except (TypeError, ValueError):
                return None

        parts = [f"🏆 {w_name} beats {l_name}"]
        detail = []
        if slot:
            detail.append(str(slot))
        if mult is not None:
            try:
                detail.append(f"{float(mult):.2f}x")
            except (TypeError, ValueError):
                pass
        if _money(payout):
            detail.append(_money(payout))
        if detail:
            parts.append("(" + " · ".join(detail) + ")")
        if is_final:
            parts.insert(0, "FINAL —")
            parts.append("is the tournament CHAMPION! 🎉")
        chat_msg = " ".join(parts)

        # Stream chat (Kick / Twitch). Swallows its own errors.
        try:
            await self.announce_in_chat(chat_msg, guild_id=server_id)
        except Exception as e:
            logger.warning(f"[Tournament] chat announce failed: {e}")

        # Discord announcement — use the dedicated tournament channel, falling
        # back to the slot-calls channel for setups that haven't picked one yet.
        try:
            channel_id = None
            if server_id:
                from bot import get_guild_settings

                gs = get_guild_settings(int(server_id))
                if gs:
                    channel_id = gs.get_int("tournament_announcement_channel_id") or gs.get_int("slot_calls_channel_id")
            if channel_id:
                channel = self.bot.get_channel(int(channel_id))
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(int(channel_id))
                    except Exception:
                        channel = None
                if channel is not None:
                    await channel.send(chat_msg)
            else:
                logger.info("[Tournament] no Discord channel configured; skipping Discord announce")
        except Exception as e:
            logger.warning(f"[Tournament] Discord announce failed: {e}")

    async def _announce_elimination(self, data):
        """Announce a Free-for-all round cut to stream chat + Discord.

        A round cuts as many competitors as the tournament's pace, so the message
        is built from the list rather than assuming a count; a final round may
        trim a remainder, and the wording collapses to the singular for one. There is no OBS widget in this
        gamemode, so this fires as soon as the dashboard commits the cut -- there
        is no reveal animation to wait on.
        """
        server_id = data.get("discord_server_id") or data.get("server_id")
        eliminated = data.get("eliminated") or []
        survivors = data.get("survivors") or []
        remaining = data.get("remaining")
        is_final = bool(data.get("is_final"))
        round_no = data.get("round")

        def _who(p):
            name = p.get("name") or p.get("kick_username") or "Someone"
            bits = []
            if p.get("slot_name"):
                bits.append(str(p["slot_name"]))
            mult = p.get("multiplier")
            if mult is not None:
                try:
                    bits.append(f"{float(mult):.2f}x")
                except (TypeError, ValueError):
                    pass
            return f"{name} ({' · '.join(bits)})" if bits else name

        if not eliminated:
            return

        names = " and ".join(_who(p) for p in eliminated)
        verb = "is" if len(eliminated) == 1 else "are"
        parts = [f"❌ Round {round_no}: {names} {verb} ELIMINATED."]

        if is_final:
            podium = ", ".join(
                f"{i}. {p.get('name') or p.get('kick_username')}" for i, p in enumerate(survivors, start=1)
            )
            if podium:
                parts.append(f"🏆 Final standings — {podium}")
        elif remaining is not None:
            parts.append(f"{remaining} remain.")

        chat_msg = " ".join(parts)

        try:
            await self.announce_in_chat(chat_msg, guild_id=server_id)
        except Exception as e:
            logger.warning(f"[FFA] chat announce failed: {e}")

        try:
            channel_id = None
            if server_id:
                from bot import get_guild_settings

                gs = get_guild_settings(int(server_id))
                if gs:
                    channel_id = gs.get_int("tournament_announcement_channel_id") or gs.get_int("slot_calls_channel_id")
            if channel_id:
                channel = self.bot.get_channel(int(channel_id))
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(int(channel_id))
                    except Exception:
                        channel = None
                if channel is not None:
                    await channel.send(chat_msg)
            else:
                logger.info("[FFA] no Discord channel configured; skipping Discord announce")
        except Exception as e:
            logger.warning(f"[FFA] Discord announce failed: {e}")

    async def handle_commands_event(self, action, data):
        """Handle custom commands events from dashboard"""
        guild_id = data.get("discord_server_id")
        logger.info(f"📥 Commands Event: {action} (guild_id={guild_id})")

        if action == "reload":
            # Trigger custom commands reload for specific guild or all guilds
            if hasattr(self.bot, "custom_commands_managers"):
                try:
                    if guild_id:
                        # Reload commands for specific guild
                        if guild_id in self.bot.custom_commands_managers:
                            await self.bot.custom_commands_managers[guild_id].reload_commands()
                            logger.info(f"✅ Custom commands reloaded for guild {guild_id}")
                        else:
                            logger.warning(f"⚠️ No custom commands manager found for guild {guild_id}")
                    else:
                        # Reload commands for all guilds
                        for gid, manager in self.bot.custom_commands_managers.items():
                            await manager.reload_commands()
                        logger.info(
                            f"✅ Custom commands reloaded for all {len(self.bot.custom_commands_managers)} guilds"
                        )
                except Exception as e:
                    logger.warning(f"⚠️ Failed to reload custom commands: {e}")
                    import traceback

                    traceback.print_exc()
            else:
                logger.warning("⚠️ Custom commands managers not initialized")

    async def handle_point_shop_event(self, action, data):
        """Handle point shop events from dashboard"""
        guild_id = data.get("discord_server_id")
        guild = self.bot.get_guild(int(guild_id)) if guild_id else None
        guild_name = guild.name if guild else "Unknown"
        logger.info(f"📥 Point Shop Event: {action} (guild={guild_name}, guild_id={guild_id})")

        if action == "points_drop":
            # Dashboard "Drop now". bot.py runs as __main__ — resolve the live
            # module there, never `from bot import` (a second, unconfigured copy).
            import sys as _sys

            _main = _sys.modules.get("__main__")
            run_drop = getattr(_main, "run_points_drop_for_guild", None)
            send = getattr(_main, "send_stream_message", None)
            if not guild_id or run_drop is None or send is None:
                logger.warning("points_drop: no guild or bot drop runner available")
                return
            try:
                amount = int(data.get("amount") or 0) or None
            except (TypeError, ValueError):
                amount = None
            try:
                line = await run_drop(
                    int(guild_id), amount, source="dashboard", triggered_by=data.get("triggered_by") or "dashboard"
                )
                if line.startswith("Points drop!"):
                    await send(line, guild_id=int(guild_id))
                else:
                    logger.info(f"points_drop: {line}")
            except Exception as e:
                logger.error(f"points_drop failed: {e}")
            return

        if action == "post_shop":
            channel_id = data.get("channel_id")

            # Import the post function from bot module
            try:
                from bot import post_point_shop_to_discord

                success = await post_point_shop_to_discord(self.bot, channel_id=channel_id, update_existing=True)
                if success:
                    logger.info(f"✅ Point shop posted to Discord (guild={guild_name})")
                else:
                    logger.warning(f"⚠️  Failed to post point shop (guild={guild_name})")
            except ImportError:
                logger.warning(f"⚠️  post_point_shop_to_discord function not implemented yet (guild={guild_name})")
            except Exception as e:
                logger.warning(f"⚠️  Failed to post point shop (guild={guild_name}): {e}")
                import traceback

                traceback.print_exc()

        elif action == "sync_shop":
            # Debounce: prevent duplicate syncs within 3 seconds
            current_time = time.time()
            if current_time - self.last_shop_sync < 3:
                logger.info(
                    f"⏭️  Ignoring duplicate sync_shop for {guild_name} (last sync {current_time - self.last_shop_sync:.1f}s ago)"
                )
                return

            self.last_shop_sync = current_time

            if not guild_id:
                logger.error("❌ sync_shop event missing discord_server_id - cannot sync without guild context")
                return

            # Force update the shop message
            try:
                from bot import post_point_shop_to_discord

                success = await post_point_shop_to_discord(self.bot, guild_id=guild_id, update_existing=True)
                if success:
                    logger.info(f"✅ Point shop force synced for {guild_name} (guild_id={guild_id})")
                else:
                    logger.warning(f"⚠️  Failed to sync point shop for {guild_name} (guild_id={guild_id})")
            except ImportError:
                logger.warning(
                    f"⚠️  post_point_shop_to_discord function not implemented yet (guild={guild_name}, guild_id={guild_id})"
                )
                logger.info("💡 Tip: Implement this function in bot.py to auto-sync shop embeds to Discord")
            except Exception as e:
                logger.warning(f"⚠️  Failed to sync point shop for {guild_name} (guild_id={guild_id}): {e}")
                import traceback

                traceback.print_exc()

        elif action == "update_settings":
            logger.info(f"✅ Point settings updated: {data}")
            # Settings are stored in DB, no action needed here

        elif action == "item_update":
            item_id = data.get("item_id")
            item_name = data.get("item_name")
            update_type = data.get("type", "update")  # create, update, delete
            guild_id = data.get("discord_server_id")
            logger.info(f"✅ Point shop item {update_type}: {item_name} (ID: {item_id})")

            # Auto-update the shop message when items change
            try:
                from bot import post_point_shop_to_discord

                success = await post_point_shop_to_discord(self.bot, guild_id=guild_id, update_existing=True)
                if success:
                    logger.info("✅ Point shop message auto-updated")
                else:
                    logger.warning("⚠️ Could not auto-update point shop (no channel configured?)")
            except Exception as e:
                logger.warning(f"⚠️ Failed to auto-update point shop: {e}")
                import traceback

                traceback.print_exc()

        elif action == "sale_status_updated":
            # Update the previously posted order notification message, if we have its message ID.
            try:
                sale_id = data.get("sale_id")
                new_status = data.get("new_status")
                if not sale_id or not new_status:
                    return

                if engine is None:
                    logger.info("[Point Shop] DB engine not available; cannot update order message")
                    return

                with engine.connect() as conn:
                    row = conn.execute(
                        text(
                            """
                        SELECT discord_notification_channel_id, discord_notification_message_id
                        FROM point_sales
                        WHERE id = :sale_id
                    """
                        ),
                        {"sale_id": int(sale_id)},
                    ).fetchone()

                if not row or not row[0] or not row[1]:
                    logger.info(f"[Point Shop] No stored Discord message for sale_id={sale_id}; skipping update")
                    return

                channel_id = int(row[0])
                message_id = int(row[1])

                channel = self.bot.get_channel(channel_id)
                if not channel:
                    logger.info(f"[Point Shop] Channel not found for update: {channel_id}")
                    return

                try:
                    message = await channel.fetch_message(message_id)
                except Exception as e:
                    logger.info(f"[Point Shop] Failed to fetch order message {message_id}: {e}")
                    return

                status_lower = str(new_status).lower()
                if status_lower == "completed":
                    color = discord.Color.green()
                    status_label = "Completed"
                elif status_lower == "cancelled":
                    color = discord.Color.red()
                    status_label = "Cancelled"
                else:
                    color = discord.Color.purple()
                    status_label = "Pending"

                embed = message.embeds[0] if message.embeds else discord.Embed(title="🛒 Point Shop Order", color=color)
                embed.color = color

                # Update (or add) the Status field
                status_field_index = None
                for i, f in enumerate(embed.fields):
                    if (f.name or "").strip().lower() == "status":
                        status_field_index = i
                        break
                if status_field_index is None:
                    embed.add_field(name="Status", value=status_label, inline=True)
                else:
                    embed.set_field_at(status_field_index, name="Status", value=status_label, inline=True)

                await message.edit(embed=embed)
                logger.info(f"✅ Updated order embed for sale_id={sale_id} to status={status_lower}")
            except Exception as e:
                logger.info(f"[Point Shop] Failed to update order message for status change: {e}")
                import traceback

                traceback.print_exc()

        elif action == "item_restocked":
            # A sold-out item is back in stock. DM every viewer on this server
            # who opted in via notify_restock.
            item_name = data.get("item_name") or "An item"
            if not guild_id:
                return
            # Cooldown: swallow repeat restock events for the same item within
            # a short window (dashboard edits can fire several updates quickly).
            cooldown_key = (str(guild_id), str(data.get("item_id")))
            now = time.time()
            if now - self._last_restock_dm.get(cooldown_key, 0) < 60:
                logger.info(f"⏭️  Skipping duplicate restock DM for {item_name} (guild={guild_name})")
                return
            self._last_restock_dm[cooldown_key] = now

            message = f"**{item_name}** is back in stock in **{guild_name}**'s point shop!"
            await self._dm_shop_opted_in(guild_id, "notify_restock", message)

        elif action == "limits_reset":
            # Per-user purchase limits were reset. DM every viewer on this
            # server who opted in via notify_limit_reset.
            if not guild_id:
                return
            message = f"Purchase limits have been reset in **{guild_name}**'s point shop — you can buy again!"
            await self._dm_shop_opted_in(guild_id, "notify_limit_reset", message)

    async def _dm_shop_opted_in(self, guild_id, pref_column, message):
        """DM `message` to every viewer on `guild_id` who opted into `pref_column`.

        `pref_column` is one of the shop_notification_prefs boolean columns
        (notify_restock / notify_limit_reset) — a fixed literal chosen by the
        caller, never user input, so it's safe to interpolate into the query.
        Each send is isolated: a user who blocks DMs or left the guild is
        logged and skipped, never aborting the fan-out.
        """
        if engine is None:
            logger.info("[Point Shop] DB engine not available; cannot fan out shop notification")
            return

        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    text(
                        f"""
                        SELECT discord_id
                        FROM shop_notification_prefs
                        WHERE discord_server_id = :guild_id AND {pref_column} = TRUE
                        """
                    ),
                    {"guild_id": int(guild_id)},
                ).fetchall()
        except Exception as e:
            logger.warning(f"[Point Shop] Failed to load opted-in viewers ({pref_column}): {e}")
            return

        discord_ids = [r[0] for r in rows if r[0]]
        if not discord_ids:
            logger.info(f"[Point Shop] No viewers opted in ({pref_column}) for guild {guild_id}")
            return

        sent = 0
        for discord_id in discord_ids:
            try:
                user = await self.bot.fetch_user(int(discord_id))
                await user.send(message)
                sent += 1
            except Exception as e:
                # Blocked DMs, deleted account, or a bad id — skip and continue.
                logger.info(f"[Point Shop] Could not DM {discord_id}: {e}")

        logger.info(f"✅ Sent {sent}/{len(discord_ids)} shop notification DMs ({pref_column}) for guild {guild_id}")

    async def handle_notifications_event(self, action, data):
        """Handle notifications events from dashboard and forward to Discord if configured."""
        try:
            if action != "new_notification":
                return

            notif_type = data.get("type")
            if notif_type != "new_sale":
                return

            source_server_id = data.get("discord_server_id")
            if not source_server_id:
                return

            try:
                source_server_id_int = int(source_server_id)
            except Exception:
                return

            notif_data = data.get("data") or {}

            if engine is None:
                logger.info("[Notifications] DB engine not available; cannot lookup point_settings")
                return

            # Lookup target channel (and optional target server) from point_settings
            with engine.connect() as conn:
                notify_channel_row = conn.execute(
                    text(
                        """
                    SELECT value FROM point_settings
                    WHERE key = 'shop_notification_channel_id' AND discord_server_id = :guild_id
                """
                    ),
                    {"guild_id": source_server_id_int},
                ).fetchone()
                notify_channel_id = int(notify_channel_row[0]) if notify_channel_row and notify_channel_row[0] else None

                notify_server_row = conn.execute(
                    text(
                        """
                    SELECT value FROM point_settings
                    WHERE key = 'shop_order_notify_server_id' AND discord_server_id = :guild_id
                """
                    ),
                    {"guild_id": source_server_id_int},
                ).fetchone()
                notify_server_id = (
                    int(notify_server_row[0]) if notify_server_row and notify_server_row[0] else source_server_id_int
                )

            if not notify_channel_id:
                return

            channel = self.bot.get_channel(notify_channel_id)
            if not channel:
                guild = self.bot.get_guild(notify_server_id)
                channel = guild.get_channel(notify_channel_id) if guild else None

            if not channel:
                logger.info(
                    f"[Notifications] Channel not found: {notify_channel_id} (notify_server_id={notify_server_id})"
                )
                return

            buyer = notif_data.get("buyer") or notif_data.get("username") or "Unknown"
            discord_id = notif_data.get("discord_id")
            item_name = notif_data.get("item_name") or "Unknown"
            price = notif_data.get("price")
            sale_id = notif_data.get("sale_id")
            requirement_title = notif_data.get("requirement_title")
            requirement_input = notif_data.get("requirement_input") or notif_data.get("requirement")
            note = notif_data.get("note")
            item_type = notif_data.get("item_type", "custom")
            raffle_ticket_amount = notif_data.get("raffle_ticket_amount", 0)
            sale_status = notif_data.get("sale_status", "pending")

            # Auto-completed items (like raffle tickets) get green embed
            if sale_status == "completed":
                embed_color = discord.Color.green()
                status_label = "Completed (Auto-fulfilled)"
            else:
                embed_color = discord.Color.purple()
                status_label = "Pending"

            buyer_display = str(buyer)
            try:
                buyer_discord_id = int(discord_id)
                if buyer_discord_id > 0:
                    buyer_display = f"<@{buyer_discord_id}>"
            except (TypeError, ValueError):
                pass

            embed = discord.Embed(
                title="🛒 New Point Shop Order",
                description=f"{buyer_display} placed an order.",
                color=embed_color,
            )

            if sale_id is not None:
                embed.add_field(name="Order ID", value=f"#{sale_id}", inline=True)
            embed.add_field(name="Item", value=str(item_name), inline=True)
            if price is not None:
                try:
                    embed.add_field(name="Price", value=f"{int(price):,} points", inline=True)
                except Exception:
                    embed.add_field(name="Price", value=f"{price} points", inline=True)
            embed.add_field(name="Status", value=status_label, inline=True)

            # Show raffle ticket info if applicable
            if item_type == "raffle_tickets" and raffle_ticket_amount:
                embed.add_field(
                    name="🎟️ Raffle Tickets",
                    value=f"{raffle_ticket_amount} ticket{'s' if raffle_ticket_amount != 1 else ''} awarded",
                    inline=True,
                )

            if requirement_input:
                field_name = (str(requirement_title).strip() if requirement_title else "") or "Details"
                field_name = field_name[:256]
                field_value = str(requirement_input)
                if len(field_value) > 1024:
                    field_value = field_value[:1021] + "…"
                embed.add_field(name=field_name, value=field_value, inline=False)

            if note:
                note_value = str(note)
                if len(note_value) > 1024:
                    note_value = note_value[:1021] + "…"
                embed.add_field(name="Note", value=note_value, inline=False)

            sent_message = await channel.send(embed=embed)

            # Store message mapping so we can edit it on status changes
            try:
                if sale_id is not None and engine is not None:
                    if engine is None:
                        raise RuntimeError("database unavailable")
                    with engine.begin() as conn:
                        updated = conn.execute(
                            text(
                                """
                            UPDATE point_sales
                            SET discord_notification_channel_id = :channel_id,
                                discord_notification_message_id = :message_id
                            WHERE id = :sale_id
                        """
                            ),
                            {
                                "channel_id": int(channel.id),
                                "message_id": int(sent_message.id),
                                "sale_id": int(sale_id),
                            },
                        )
                    if updated.rowcount != 1:
                        logger.warning("Point sale %s disappeared before notification mapping", sale_id)
            except Exception as e:
                logger.info(f"[Notifications] WARN: failed to store sale->message mapping: {e}")
        except Exception as e:
            logger.info(f"[Notifications] Failed to forward notification: {e}")
            import traceback

            traceback.print_exc()

    async def handle_bot_settings_event(self, action, data):
        """Handle bot settings events from dashboard"""
        logger.info(f"📥 Bot Settings Event: {action}")

        if action == "sync":
            # 1. Refresh the global settings_manager (legacy / single-server).
            if hasattr(self.bot, "settings_manager") and self.bot.settings_manager:
                try:
                    self.bot.settings_manager.refresh()
                    logger.info("✅ Global bot settings refreshed (discord_server_id IS NULL)")

                    # Log the updated values. These are the GLOBAL (server-less)
                    # rows only - the dashboard writes per-guild rows keyed by
                    # discord_server_id, which are refreshed in block 2 below.
                    # Empty/None here does NOT mean a guild's setting is unset or
                    # was deleted; it means no global default row exists. Logged
                    # as "(unset globally)" so this can't be misread as data loss.
                    settings = self.bot.settings_manager

                    def _g(value):
                        return value if value not in (None, "") else "(unset globally)"

                    logger.info(f"   • [global] kick_channel: {_g(settings.kick_channel)}")
                    logger.info(f"   • [global] kick_chatroom_id: {_g(settings.kick_chatroom_id)}")
                    logger.info(f"   • [global] slot_calls_channel_id: {_g(settings.slot_calls_channel_id)}")
                    logger.info(f"   • [global] raffle_auto_draw: {settings.raffle_auto_draw}")
                    logger.info(
                        f"   • [global] raffle_announcement_channel_id: {_g(settings.raffle_announcement_channel_id)}"
                    )
                    logger.info(
                        f"   • [global] raffle_leaderboard_channel_id: {_g(settings.raffle_leaderboard_channel_id)}"
                    )

                    # Update bot attributes for channel IDs that can be hot-reloaded
                    if settings.slot_calls_channel_id:
                        self.bot.slot_calls_channel_id = int(settings.slot_calls_channel_id)
                        logger.info(f"   ✓ Updated bot.slot_calls_channel_id")
                    if settings.raffle_announcement_channel_id:
                        self.bot.raffle_announcement_channel_id = int(settings.raffle_announcement_channel_id)
                        logger.info(f"   ✓ Updated bot.raffle_announcement_channel_id")
                    if settings.raffle_leaderboard_channel_id:
                        self.bot.raffle_leaderboard_channel_id = int(settings.raffle_leaderboard_channel_id)
                        logger.info(f"   ✓ Updated bot.raffle_leaderboard_channel_id")

                    # Note: KICK_CHANNEL and KICK_CHATROOM_ID require bot restart
                    # as they're used in the kick_chat_loop that runs continuously
                    if settings.kick_channel:
                        logger.warning(
                            f"   ⚠️ kick_channel updated - bot restart required for Kick chat to use new channel"
                        )

                except Exception as e:
                    logger.warning(f"⚠️ Failed to refresh bot settings: {e}")
                    import traceback

                    traceback.print_exc()
            else:
                logger.warning("⚠️ Bot settings manager not initialized")

            # 2. Refresh every per-guild settings manager + push hot-reloadable
            #    values into the per-guild trackers.
            #
            #    Why this matters: the dashboard writes settings keyed by
            #    `discord_server_id = <guild_id>`, while the global manager only
            #    reads `WHERE discord_server_id IS NULL`. Without this block,
            #    saving "Slot Calls Discord Channel" in the dashboard would
            #    succeed but the slot-call tracker (constructed once at
            #    startup with discord_channel_id=None) would never see the
            #    new value, producing the warning:
            #        "Slot call received but no Discord channel configured"
            try:
                # Pull the per-guild registry out of bot.py without forcing a
                # circular import at module load time.
                from bot import guild_settings_managers  # type: ignore
            except Exception as import_err:
                logger.warning(f"⚠️ Could not import guild_settings_managers: {import_err}")
                guild_settings_managers = {}

            trackers = getattr(self.bot, "slot_call_trackers_by_guild", {}) or {}

            # Always refresh every guild we know about (either through the
            # registry or the bot's connected guilds). The dashboard publish
            # payload doesn't currently carry a guild_id, so refreshing all
            # is the correct behaviour and is cheap.
            guild_ids = set(guild_settings_managers.keys()) | {g.id for g in self.bot.guilds}
            for guild_id in guild_ids:
                gs = guild_settings_managers.get(guild_id)
                if gs is None:
                    continue
                try:
                    gs.refresh()
                except Exception as refresh_err:
                    logger.warning(f"⚠️ [Guild {guild_id}] Settings refresh failed: {refresh_err}")
                    continue

                new_channel_id = gs.slot_calls_channel_id
                tracker = trackers.get(guild_id)
                if tracker is not None:
                    try:
                        tracker.discord_channel_id = int(new_channel_id) if new_channel_id else None
                        logger.info(f"   ✓ [Guild {guild_id}] slot_calls_channel_id = " f"{tracker.discord_channel_id}")
                    except (TypeError, ValueError) as cast_err:
                        logger.warning(
                            f"⚠️ [Guild {guild_id}] Bad slot_calls_channel_id " f"value '{new_channel_id}': {cast_err}"
                        )

                # Hot-swap the wager tracker's platform (shuffle/howl). The tracker
                # re-resolves wager_platform_name + the matching affiliate config in
                # refresh_settings(), so a dashboard platform switch takes effect
                # within seconds instead of waiting for the next 15-min poll.
                wager_trackers = getattr(self.bot, "shuffle_trackers_by_guild", {}) or {}
                wager_tracker = wager_trackers.get(guild_id)
                if wager_tracker is not None:
                    try:
                        wager_tracker.refresh_settings()
                        logger.info(f"   ✓ [Guild {guild_id}] wager platform = {wager_tracker.platform_name}")
                    except Exception as wager_err:
                        logger.warning(f"⚠️ [Guild {guild_id}] wager tracker refresh failed: {wager_err}")

        elif action == "update":
            key = data.get("key")
            value = data.get("value")
            logger.info(f"✅ Bot setting updated: {key} = {value}")

            # Refresh settings to pick up the change
            if hasattr(self.bot, "settings_manager") and self.bot.settings_manager:
                try:
                    self.bot.settings_manager.refresh()
                    logger.info("✅ Bot settings refreshed after update")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to refresh bot settings: {e}")

        elif action == "reload":
            # Profile settings were updated - refresh for specific guild or all
            guild_id = data.get("guild_id")
            logger.info(f"✅ Reload request for guild: {guild_id}")
            # Settings will be reloaded automatically on next access

            # Standalone (guild-less) workspaces: a settings save is also how
            # their Kick channel gets configured/changed — (re)build the chat
            # runtime live so slot requests/GTB work without a bot restart.
            try:
                if guild_id is not None and int(guild_id) < 0:
                    import sys as _sys

                    _main = _sys.modules.get("__main__")
                    _refresh = getattr(_main, "refresh_standalone_chat", None)
                    if _refresh is None:
                        from bot import refresh_standalone_chat as _refresh
                    await _refresh(int(guild_id))
            except Exception as standalone_err:
                logger.warning(f"⚠️ Standalone chat refresh failed for {guild_id}: {standalone_err}")

        elif action == "post_panel":
            # Dashboard chose a channel for a link/verify panel → post (or move) it there.
            await self._post_panel(data)

        elif action == "post_custom_embed":
            await self._post_custom_embed(data)

        elif action == "delete_custom_embed":
            await self._delete_custom_embed(data)

        elif action == "sync_discord_profile":
            await self._sync_discord_profile(data)

    async def _sync_discord_profile(self, data):
        """Synchronize a server's bot profile (nickname, avatar, bio, banner) on Discord.

        data: {guild_id, discord_bot_nickname, discord_bot_avatar, discord_bot_bio, discord_bot_banner}
        """
        guild_id = data.get("guild_id")
        if not guild_id:
            logger.warning("sync_discord_profile event missing guild_id")
            return

        try:
            from features.discord_profile.profile_sync import apply_guild_bot_profile

            success, err = await apply_guild_bot_profile(
                self.bot,
                int(guild_id),
                settings=data,
                engine=get_engine(),
            )
            if not success and err:
                logger.warning(f"Profile sync for guild {guild_id} reported: {err}")
        except Exception as e:
            logger.error(f"Error handling sync_discord_profile for guild {guild_id}: {e}", exc_info=True)

    async def _post_panel(self, data):
        """Post or move a link/verify panel into the channel chosen on the dashboard.

        data: {panel_type: 'kick_link' | 'twitch_link' | 'shuffle_verify' | 'howl_verify'
               | 'roobet_verify', channel_id, discord_server_id}
        Reuses the panel's existing create_panel(channel) (which rewrites the
        link_panels DB row); we additionally delete the previous Discord message
        so the panel "moves" rather than leaving a stale copy behind.
        """
        panel_type = data.get("panel_type")
        channel_id = data.get("channel_id")
        guild_id = data.get("discord_server_id")

        if not panel_type or not channel_id or not guild_id:
            logger.warning(f"⚠️ post_panel missing fields: {data}")
            return

        try:
            guild_id = int(guild_id)
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            logger.warning(f"⚠️ post_panel bad ids: guild={guild_id!r} channel={channel_id!r}")
            return

        # Resolve the right per-guild panel registry. kick_link / twitch_link /
        # link all map to the single combined link panel now (bot.link_panels).
        registry_attr = {
            "kick_link": "link_panels",
            "twitch_link": "link_panels",
            "link": "link_panels",
            "shuffle_verify": "shuffle_panels",
            "howl_verify": "howl_panels",
            "roobet_verify": "roobet_panels",
            "levels_leaderboard": "levels_panels",
            "levels_competition": "levels_competition_panels",
            # Global super-admin panels for the official guild.
            "patchnotes": "patchnotes_panels",
            "patchnotes_extension": "extension_patchnotes_panels",
            "rules": "rules_panels",
            "features": "features_panels",
            "sub_roles": "sub_role_panels",
        }.get(panel_type)
        if not registry_attr:
            logger.warning(f"⚠️ post_panel unknown panel_type: {panel_type}")
            return

        panels = getattr(self.bot, registry_attr, None) or {}
        panel = panels.get(guild_id)
        if panel is None:
            logger.warning(f"⚠️ No {panel_type} panel instance for guild {guild_id}")
            return

        new_channel = self.bot.get_channel(channel_id)
        if new_channel is None:
            logger.warning(f"⚠️ post_panel channel {channel_id} not found / not visible to bot")
            return

        # Standing panels (link/verify/rules/features/sub_roles) are a single
        # message that should "move" to the new channel, so we delete the old one.
        # Patch-notes panels are a changelog FEED: each post is a distinct release
        # announcement and earlier releases must stay in the channel — so we never
        # delete the previous patch-notes message, we just track the newest one.
        FEED_PANEL_TYPES = ("patchnotes", "patchnotes_extension")

        # Same channel as the panel already lives in? Then this is a refresh, not
        # a move: edit the existing message in place. Deleting + re-posting an
        # unchanged panel pushes it to the bottom of the channel and reads as
        # spam. Falls through to the post path when there is nothing to edit
        # (no stored message, or it was deleted in Discord).
        old_channel_id = getattr(panel, "panel_channel_id", None)
        if (
            panel_type not in FEED_PANEL_TYPES
            and old_channel_id
            and int(old_channel_id) == channel_id
            and hasattr(panel, "refresh_panel")
        ):
            try:
                if await panel.refresh_panel(new_channel):
                    logger.info(f"✅ Refreshed {panel_type} panel in place (channel {channel_id}, guild {guild_id})")
                    return
            except Exception as e:
                logger.warning(f"⚠️ In-place refresh of {panel_type} panel failed, re-posting instead: {e}")

        if panel_type not in FEED_PANEL_TYPES:
            # If the panel already exists somewhere, delete the old message (move semantics)
            old_channel_id = getattr(panel, "panel_channel_id", None)
            old_message_id = getattr(panel, "panel_message_id", None)
            if old_message_id and old_channel_id:
                try:
                    old_channel = self.bot.get_channel(int(old_channel_id))
                    if old_channel:
                        old_message = await old_channel.fetch_message(int(old_message_id))
                        await old_message.delete()
                        logger.info(f"🗑️ Removed old {panel_type} panel message in channel {old_channel_id}")
                except Exception as e:
                    # Non-fatal: old message may already be gone
                    logger.info(f"ℹ️ Could not delete old {panel_type} panel message: {e}")

        try:
            # The patch-notes panel renders content forwarded in the event data
            # (the latest release from the /patch-notes page); other global panels
            # read their content from bot_settings. Existing link/verify panels
            # take only the channel.
            if panel_type in ("patchnotes", "patchnotes_extension", "rules", "features", "sub_roles"):
                success = await panel.create_panel(new_channel, data=data)
            else:
                success = await panel.create_panel(new_channel)
            if success:
                logger.info(f"✅ Posted {panel_type} panel in channel {channel_id} (guild {guild_id})")
            else:
                logger.warning(f"⚠️ Failed to post {panel_type} panel in channel {channel_id}")
        except Exception as e:
            logger.error(f"⚠️ Error posting {panel_type} panel: {e}")
            import traceback

            traceback.print_exc()

    async def _post_custom_embed(self, data):
        """Post or edit a custom Discord embed / Components V2 message in target channel.

        data: {
            "discord_server_id": guild_id,
            "channel_id": channel_id,
            "message_id": message_id,
            "banner_url": banner_url,
            "containers": [
                {
                    "title": str,
                    "body": str,
                    "accentColor": str,
                    "footer": str,
                    "buttons": [{"label": str, "url": str, "emoji": str}]
                }
            ]
        }
        """
        guild_id = data.get("discord_server_id")
        channel_id = data.get("channel_id")
        message_id = data.get("message_id")
        banner_url = data.get("banner_url")
        containers_data = data.get("containers") or []

        if not channel_id or not guild_id:
            logger.warning(f"⚠️ post_custom_embed missing channel_id or guild_id: {data}")
            return

        try:
            guild_id = int(guild_id)
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            logger.warning(f"⚠️ post_custom_embed bad ids: guild={guild_id!r} channel={channel_id!r}")
            return

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except Exception as e:
                logger.warning(f"⚠️ post_custom_embed channel {channel_id} not found: {e}")
                return

        # Resolve relative banner URL if necessary
        eng = get_engine()
        if banner_url and banner_url.startswith("/"):
            base_url = get_server_base_url(eng, guild_id)
            if base_url:
                banner_url = f"{base_url}{banner_url}"

        # Resolve banner into a direct discord.File attachment to bypass proxy compression
        banner_media_url = banner_url
        from features.linking.panel_embed_config import (
            create_action_row_button,
            resolve_banner_attachment,
            strip_button_emojis_from_view,
        )

        banner_file = None
        if banner_url:
            try:
                banner_media_url, banner_file = await resolve_banner_attachment(banner_url, engine=eng)
            except Exception as e:
                logger.debug(f"[embed] resolve_banner_attachment failed: {e}")
                banner_media_url = banner_url
                banner_file = None

        # Build Components V2 LayoutView
        view = discord.ui.LayoutView(timeout=None)

        if not containers_data:
            containers_data = [{"title": "Embed", "body": "", "accentColor": "#FACC15"}]

        for idx, c_data in enumerate(containers_data[:5]):
            accent_hex = c_data.get("accentColor") or "#FACC15"
            try:
                accent_val = int(str(accent_hex).lstrip("#"), 16)
            except Exception:
                accent_val = 0xFACC15

            container = discord.ui.Container(accent_colour=accent_val)

            # Banner on first container if provided
            if idx == 0 and banner_media_url:
                try:
                    container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(banner_media_url)))
                except Exception as me:
                    logger.debug(f"[embed] could not add banner media gallery: {me}")

            # Title
            title = (c_data.get("title") or "").strip()
            if title:
                container.add_item(discord.ui.TextDisplay(title))

            # Body: split by separator line '---'
            body = (c_data.get("body") or "").strip()
            if body:
                lines = body.split("\n")
                current_chunk = []
                for line in lines:
                    if HR_REGEX.match(line):
                        chunk_str = "\n".join(current_chunk).strip()
                        if chunk_str:
                            container.add_item(discord.ui.TextDisplay(chunk_str))
                        container.add_item(discord.ui.Separator())
                        current_chunk = []
                    else:
                        current_chunk.append(line)
                chunk_str = "\n".join(current_chunk).strip()
                if chunk_str:
                    container.add_item(discord.ui.TextDisplay(chunk_str))

            # ActionRow Buttons
            buttons_data = c_data.get("buttons") or []
            action_buttons = []
            for btn in buttons_data[:5]:
                btn_obj = create_action_row_button(btn)
                if btn_obj is not None:
                    action_buttons.append(btn_obj)
            if action_buttons:
                container.add_item(discord.ui.Separator())
                container.add_item(discord.ui.ActionRow(*action_buttons))

            # Footer
            footer = (c_data.get("footer") or "").strip()
            if footer:
                container.add_item(discord.ui.Separator())
                container.add_item(discord.ui.TextDisplay(footer))

            view.add_item(container)

        # Try to edit existing message if message_id provided
        sent_message = None
        if message_id:
            try:
                msg = await channel.fetch_message(int(message_id))
                edit_kwargs = {"view": view}
                if banner_file:
                    edit_kwargs["attachments"] = [banner_file]
                else:
                    edit_kwargs["attachments"] = []
                await msg.edit(**edit_kwargs)
                sent_message = msg
                logger.info(f"✅ Updated custom embed message {message_id} in channel {channel_id}")
            except (discord.NotFound, discord.HTTPException) as err:
                err_str = str(err).lower()
                if "emoji" in err_str or getattr(err, "code", None) in (50035, 40062):
                    logger.warning(f"⚠️ Failed to edit with button emojis ({err}), retrying edit without emojis...")
                    try:
                        strip_button_emojis_from_view(view)
                        await msg.edit(**edit_kwargs)
                        sent_message = msg
                    except Exception:
                        sent_message = None
                else:
                    logger.info(f"ℹ️ Message {message_id} not found/editable ({err}); posting fresh")
                    sent_message = None

        if sent_message is None:
            try:
                send_kwargs = {"view": view}
                if banner_file:
                    send_kwargs["files"] = [banner_file]
                sent_message = await channel.send(**send_kwargs)
                logger.info(f"✅ Posted fresh custom embed message {sent_message.id} in channel {channel_id}")
            except Exception as e:
                err_str = str(e).lower()
                if "emoji" in err_str or getattr(e, "code", None) in (50035, 40062):
                    logger.warning(f"⚠️ Failed to send with button emojis ({e}), retrying without emojis...")
                    try:
                        strip_button_emojis_from_view(view)
                        send_kwargs = {"view": view}
                        if banner_file:
                            try:
                                banner_file.fp.seek(0)
                            except Exception:
                                pass
                            send_kwargs["files"] = [banner_file]
                        sent_message = await channel.send(**send_kwargs)
                        logger.info(
                            f"✅ Posted custom embed without button emojis ({sent_message.id}) in channel {channel_id}"
                        )
                    except Exception as retry_err:
                        logger.error(f"❌ Retry without emojis also failed in channel {channel_id}: {retry_err}")
                        return
                else:
                    logger.error(f"❌ Failed to send custom embed message in channel {channel_id}: {e}")
                    return

        # Record new message_id in discord_embed_configs in DB if it changed
        new_mid = str(sent_message.id)
        if new_mid != str(message_id):
            try:
                eng = get_engine()
                with eng.begin() as conn:
                    row = conn.execute(
                        text(
                            "SELECT value FROM bot_settings WHERE key = 'discord_embed_configs' AND discord_server_id = :gid LIMIT 1"
                        ),
                        {"gid": guild_id},
                    ).fetchone()
                    cfg_map = json.loads(row[0]) if (row and row[0]) else {}
                    ch_key = str(channel_id)
                    if ch_key in cfg_map:
                        cfg_map[ch_key]["messageId"] = new_mid
                    else:
                        cfg_map[ch_key] = {
                            "channelId": ch_key,
                            "messageId": new_mid,
                            "containers": containers_data,
                            "bannerUrl": banner_url,
                        }
                    conn.execute(
                        text(
                            """
                            INSERT INTO bot_settings (key, discord_server_id, value)
                            VALUES ('discord_embed_configs', :gid, :val)
                            ON CONFLICT (key, discord_server_id)
                            DO UPDATE SET value = EXCLUDED.value
                            """
                        ),
                        {"val": json.dumps(cfg_map), "gid": guild_id},
                    )
            except Exception as e:
                logger.warning(f"⚠️ Could not update message_id in discord_embed_configs for guild {guild_id}: {e}")

    async def _delete_custom_embed(self, data):
        """Delete a posted custom embed message from Discord."""
        channel_id = data.get("channel_id")
        message_id = data.get("message_id")

        if not channel_id or not message_id:
            return

        try:
            channel = self.bot.get_channel(int(channel_id))
            if channel is None:
                channel = await self.bot.fetch_channel(int(channel_id))
            if channel:
                msg = await channel.fetch_message(int(message_id))
                await msg.delete()
                logger.info(f"🗑️ Deleted custom embed message {message_id} from channel {channel_id}")
        except Exception as e:
            logger.info(f"ℹ️ Could not delete custom embed message {message_id}: {e}")

    def _ask_prize_winners(self, guild_id, giveaway_id, chat):
        """DM a priced giveaway's winners whom nobody asked yet where to send
        their prize (features/giveaway/payouts.py), in the background so the
        next dashboard event isn't held up. `chat` lets chat winners with no
        Discord account linked be told in stream chat instead."""
        try:
            from features.giveaway.payouts import ask_prize_winners_soon

            send_chat = self.announce_in_chat if chat and self.send_message_callback else None
            ask_prize_winners_soon(self.bot, engine, guild_id, giveaway_id, send_chat=send_chat)
        except Exception as e:
            logger.warning(f"[giveaway] asking prize winners failed: {e}")

    async def handle_giveaway_event(self, action, data):
        """Handle giveaway events from dashboard"""
        logger.info(f"🎁 Giveaway event: {action}")

        try:
            guild_id = data.get("discord_server_id")
            giveaway_id = data.get("giveaway_id")

            if not guild_id:
                logger.warning("⚠️ No guild_id in giveaway event")
                return

            # Convert guild_id to int (may come as string from JSON)
            guild_id = int(guild_id)

            # Get giveaway manager for this guild
            if not hasattr(self.bot, "giveaway_managers"):
                logger.warning("⚠️ Giveaway managers not initialized on bot")
                return

            giveaway_manager = self.bot.giveaway_managers.get(guild_id)
            if not giveaway_manager:
                logger.warning(f"⚠️ No giveaway manager found for guild {guild_id}")
                logger.info(f"   Available guilds: {list(self.bot.giveaway_managers.keys())}")
                return

            guild = self.bot.get_guild(guild_id)
            guild_name = guild.name if guild else str(guild_id)

            if action == "giveaway_started":
                logger.info(f"▶️  Starting giveaway {giveaway_id} for guild {guild_id}")

                # Reload active giveaways from database
                active_giveaways = await giveaway_manager.load_active_giveaways()
                started_giveaway = next((g for g in active_giveaways if g["id"] == giveaway_id), None)

                if started_giveaway:
                    giveaway_title = started_giveaway.get("title", "New Giveaway")
                    entry_method = started_giveaway.get("entry_method", "keyword")
                    discord_channel_id = started_giveaway.get("discord_channel_id")

                    # Discord-hosted: post the interactive panel (Join button +
                    # entry count + optional countdown) to the giveaway's own
                    # channel instead of the generic announcement embed.
                    if entry_method == "discord":
                        try:
                            from features.giveaway.giveaway_panel import post_panel

                            await post_panel(
                                self.bot,
                                engine,
                                guild_id,
                                started_giveaway,
                            )
                        except Exception as panel_error:
                            logger.error(f"❌ Failed to post giveaway panel: {panel_error}", exc_info=True)
                        logger.info(f"✅ Giveaway {giveaway_id} started (Discord-hosted): {giveaway_title}")
                        return

                    # What this server wants announced, and where. Read fresh so
                    # a dashboard toggle applies to the very next giveaway.
                    from features.giveaway.giveaway_panel import announce_settings, resolve_announce_channel

                    policy = announce_settings(engine, guild_id, "started")

                    # A gated chat giveaway (a role, an entry list, or either)
                    # says so up front, as the Discord panel's "Requires @role"
                    # line does: the bot answers only one turned-away chatter per
                    # 30 seconds.
                    from features.giveaway.entry_lists import entry_requirement

                    required_role_id = started_giveaway.get("required_role_id")
                    entry_list = started_giveaway.get("entry_list")
                    active_only = bool(started_giveaway.get("list_active_only"))
                    who, list_hint = entry_requirement(
                        engine, guild, guild_id, required_role_id, entry_list, active_only
                    )

                    # Announce in Discord — the channel configured for started
                    # announcements first, then this giveaway's own channel, and
                    # only then the guild's raffle channel.
                    channel = None
                    if policy["discord"]:
                        # Only reached by chat giveaways — Discord-hosted ones
                        # returned above after posting their panel. The
                        # giveaway's own channel is consulted directly only when
                        # nothing is configured for started announcements;
                        # resolve_announce_channel applies the same order itself
                        # and covers every other case.
                        if not policy["channel_id"] and discord_channel_id:
                            channel = self.bot.get_channel(int(discord_channel_id))
                        if channel is None:
                            channel = await resolve_announce_channel(
                                self.bot, engine, guild_id, giveaway_id, kind="started"
                            )
                    else:
                        logger.info(f"[giveaway] start Discord announcement disabled for guild {guild_id}")

                    if channel:
                        import discord

                        embed = discord.Embed(
                            title="🎁 New Giveaway Started!", description=giveaway_title, color=0x00FF00
                        )

                        if entry_method == "keyword":
                            keyword = started_giveaway.get("keyword", "")
                            embed.add_field(name="How to Enter", value=f"Type `{keyword}` in Kick chat!", inline=False)
                        elif entry_method == "active_chatter":
                            messages_required = started_giveaway.get("messages_required", 10)
                            time_window = started_giveaway.get("time_window_minutes", 10)
                            embed.add_field(
                                name="How to Enter",
                                value=f"Send {messages_required} unique messages in {time_window} minutes in Kick chat!",
                                inline=False,
                            )

                        if who:
                            who_here, _ = entry_requirement(
                                engine, guild, guild_id, required_role_id, entry_list, active_only, mention_role=True
                            )
                            value = who_here[0].upper() + who_here[1:]
                            if required_role_id:
                                value += ", with Kick or Twitch linked here"
                            embed.add_field(
                                name="Who Can Enter",
                                value=f"{value}." + (f"\n{list_hint}" if list_hint else ""),
                                inline=False,
                            )

                        allow_multiple = started_giveaway.get("allow_multiple_entries", False)
                        if allow_multiple:
                            max_entries = started_giveaway.get("max_entries_per_user", 5)
                            embed.add_field(
                                name="Multiple Entries",
                                value=f"You can enter up to {max_entries} times!",
                                inline=False,
                            )

                        await channel.send(embed=embed)
                        logger.info(f"✅ Announced giveaway start in Discord")

                    # Announce in stream chat (Kick/Twitch), unless the server
                    # turned started announcements off for chat.
                    if not policy["chat"]:
                        logger.info(f"[giveaway] start chat announcement disabled for guild {guild_id}")
                    elif self.send_message_callback:
                        if entry_method == "keyword":
                            keyword = started_giveaway.get("keyword", "")
                            message = f"🎁 GIVEAWAY STARTED: {giveaway_title} | Type {keyword} to enter!"
                        else:
                            message = f"🎁 GIVEAWAY STARTED: {giveaway_title} | Be active in chat to enter!"
                        if who:
                            message += f" Only for {who}." + (f" {list_hint}" if list_hint else "")

                        await self.announce_in_chat(message, guild_id=guild_id)
                        logger.info(f"✅ Announced giveaway start in Kick chat")

                    logger.info(f"✅ Giveaway {giveaway_id} started: {giveaway_title}")

            elif action == "giveaway_updated":
                # An operator edited a RUNNING giveaway on the dashboard (title,
                # description, winner count, role gate). Re-render the live panel
                # so entrants see the change on the message they already have.
                #
                # The panel builder re-reads the row itself, so nothing from the
                # payload is trusted here beyond which giveaway to refresh —
                # that also means a dropped event self-corrects on the next join.
                fields = data.get("fields") or []
                logger.info(
                    f"✏️  [giveaway] {giveaway_id} edited ({', '.join(fields) or 'no fields'}); refreshing panel"
                )
                # Chat entries re-read the role requirement themselves; this keeps
                # the cached title (named in their refusal replies) current.
                try:
                    await giveaway_manager.load_active_giveaways()
                except Exception as e:
                    logger.warning(f"[giveaway] active giveaway reload after edit failed: {e}")
                try:
                    from features.giveaway.giveaway_panel import refresh_panel

                    await refresh_panel(self.bot, engine, guild_id, giveaway_id)
                except Exception as e:
                    logger.warning(f"[giveaway] panel refresh after edit failed: {e}")

            elif action == "giveaway_stopped":
                logger.info(f"⏹️  Stopping giveaway {giveaway_id} for guild {guild_id}")

                # Winners already drawn before the stop. A multi-winner giveaway
                # holds its announcement until the cap is reached — if it is
                # stopped early, this is the only chance to post them.
                drawn_winners = []
                try:
                    with engine.connect() as conn:
                        rows = conn.execute(
                            text(
                                """
                                SELECT kick_username, discord_id FROM giveaway_winners
                                WHERE giveaway_id = :gid AND discord_server_id = :sid
                                ORDER BY drawn_at ASC
                                """
                            ),
                            {"gid": giveaway_id, "sid": str(guild_id)},
                        ).fetchall()
                    drawn_winners = [{"name": r[0], "discord_id": r[1]} for r in rows]
                except Exception as e:
                    logger.debug(f"[giveaway] stopped-winner lookup failed: {e}")

                # Close out the Discord panel if this giveaway had one: drop the
                # Join button so nobody can enter a stopped giveaway from a stale
                # message. Left in place (not deleted) as a record.
                try:
                    from features.giveaway.giveaway_panel import refresh_panel, winner_label

                    labels = [
                        winner_label({"display": w["name"], "discord_id": w["discord_id"]}) for w in drawn_winners
                    ]
                    await refresh_panel(self.bot, engine, guild_id, giveaway_id, ended=True, winners=labels or None)
                except Exception as panel_error:
                    logger.debug(f"[giveaway] panel close-out skipped: {panel_error}")

                # Post whoever was drawn, since the held announcement never fired.
                # Same winner-announcement policy as a normal draw — stopping a
                # giveaway must not route around a disabled announcement.
                from features.giveaway.giveaway_panel import announce_settings as _announce_settings

                stop_policy = _announce_settings(engine, guild_id, "winner")

                if drawn_winners and stop_policy["discord"]:
                    try:
                        from features.giveaway.giveaway_panel import resolve_announce_channel, winner_label

                        channel = await resolve_announce_channel(self.bot, engine, guild_id, giveaway_id, kind="winner")
                        if channel:
                            import discord

                            joined = ", ".join(
                                winner_label({"display": w["name"], "discord_id": w["discord_id"]})
                                for w in drawn_winners
                            )
                            plural = len(drawn_winners) != 1
                            embed = discord.Embed(
                                title="Giveaway Winners" if plural else "Giveaway Winner",
                                color=0xFFD700,
                            )
                            embed.add_field(name="Winners" if plural else "Winner", value=joined, inline=False)
                            await channel.send(content=f"Congratulations {joined}!", embed=embed)
                            logger.info(f"✅ Announced winner(s) on stop: {joined}")
                    except Exception as e:
                        logger.warning(f"[giveaway] stop announce failed: {e}")

                # Clean up active giveaways cache
                if hasattr(giveaway_manager, "active_giveaways"):
                    giveaway_manager.active_giveaways = [
                        g for g in giveaway_manager.active_giveaways if g["id"] != giveaway_id
                    ]
                logger.info(f"✅ Giveaway {giveaway_id} stopped")

                # Announce in stream chat — skipped for Discord-hosted giveaways
                # (their entrants are Discord members, not stream chatters), and
                # skipped when the server turned giveaway chat announcements off:
                # this notice rides along with the held winner announcement above.
                from features.giveaway.giveaway_panel import is_discord_hosted as _is_dh

                if not stop_policy["chat"]:
                    logger.info(f"[giveaway] stop chat announcement disabled for guild {guild_id}")
                elif self.send_message_callback and not _is_dh(engine, giveaway_id):
                    await self.announce_in_chat("Giveaway has been stopped by moderators.", guild_id=guild_id)

                # The winners drawn before the stop were just announced: ask
                # them where to send their prize.
                if drawn_winners:
                    self._ask_prize_winners(guild_id, giveaway_id, chat=stop_policy["chat"])

            elif action == "giveaway_payout_set":
                # The dashboard put a prize amount on a giveaway whose entries
                # had closed, or asked for its winners to be asked: ask the ones
                # nobody asked yet, under the winner announcement's chat policy.
                from features.giveaway.giveaway_panel import announce_settings

                policy = announce_settings(engine, guild_id, "winner")
                self._ask_prize_winners(guild_id, giveaway_id, chat=policy["chat"])

            elif action == "giveaway_winner":
                winner = data.get("winner_username")
                winner_discord_id = data.get("winner_discord_id")
                discord_channel_id = data.get("discord_channel_id")
                giveaway_title = data.get("giveaway_title", "Giveaway")
                delay_announcement = data.get("delay_announcement", False)
                # A multi-winner giveaway is drawn one at a time; the dashboard
                # sets `announce` only on the LAST draw (cap reached, or the
                # entry pool ran out), so Discord gets one message naming every
                # winner instead of one per draw. Absent = announce (older
                # dashboard builds, and every single-winner giveaway).
                should_announce = data.get("announce", True)
                all_winners = data.get("winners") or []

                if not winner:
                    logger.warning("⚠️ No winner in giveaway_winner event")
                    return

                logger.info(f"🎉 Winner drawn: {winner}" + ("" if should_announce else " (holding announcement)"))

                if not should_announce:
                    # More winners still to draw: leave the panel live and post
                    # nothing. The console already shows the winner.
                    return

                # If delay requested, wait 7 seconds for OBS animation to complete (6s animation + 1s buffer)
                if delay_announcement:
                    logger.info(f"⏳ Waiting 7 seconds for animation to complete...")
                    await asyncio.sleep(7)

                # Close out the Discord panel (if this giveaway had one) so the
                # message shows the winners and the Join button is gone.
                try:
                    from features.giveaway.giveaway_panel import refresh_panel, winner_label

                    panel_names = (
                        [
                            winner_label({"display": w.get("name"), "discord_id": w.get("discord_id")})
                            for w in all_winners
                        ]
                        if all_winners
                        else [winner]
                    )
                    await refresh_panel(self.bot, engine, guild_id, giveaway_id, ended=True, winners=panel_names)
                except Exception as panel_error:
                    logger.debug(f"[giveaway] panel winner update skipped: {panel_error}")

                # Where this server wants winners announced, read fresh so a
                # dashboard change applies to the very next draw.
                from features.giveaway.giveaway_panel import announce_settings, resolve_announce_channel

                policy = announce_settings(engine, guild_id, "winner")

                # resolve_announce_channel owns the ordering (configured channel,
                # the giveaway's own channel, then the raffle channel) AND the
                # Discord-hosted override, so it is asked first whenever this
                # server has configured a channel. The payload's channel is only
                # consulted when there is no configured one, as a hint that saves
                # a lookup.
                channel = None
                if policy["discord"]:
                    if not policy["channel_id"] and discord_channel_id:
                        channel = self.bot.get_channel(int(discord_channel_id))
                    if channel is None:
                        channel = await resolve_announce_channel(self.bot, engine, guild_id, giveaway_id, kind="winner")
                else:
                    logger.info(f"[giveaway] winner Discord announcement disabled for guild {guild_id}")

                # Every winner drawn for this giveaway, oldest first. Falls back
                # to the single winner from the payload when the dashboard did
                # not send the full list.
                if not all_winners:
                    if not winner_discord_id:
                        try:
                            with engine.connect() as conn:
                                row = conn.execute(
                                    text(
                                        """
                                        SELECT discord_id FROM giveaway_winners
                                        WHERE giveaway_id = :gid AND kick_username = :name
                                        ORDER BY drawn_at DESC LIMIT 1
                                        """
                                    ),
                                    {"gid": giveaway_id, "name": winner},
                                ).fetchone()
                            if row and row[0]:
                                winner_discord_id = int(row[0])
                        except Exception as e:
                            logger.debug(f"[giveaway] winner discord_id lookup failed: {e}")
                    all_winners = [{"name": winner, "discord_id": winner_discord_id}]

                # Award leveling XP to every winner (giveaway win = 20 XP flat).
                try:
                    from features.levels.engine import award_xp

                    for w in all_winners:
                        w_discord_id = w.get("discord_id")
                        if w_discord_id:
                            await award_xp(
                                engine,
                                self.bot,
                                guild_id,
                                int(w_discord_id),
                                20,
                                source="giveaway",
                                username=w.get("name"),
                            )
                except Exception as e:
                    logger.warning(f"[levels] giveaway XP award failed: {e}")

                from features.giveaway.giveaway_panel import winner_label

                mentions = [
                    winner_label({"display": w.get("name"), "discord_id": w.get("discord_id")}) for w in all_winners
                ]
                joined = ", ".join(mentions)
                plural = len(mentions) != 1

                if channel:
                    import discord

                    embed = discord.Embed(
                        title="Giveaway Winners" if plural else "Giveaway Winner",
                        description=f"**{giveaway_title}**",
                        color=0xFFD700,
                    )
                    embed.add_field(name="Winners" if plural else "Winner", value=joined, inline=False)

                    # The mention must be in the message CONTENT to actually
                    # ping — Discord does not notify from inside an embed.
                    await channel.send(content=f"Congratulations {joined}!", embed=embed)
                    logger.info(f"✅ Announced giveaway winner(s) in Discord: {joined}")

                # Announce in stream chat — but NOT for Discord-hosted giveaways:
                # their entrants are Discord members, so a Kick/Twitch post is
                # noise to an audience that could not have entered.
                from features.giveaway.giveaway_panel import is_discord_hosted

                if not policy["chat"]:
                    logger.info(f"[giveaway] winner chat announcement disabled for guild {guild_id}")
                elif self.send_message_callback and not is_discord_hosted(engine, giveaway_id):
                    # Plain names: a <@id> mention renders as raw text in chat.
                    plain = ", ".join(str(w.get("name") or "") for w in all_winners)
                    message = f"GIVEAWAY WINNER{'S' if plural else ''}: {plain} won {giveaway_title}!"
                    await self.announce_in_chat(message, guild_id=guild_id)
                    logger.info(f"✅ Announced giveaway winner(s) in Kick chat: {plain}")

                # Every winner is known and announced: ask them where to send
                # their prize. A reroll's re-announcement asks only the new one.
                self._ask_prize_winners(guild_id, giveaway_id, chat=policy["chat"])

                # Clean up active giveaways cache
                if hasattr(giveaway_manager, "active_giveaways"):
                    giveaway_manager.active_giveaways = [
                        g for g in giveaway_manager.active_giveaways if g["id"] != giveaway_id
                    ]

        except Exception as e:
            logger.error(f"❌ Error handling giveaway event: {e}")
            import traceback

            traceback.print_exc()

    async def handle_stream_notification_event(self, action, data):
        """Handle stream notification events from dashboard - send Discord message when stream goes live"""
        logger.info(f"📺 Stream notification event: {action}")

        try:
            if action != "send":
                return

            channel_id = data.get("channel_id")
            streamer = data.get("streamer")
            discord_server_id = data.get("discord_server_id")
            is_test = data.get("test", False)

            if not channel_id or not streamer:
                logger.warning("⚠️ Missing channel_id or streamer in stream notification event")
                return

            import os

            import aiohttp

            from core.stream_notifications import (
                _alert_columns,
                _build_live_message,
                _stream_url,
                build_alert_components,
            )

            # Platform of this notification ('kick' | 'twitch'); the dashboard test
            # button sends it. Defaults to kick for legacy callers.
            platform = (data.get("platform") or "kick").lower()
            if platform not in ("kick", "twitch"):
                platform = "kick"

            stream_url = _stream_url(platform, streamer)

            bot_token = os.getenv("DISCORD_TOKEN")
            if not bot_token:
                logger.error("❌ DISCORD_TOKEN not configured")
                return

            # Load this platform's live-alert settings (Kick falls back to legacy).
            settings = {}
            if discord_server_id and engine:
                try:
                    from sqlalchemy import text

                    cols = _alert_columns(platform)
                    ph = ", ".join(f":k{i}" for i in range(len(cols)))
                    params = {"guild_id": discord_server_id}
                    params.update({f"k{i}": c for i, c in enumerate(cols)})
                    with engine.connect() as conn:
                        result = conn.execute(
                            text(
                                f"SELECT key, value FROM bot_settings "
                                f"WHERE discord_server_id = :guild_id AND key IN ({ph})"
                            ),
                            params,
                        ).fetchall()
                    settings = {key: value for key, value in result}
                except Exception as db_err:
                    logger.warning(f"⚠️ Failed to fetch notification settings: {db_err}")

            # Build the message via the shared builder (test ≡ real). Twitch gets its
            # correct no-video message for free.
            message_content, footer_text = _build_live_message(settings, platform, streamer, "", "")

            # 30s timeout + footer posted INDEPENDENTLY of the main POST's read
            # outcome: Discord can accept the alert but be slow to return, and a
            # tight timeout / nesting the footer inside the open response dropped
            # the footer. The two messages are unrelated Discord objects (the
            # footer needs no message id). Matches the real go-live path.
            headers = {"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"}
            channel_url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession() as session:
                # Action-row link buttons (primary Watch Stream + any custom buttons),
                # built from the same per-platform settings as the real go-live post.
                # Built inside the session so app:<name> emoji tokens resolve against
                # the bot's application emojis over the same connection.
                components = await build_alert_components(settings, platform, stream_url, session, bot_token)
                try:
                    async with session.post(
                        channel_url,
                        headers=headers,
                        json={"content": message_content, "components": components},
                        timeout=timeout,
                    ) as resp:
                        if resp.status in [200, 201]:
                            test_label = " (TEST)" if is_test else ""
                            logger.info(f"✅ Discord stream notification sent to channel {channel_id}{test_label}")
                        else:
                            error_text = await resp.text()
                            logger.error(f"❌ Failed to send Discord notification: {resp.status} - {error_text[:200]}")
                except asyncio.TimeoutError:
                    logger.warning("⚠️ Timed out reading Discord response for alert (may have posted)")

                # If footer is set, send it as a follow-up message (independent of
                # the main POST's read outcome).
                if footer_text:
                    await asyncio.sleep(0.5)
                    try:
                        async with session.post(
                            channel_url,
                            headers=headers,
                            json={"content": f"-# {footer_text}"},
                            timeout=timeout,
                        ) as footer_resp:
                            if footer_resp.status not in [200, 201]:
                                footer_err = (await footer_resp.text())[:200]
                                logger.warning(f"⚠️ Failed to send footer: {footer_resp.status} - {footer_err}")
                    except asyncio.TimeoutError:
                        logger.warning("⚠️ Timed out reading Discord response for footer (may have posted)")

        except Exception as e:
            logger.error(f"❌ Error handling stream notification event: {e}")
            import traceback

            traceback.print_exc()

    async def announce_raffle_winners(self, winners, prize_description, guild_id=None):
        """Announce raffle winner(s) to Discord raffle announcement channel

        Args:
            winners: List of winner data dicts
            prize_description: Description of the prize
            guild_id: Server ID for multi-server support (optional)
        """
        try:
            channel_id = None

            # Multi-server: Get channel from guild-specific settings
            if guild_id:
                try:
                    # Import get_guild_settings directly from bot module
                    from bot import get_guild_settings

                    guild_settings = get_guild_settings(int(guild_id))
                    if guild_settings:
                        channel_id = guild_settings.get_int("raffle_announcement_channel_id")
                        logger.info(f"[Raffle] Got channel_id {channel_id} from guild settings for guild {guild_id}")
                except ImportError as ie:
                    logger.info(f"[Raffle] Could not import get_guild_settings: {ie}")
                except Exception as e:
                    logger.info(f"[Raffle] Error getting guild settings: {e}")

            def build_verify_block(w):
                """Per-winner proof hash + 'Verify this draw' deep link.

                Returns '' when we lack a proof hash or draw id, so the
                announcement degrades gracefully (no broken/empty link). The
                link resolves per server: subdomain host when one exists,
                otherwise the apex with ?server=<slug> (subdomain-less
                free-tier workspaces).
                """
                proof_hash = w.get("proof_hash")
                draw_id = w.get("draw_id")
                lines = []
                if proof_hash:
                    lines.append(f"**Proof**: `{proof_hash[:16]}…`")
                if draw_id:
                    verify_url = get_server_public_page_url(engine, guild_id, f"/provably-fair/winners?draw={draw_id}")
                    lines.append(f"🔍 [Verify this draw]({verify_url})")
                return ("\n" + "\n".join(lines)) if lines else ""

            # Fallback to global settings manager
            if not channel_id and hasattr(self.bot, "settings_manager"):
                channel_id = self.bot.settings_manager.get_int("raffle_announcement_channel_id")
                if channel_id:
                    logger.info(f"[Raffle] Got channel_id {channel_id} from global settings_manager")

            if not channel_id:
                logger.warning(
                    f"⚠️ Raffle announcement channel not configured for server {guild_id}, skipping announcement"
                )
                return

            channel = self.bot.get_channel(channel_id)
            if not channel:
                # Try to fetch the channel if not in cache
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except Exception as e:
                    logger.warning(f"⚠️ Raffle announcement channel {channel_id} not found: {e}")
                    return

            # Single or multiple winners
            if len(winners) == 1:
                winner = winners[0]

                # Safely get winner data with defaults
                winner_discord_id = winner.get("winner_discord_id")
                winner_kick_name = winner.get("winner_kick_name", "Unknown")
                winning_ticket = winner.get("winning_ticket", "?")
                total_tickets = winner.get("total_tickets", 0)
                win_probability = winner.get("win_probability", 0)

                # Try to mention winner
                if winner_discord_id:
                    try:
                        discord_user = await self.bot.fetch_user(winner_discord_id)
                        mention = discord_user.mention
                    except:
                        mention = f"Discord ID: {winner_discord_id}"
                else:
                    mention = "Unknown User"

                message = f"""
🎉 **RAFFLE WINNER DRAWN!** 🎉

**Winner**: {winner_kick_name} ({mention})
**Winning Ticket**: #{winning_ticket} out of {total_tickets:,}
**Win Probability**: {win_probability:.2f}%
**Prize**: {prize_description or 'Monthly Raffle Prize'}{build_verify_block(winner)}

Congratulations! Please contact an admin to claim your prize! 🎊
                """.strip()

                await channel.send(message)
                logger.info(f"✅ Raffle winner announced in Discord channel {channel_id}")
            else:
                # Multiple winners
                message = (
                    f"🎉 **RAFFLE WINNERS DRAWN!** 🎉\n\n**Prize**: {prize_description or 'Monthly Raffle Prize'}\n\n"
                )

                for i, winner in enumerate(winners, 1):
                    # Safely get winner data with defaults
                    winner_discord_id = winner.get("winner_discord_id")
                    winner_kick_name = winner.get("winner_kick_name", "Unknown")
                    winning_ticket = winner.get("winning_ticket", "?")
                    total_tickets = winner.get("total_tickets", 0)
                    win_probability = winner.get("win_probability", 0)

                    if winner_discord_id:
                        try:
                            discord_user = await self.bot.fetch_user(winner_discord_id)
                            mention = discord_user.mention
                        except:
                            mention = f"Discord ID: {winner_discord_id}"
                    else:
                        mention = "Unknown User"

                    message += f"**{i}. {winner_kick_name}** ({mention})\n"
                    message += f"   • Ticket #{winning_ticket}/{total_tickets:,} ({win_probability:.2f}%)"
                    message += build_verify_block(winner).replace("\n", "\n   • ")
                    message += "\n\n"

                message += "Congratulations to all winners! Please contact an admin to claim your prizes! 🎊"

                await channel.send(message)
                logger.info(f"✅ {len(winners)} raffle winners announced in Discord channel {channel_id}")

        except Exception as e:
            logger.error(f"❌ Error announcing raffle winners to Discord: {e}")
            import traceback

            traceback.print_exc()

    # ------------------------------------------------------------------
    # Clip buffer ownership
    #
    # The bot is the single owner of every rolling buffer. The dashboard cannot
    # hold one: it runs four gunicorn workers, so an in-process registry meant a
    # buffer started by one worker was invisible to the other three (status read
    # "inactive" 3 times in 4, clip creation failed just as often), and worker
    # recycling killed the ffmpeg process mid-recording.
    #
    # The dashboard drives this over Redis and reads state back from
    # `clip_buffer_status:<server_id>`; results for a clip request come back on
    # `clip_create_result:<request_id>`, mirroring the raffle-draw pattern.
    # ------------------------------------------------------------------

    BUFFER_STATUS_TTL = 120

    def _publish_buffer_status(self, server_id, channel_name=None):
        """Mirror a server's buffer state into Redis for the dashboard to read."""
        if not server_id:
            return
        try:
            from utils.clip_service import get_clip_manager

            manager = get_clip_manager()
            buf = manager.get_buffer(channel_name) if channel_name else None
            payload = {
                "active": bool(buf and buf.is_recording),
                "channel": channel_name,
                "clip_count": buf.get_segment_count() if buf else 0,
                "updated_at": time.time(),
            }
            self.client.setex(
                f"clip_buffer_status:{server_id}",
                self.BUFFER_STATUS_TTL,
                json.dumps(payload),
            )
        except Exception as e:
            logger.warning(f"⚠️ Could not publish buffer status for {server_id}: {e}")

    async def _start_buffer(self, server_id, channel_name):
        """Start (or adopt) the rolling buffer for a channel. Idempotent."""
        from utils.clip_service import get_clip_manager

        manager = get_clip_manager()
        existing = manager.get_buffer(channel_name)
        if existing and existing.is_recording:
            logger.info(f"🎬 Buffer already recording for {channel_name}")
            self._publish_buffer_status(server_id, channel_name)
            return True, "already_running"

        buffer = manager.create_buffer(channel_name)
        started = await buffer.start()
        self._publish_buffer_status(server_id, channel_name)
        if started:
            logger.info(f"🎬 Buffer started for {channel_name}")
            return True, "started"
        logger.warning(f"⚠️ Buffer failed to start for {channel_name} (stream offline?)")
        return False, "not_live"

    async def handle_clips_event(self, action, data):
        """Own the clip buffer and post finished clips to Discord."""
        server_id = data.get("discord_server_id")
        channel_name = (data.get("channel") or "").strip() or None

        if action == "buffer_start":
            if not channel_name:
                logger.warning("⚠️ buffer_start without a channel")
                return
            with server_context(server_id, None):
                await self._start_buffer(server_id, channel_name)
            return

        if action == "buffer_stop":
            from utils.clip_service import get_clip_manager

            manager = get_clip_manager()
            buffer = manager.get_buffer(channel_name) if channel_name else None
            if buffer:
                await buffer.stop()
                manager.remove_buffer(channel_name)
                logger.info(f"🛑 Buffer stopped for {channel_name}")
            self._publish_buffer_status(server_id, channel_name)
            return

        if action == "buffer_status":
            # Refresh on demand so a dashboard poll never reads a stale key.
            self._publish_buffer_status(server_id, channel_name)
            return

        if action == "create":
            task = asyncio.create_task(self._handle_clip_create(data))
            self._clip_create_tasks.add(task)
            task.add_done_callback(self._clip_create_tasks.discard)
            return

        if action == "optimize_uploaded":
            task = asyncio.create_task(self._run_uploaded_clip_optimization(data))
            self._clip_optimization_tasks.add(task)
            task.add_done_callback(self._clip_optimization_tasks.discard)
            return

        if action != "uploaded":
            return

        await self._post_clip_to_discord(
            channel_id=data.get("channel_id"),
            watch_url=data.get("watch_url"),
            filename=data.get("filename") or "clip",
            title=(data.get("title") or "").strip(),
            uploaded_by=data.get("uploaded_by"),
        )

    async def _run_uploaded_clip_optimization(self, data):
        """Bound CPU-heavy clip encodes so concurrent saves do not starve the bot."""
        async with self._clip_optimization_semaphore:
            await self._handle_uploaded_clip_optimization(data)

    async def _handle_uploaded_clip_optimization(self, data):
        """Conditionally shrink a manual upload without blocking Redis delivery."""
        server_id = data.get("discord_server_id")
        filename = os.path.basename(data.get("filename") or "")
        original_watch_url = data.get("watch_url")

        async def announce(watch_url, announced_filename):
            # New uploads are stored and optimized independently from Discord
            # delivery. Retain support for older events that explicitly included
            # a channel, without producing a misleading missing-channel warning.
            if not data.get("channel_id"):
                return
            await self._post_clip_to_discord(
                channel_id=data.get("channel_id"),
                watch_url=watch_url,
                filename=announced_filename,
                title=(data.get("title") or "").strip(),
                uploaded_by=data.get("uploaded_by"),
            )

        if not filename or not data.get("clip_id"):
            logger.warning("Clip optimization event missing clip id or filename")
            await announce(original_watch_url, filename or "clip")
            return

        lock_key = f"clip_optimize:{server_id}:{data['clip_id']}"
        try:
            if self.client and not self.client.set(lock_key, "1", nx=True, ex=600):
                logger.info("Clip optimization already claimed for %s", filename)
                return
        except Exception as e:
            logger.warning("Could not claim clip optimization lock for %s: %s", filename, e)

        from utils import object_storage

        with server_context(server_id, None):
            try:
                with tempfile.TemporaryDirectory(prefix="wagerlabs-clip-") as temp_dir:
                    source_path = os.path.join(temp_dir, filename)
                    if not await asyncio.to_thread(
                        object_storage.download_file, object_storage.clip_key(filename), source_path
                    ):
                        raise RuntimeError("source clip download failed")

                    probe = await asyncio.create_subprocess_exec(
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,codec_name,pix_fmt,width,height,avg_frame_rate,r_frame_rate:format=bit_rate,duration",
                        "-of",
                        "json",
                        source_path,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        stdout, stderr = await asyncio.wait_for(probe.communicate(), timeout=30)
                    except asyncio.TimeoutError:
                        probe.kill()
                        await probe.wait()
                        raise RuntimeError("ffprobe timed out")
                    if probe.returncode != 0:
                        raise RuntimeError(f"ffprobe failed: {stderr.decode(errors='replace')[:300]}")

                    metadata = json.loads(stdout)
                    streams = metadata.get("streams") or []
                    video = next((s for s in streams if s.get("codec_type") == "video"), {})
                    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
                    width = int(video.get("width") or 0)
                    height = int(video.get("height") or 0)
                    scale_factor = min(1.0, 1920 / width, 1080 / height) if width and height else 1.0
                    output_width = max(2, int(width * scale_factor) // 2 * 2) if width else None
                    output_height = max(2, int(height * scale_factor) // 2 * 2) if height else None
                    bit_rate = int((metadata.get("format") or {}).get("bit_rate") or 0)
                    duration = float((metadata.get("format") or {}).get("duration") or 0)
                    frame_rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
                    try:
                        numerator, denominator = frame_rate.split("/", 1)
                        fps = round(float(numerator) / float(denominator), 3) if float(denominator) else None
                    except (TypeError, ValueError):
                        fps = None
                    source_size = os.path.getsize(source_path)
                    source_metadata = {
                        "size_bytes": source_size,
                        "codec": video.get("codec_name"),
                        "fps": fps,
                        "quality": "Original",
                        "width": width or None,
                        "height": height or None,
                        "duration": round(duration, 3) if duration else None,
                        "bitrate": bit_rate or None,
                    }
                    if engine is None:
                        raise RuntimeError("database unavailable")
                    with engine.begin() as conn:
                        source_update = conn.execute(
                            text(
                                "UPDATE clips SET source_metadata = CAST(:metadata AS JSONB), "
                                "optimization_status = 'processing', optimization_progress = 0, "
                                "optimization_started_at = COALESCE(optimization_started_at, CURRENT_TIMESTAMP) "
                                "WHERE id = :clip_id AND discord_server_id = :server_id"
                            ),
                            {
                                "metadata": json.dumps(source_metadata),
                                "clip_id": int(data["clip_id"]),
                                "server_id": int(server_id),
                            },
                        )
                    if source_update.rowcount != 1:
                        logger.warning("Clip %s disappeared before it could be inspected", filename)
                        return
                    compatibility_required = (
                        filename.lower().endswith(".webm")
                        or video.get("codec_name") != "h264"
                        or video.get("pix_fmt") != "yuv420p"
                        or audio.get("codec_name") not in {None, "aac"}
                        or width > 1920
                        or height > 1080
                    )
                    force_optimization = bool(data.get("force_optimization"))
                    if not force_optimization and not compatibility_required and bit_rate and bit_rate <= 5_000_000:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "UPDATE clips SET optimization_status = 'skipped_efficient', "
                                    "optimization_progress = 100, was_optimized = FALSE "
                                    "WHERE id = :clip_id AND discord_server_id = :server_id"
                                ),
                                {"clip_id": int(data["clip_id"]), "server_id": int(server_id)},
                            )
                        logger.info("Clip %s already uses an efficient compatible encoding", filename)
                        await announce(original_watch_url, filename)
                        return

                    stem = os.path.splitext(filename)[0]
                    optimized_filename = f"{stem}.mp4"
                    output_path = os.path.join(temp_dir, f"{stem}-optimized.mp4")
                    command = [
                        "ffmpeg",
                        "-y",
                        "-i",
                        source_path,
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a:0?",
                        "-vf",
                        "scale=min(1920\\,iw):min(1080\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2",
                        "-c:v",
                        "libx264",
                        "-preset",
                        os.getenv("CLIP_OUTPUT_PRESET", "fast"),
                        "-crf",
                        os.getenv("CLIP_OUTPUT_CRF", "24"),
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        os.getenv("CLIP_BUFFER_AUDIO_BITRATE", "96k"),
                        "-movflags",
                        "+faststart",
                        "-progress",
                        "pipe:1",
                        "-nostats",
                        output_path,
                    ]
                    process = await asyncio.create_subprocess_exec(
                        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    stderr_task = asyncio.create_task(process.stderr.read())

                    async def monitor_encode_progress():
                        last_progress = 0
                        last_update_at = 0.0
                        while True:
                            line = await process.stdout.readline()
                            if not line:
                                break
                            key, separator, value = line.decode(errors="replace").strip().partition("=")
                            if not separator or key not in {"out_time_us", "out_time_ms"} or not duration:
                                continue
                            try:
                                progress = min(99, max(0, int((int(value) / 1_000_000) / duration * 100)))
                            except (TypeError, ValueError, ZeroDivisionError):
                                continue
                            now = time.monotonic()
                            if progress <= last_progress or now - last_update_at < 1:
                                continue
                            with engine.begin() as conn:
                                conn.execute(
                                    text(
                                        "UPDATE clips SET optimization_progress = :progress "
                                        "WHERE id = :clip_id AND discord_server_id = :server_id "
                                        "AND optimization_status = 'processing'"
                                    ),
                                    {
                                        "progress": progress,
                                        "clip_id": int(data["clip_id"]),
                                        "server_id": int(server_id),
                                    },
                                )
                            last_progress = progress
                            last_update_at = now
                        await process.wait()
                        return await stderr_task

                    try:
                        stderr = await asyncio.wait_for(
                            monitor_encode_progress(),
                            timeout=max(60, int(os.getenv("CLIP_UPLOAD_ENCODE_TIMEOUT_SECONDS", "600"))),
                        )
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()
                        await stderr_task
                        raise RuntimeError("ffmpeg timed out")
                    if process.returncode != 0:
                        raise RuntimeError(f"ffmpeg failed: {stderr.decode(errors='replace')[-500:]}")

                    original_size = source_size
                    optimized_size = os.path.getsize(output_path)
                    savings = 1 - (optimized_size / original_size)
                    minimum_savings = 0 if force_optimization else 0.15
                    if not compatibility_required and savings <= minimum_savings:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "UPDATE clips SET optimization_status = 'skipped_not_smaller', "
                                    "optimization_progress = 100, was_optimized = FALSE "
                                    "WHERE id = :clip_id AND discord_server_id = :server_id"
                                ),
                                {"clip_id": int(data["clip_id"]), "server_id": int(server_id)},
                            )
                        logger.info("Keeping original %s; optimization saved only %.1f%%", filename, savings * 100)
                        await announce(original_watch_url, filename)
                        return

                    new_key = object_storage.clip_key(optimized_filename)
                    if not await asyncio.to_thread(object_storage.put_file, new_key, output_path, "video/mp4"):
                        raise RuntimeError("optimized upload failed")

                    base_url = self._server_base_url(server_id)
                    clip_url = f"{base_url}/clips/file/{optimized_filename}"
                    watch_url = f"{base_url}/clips/watch/{optimized_filename}"
                    optimized_metadata = {
                        "size_bytes": optimized_size,
                        "codec": "h264",
                        "fps": fps,
                        "quality": f"CRF {os.getenv('CLIP_OUTPUT_CRF', '24')}",
                        "width": output_width,
                        "height": output_height,
                        "duration": round(duration, 3) if duration else None,
                        "bitrate": round(optimized_size * 8 / duration) if duration else None,
                    }
                    with engine.begin() as conn:
                        updated = conn.execute(
                            text(
                                "UPDATE clips SET filename = :filename, clip_url = :clip_url, "
                                "file_size = :size, video_width = COALESCE(:width, video_width), "
                                "video_height = COALESCE(:height, video_height), "
                                "optimized_metadata = CAST(:metadata AS JSONB), "
                                "optimization_status = 'completed', optimization_progress = 100, "
                                "was_optimized = TRUE "
                                "WHERE id = :clip_id AND discord_server_id = :server_id"
                            ),
                            {
                                "filename": optimized_filename,
                                "clip_url": clip_url,
                                "size": optimized_size,
                                "width": output_width,
                                "height": output_height,
                                "metadata": json.dumps(optimized_metadata),
                                "clip_id": int(data["clip_id"]),
                                "server_id": int(server_id),
                            },
                        )
                    if updated.rowcount != 1:
                        if optimized_filename != filename:
                            await asyncio.to_thread(object_storage.delete_object, new_key)
                        logger.warning("Clip %s disappeared before optimization completed", filename)
                        return
                    if optimized_filename != filename:
                        await asyncio.to_thread(object_storage.delete_object, object_storage.clip_key(filename))
                    logger.info(
                        "Optimized clip %s: %.1fMB -> %.1fMB (%.1f%% smaller)",
                        filename,
                        original_size / 1024 / 1024,
                        optimized_size / 1024 / 1024,
                        savings * 100,
                    )
                    await announce(watch_url, optimized_filename)
            except Exception as e:
                logger.error("Clip optimization failed for %s: %s", filename, e, exc_info=True)
                if engine is not None and data.get("clip_id") and server_id:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "UPDATE clips SET optimization_status = 'failed' "
                                    "WHERE id = :clip_id AND discord_server_id = :server_id"
                                ),
                                {"clip_id": int(data["clip_id"]), "server_id": int(server_id)},
                            )
                    except Exception as update_error:
                        logger.warning("Could not mark clip optimization failed: %s", update_error)
                await announce(original_watch_url, filename)

    async def _post_clip_to_discord(self, *, channel_id, watch_url, filename, title, uploaded_by=None):
        """Post a clip permalink so Discord unfurls it into a preview.

        MUST stay a plain-content message. Attaching a bot-authored embed
        suppresses the URL unfurl and replaces the preview with a static card —
        the same reason the go-live alert posts plain content plus a link button.
        """
        if not channel_id or not watch_url:
            logger.warning("⚠️ Clip post missing channel_id or watch_url")
            return

        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
        except Exception as e:
            # Deleted channel, revoked access, malformed id, or a transient API
            # error - all leave us with nothing to post to.
            logger.error(f"❌ Clip channel {channel_id} unavailable: {e}")
            return

        # The bare URL goes on its own line so Discord unfurls it. Subtext (-#)
        # keeps the attribution from competing with the preview.
        lines = [f"**{title}**" if title else "**New clip**", watch_url]
        if uploaded_by:
            lines.append(f"-# Clipped by {uploaded_by}")

        try:
            await channel.send(content="\n".join(lines))
            logger.info(f"✅ Clip {filename} posted to channel {channel_id}")
        except Exception as e:
            logger.error(f"❌ Failed to post clip to channel {channel_id}: {e}")

    def _store_clip(self, filename, local_path):
        """Move a finished clip into object storage. Blocking — call in a thread.

        The bot has no Railway volume, so local files are scratch: the clip is
        only reachable once the bucket holds it, and the dashboard serves it from
        there. The local copy is dropped afterwards to keep the container disk
        from filling up over a long stream.
        """
        from utils import object_storage

        if not object_storage.is_enabled():
            logger.error("❌ Object storage not configured on the bot - clip cannot be served")
            return False
        if not local_path or not os.path.exists(local_path):
            logger.error(f"❌ Clip file missing at {local_path}")
            return False

        ok = object_storage.put_file(object_storage.clip_key(filename), local_path, "video/mp4")
        if ok:
            try:
                os.remove(local_path)
            except OSError as e:
                logger.warning(f"⚠️ Could not delete local clip {local_path}: {e}")
        return ok

    def _server_base_url(self, server_id):
        """Public origin for a server's dashboard, used to build clip links."""
        try:
            from utils.server_urls import get_server_base_url

            return (get_server_base_url(engine, server_id) or "").rstrip("/")
        except Exception as e:
            logger.warning(f"⚠️ Could not resolve base URL for {server_id}: {e}")
            return ""

    def _clip_channel_id(self, server_id):
        """The Discord channel configured to receive clips, or None."""
        if not engine or not server_id:
            return None
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT value FROM bot_settings "
                        "WHERE key = 'clip_channel_id' AND discord_server_id = :guild_id"
                    ),
                    {"guild_id": server_id},
                ).fetchone()
            return (row[0] or "").strip() if row and row[0] else None
        except Exception as e:
            logger.warning(f"⚠️ Could not read clip_channel_id for {server_id}: {e}")
            return None

    def _record_clip_row(
        self,
        *,
        server_id,
        username,
        title,
        duration,
        clip_url,
        channel_name,
        filename,
        file_size,
        optimize_async=False,
    ):
        """Insert the clips row that backs the library listing and watch page."""
        if not engine:
            return None
        try:
            with engine.begin() as conn:
                row = conn.execute(
                    text(
                        """
                        INSERT INTO clips (kick_username, clip_title, clip_duration, clip_url,
                                           discord_server_id, kick_channel, filename, file_size,
                                           source_metadata, optimization_status,
                                           optimization_progress, optimization_started_at,
                                           was_optimized, created_at)
                        VALUES (:username, :title, :duration, :url, :guild_id, :channel,
                                :filename, :file_size, CAST(:source_metadata AS JSONB),
                                :optimization_status, 0,
                                CASE WHEN :optimize_async THEN CURRENT_TIMESTAMP ELSE NULL END,
                                FALSE, CURRENT_TIMESTAMP)
                        RETURNING id
                        """
                    ),
                    {
                        "username": username,
                        "title": title or None,
                        "duration": duration,
                        "url": clip_url,
                        "guild_id": server_id,
                        "channel": channel_name,
                        "filename": filename,
                        "file_size": file_size,
                        "source_metadata": json.dumps(
                            {
                                "size_bytes": file_size,
                                "codec": "h264",
                                "quality": "Original stream",
                                "duration": duration,
                            }
                        ),
                        "optimization_status": "pending" if optimize_async else "not_requested",
                        "optimize_async": optimize_async,
                    },
                ).fetchone()
                return row[0] if row else None
        except Exception as e:
            # The clip is stored and playable; losing the row only costs the
            # library listing, so this must not fail the request.
            logger.warning(f"⚠️ Could not record clip {filename}: {e}")
            return None

    async def _handle_clip_create(self, data):
        """Cut a clip from the live buffer, store it, and announce it.

        The reply goes back on a Redis key rather than the pub/sub channel: the
        dashboard request is still blocked waiting for a concrete result, and
        pub/sub has no addressing for that. Mirrors the raffle-draw handshake.
        """
        request_id = data.get("request_id")
        server_id = data.get("discord_server_id")
        channel_name = (data.get("channel") or "").strip()
        duration = int(data.get("duration") or 30)
        username = data.get("username") or "dashboard"
        title = (data.get("title") or "").strip()
        optimize_async = bool(data.get("optimize_async"))

        def reply(payload):
            if not request_id:
                return
            try:
                # Pushed onto a list, not SET: the dashboard waits with BLPOP, so
                # it wakes the instant this lands instead of polling for it. The
                # expiry covers the case where the caller already timed out.
                key = f"clip_create_result_v2:{request_id}"
                legacy_key = f"clip_create_result:{request_id}"
                pipe = self.client.pipeline()
                pipe.rpush(key, json.dumps(payload))
                pipe.expire(key, 120)
                # Keep the old string response during the rolling-deploy
                # window. Older dashboard workers still GET this key.
                pipe.setex(legacy_key, 60, json.dumps(payload))
                pipe.execute()
            except Exception as e:
                logger.warning(f"⚠️ Could not publish clip result {request_id}: {e}")

        from utils.clip_service import get_clip_manager

        manager = get_clip_manager()
        buffer = manager.get_buffer(channel_name) if channel_name else None

        if not buffer:
            reply({"success": False, "error": "no_buffer", "message": f"No buffer running for {channel_name}."})
            return
        if not buffer.is_recording:
            reply(
                {
                    "success": False,
                    "error": "not_recording",
                    "message": "Buffer is not recording. The stream may have gone offline.",
                }
            )
            return
        segments = buffer.get_segment_count()
        if segments < 3:
            reply(
                {
                    "success": False,
                    "error": "no_segments",
                    "message": f"Buffer still filling ({segments} segments). Try again in 30 seconds.",
                }
            )
            return

        try:
            result = await buffer.create_clip(
                duration,
                username,
                title,
                fast_remux=optimize_async,
            )
        except Exception as e:
            logger.error(f"❌ Clip creation failed for {channel_name}: {e}")
            reply({"success": False, "error": "clip_failed", "message": str(e)})
            return

        if not result or not result.get("success"):
            reply(result or {"success": False, "error": "clip_failed", "message": "Failed to create clip"})
            return

        filename = result.get("filename")
        local_path = result.get("filepath")
        stored = await asyncio.to_thread(self._store_clip, filename, local_path)
        if not stored:
            reply({"success": False, "error": "storage_failed", "message": "Clip made but could not be stored."})
            return

        base_url = self._server_base_url(server_id)
        watch_url = f"{base_url}/clips/watch/{filename}"
        clip_url = f"{base_url}/clips/file/{filename}"
        actual_duration = result.get("duration", duration)

        clip_id = self._record_clip_row(
            server_id=server_id,
            username=username,
            title=title,
            duration=actual_duration,
            clip_url=clip_url,
            channel_name=channel_name,
            filename=filename,
            file_size=result.get("file_size", 0),
            optimize_async=optimize_async,
        )

        reply(
            {
                "success": True,
                "filename": filename,
                "clip_url": clip_url,
                "watch_url": watch_url,
                "duration": actual_duration,
                "optimizing": bool(optimize_async and clip_id),
                "media_details": result.get("media_details"),
            }
        )

        if optimize_async and clip_id:
            task = asyncio.create_task(
                self._run_uploaded_clip_optimization(
                    {
                        "clip_id": clip_id,
                        "filename": filename,
                        "watch_url": watch_url,
                        "title": title,
                        "uploaded_by": username,
                        "discord_server_id": server_id,
                        "channel_id": None,
                        "force_optimization": True,
                    }
                )
            )
            self._clip_optimization_tasks.add(task)
            task.add_done_callback(self._clip_optimization_tasks.discard)

        clip_channel_id = self._clip_channel_id(server_id)
        if clip_channel_id:
            await self._post_clip_to_discord(
                channel_id=clip_channel_id,
                watch_url=watch_url,
                filename=filename,
                title=title,
                uploaded_by=username,
            )

        self._publish_buffer_status(server_id, channel_name)

    async def handle_subscriptions_event(self, action, data):
        """Handle subscription tier changes from the dashboard.

        On any tier change (Stripe webhook or super-admin override), the
        dashboard publishes here so the bot drops its local tier cache for that
        guild immediately — making chat-command gating reflect the new tier
        instantly instead of waiting for the ~60s cache TTL to expire.
        """
        if action != "tier_changed":
            return
        guild_id = data.get("discord_server_id")
        try:
            from utils.subscription_tier import invalidate_cache

            invalidate_cache(guild_id)
            logger.info(f"🔄 Tier cache invalidated for guild {guild_id}")
        except Exception as e:
            logger.warning(f"⚠️ Failed to invalidate tier cache for {guild_id}: {e}")

    async def handle_trivia_event(self, action, data):
        """Handle trivia CREATE / START / PAUSE / END from the dashboard.

        The dashboard has already written the row before publishing, so nothing
        in the payload is trusted beyond WHICH event changed — every handler
        below re-reads the row and renders from that. A dropped or duplicated
        Redis message therefore costs at most a stale panel, never a wrong one.

        Re-arming the ticker on every action is what makes PAUSE actually stop
        the clock: the scheduled expiry task is cancelled, and a later resume
        creates a new one from the fresh deadlines.
        """
        guild_id = data.get("discord_server_id")
        event_id = data.get("trivia_id")
        if not guild_id or not event_id:
            logger.warning("⚠️ [trivia] event missing discord_server_id or trivia_id")
            return

        try:
            guild_id = int(guild_id)
        except (TypeError, ValueError):
            logger.warning(f"⚠️ [trivia] bad discord_server_id: {data.get('discord_server_id')}")
            return

        try:
            from features.trivia.trivia_panel import fetch_event, post_panel, refresh_panel

            engine = get_engine()
            event = fetch_event(engine, event_id, guild_id)
            if not event:
                logger.warning(f"⚠️ [trivia] event {event_id} not found for guild {guild_id}")
                return

            ticker = getattr(self.bot, "trivia_ticker", None)

            if action == "created":
                logger.info(f"[trivia] creating panel for event {event_id}")
                await post_panel(self.bot, engine, event_id, guild_id)
                if ticker is not None:
                    # A created event is not running, so this only makes sure no
                    # stale schedule/registration survives from a previous event.
                    ticker.arm(event)
                return

            if action in ("started", "paused", "ended"):
                logger.info(f"[trivia] event {event_id} -> {action}")
                if ticker is not None:
                    if action == "started":
                        ticker.arm(event)
                    else:
                        ticker.release(event)
                await refresh_panel(self.bot, engine, event_id, guild_id, event=event)
                return

            logger.debug(f"[trivia] ignoring unknown action '{action}'")
        except Exception as e:
            logger.error(f"❌ [trivia] handling '{action}' for event {event_id} failed: {e}", exc_info=True)

    async def handle_bot_event(self, payload):
        """Handle events forwarded from the Gunicorn webhook process via Redis
        `bot_events`. Currently: Twitch chat messages routed into the shared chat
        handler so watchtime/points/!commands/bonus-hunt/slot/GTB work for Twitch."""
        event_type = payload.get("type")
        data = payload.get("data", {}) or {}

        if event_type == "oauth_notification":
            # The OAuth server runs in its own gunicorn process and publishes here
            # after committing a link row. Replaces a 5-second poll of the table;
            # bot.py keeps a slow sweep in case this event is missed.
            try:
                import sys as _sys

                _main = _sys.modules.get("__main__")
                process = getattr(_main, "process_oauth_notifications", None)
                if process is None:
                    from bot import process_oauth_notifications as process
                # Discord and database work can take seconds. Keep the shared
                # bot_events subscriber free to consume Twitch chat and other
                # realtime events while the drain runs in the background.
                asyncio.create_task(process())
            except Exception as e:
                logger.warning(f"⚠️ Failed to process oauth notification event: {e}")
            return

        if event_type == "stream_live_alert":
            # Go-live alerts are dispatched here by the gunicorn webhook process
            # rather than posted from it. That process runs a SINGLE worker and the
            # handler ran inline inside the inbound webhook request, so posting to
            # Discord there blocked the only worker serving Kick webhooks, Twitch
            # EventSub and OAuth for as long as Discord took to answer (up to ~60s
            # for alert + footer). Requests queued behind it until the edge proxy
            # returned its own 504 HTML page, which the handler then logged as a
            # bogus "Discord API error". Here there is no ingress to starve.
            #
            # create_task so a slow Discord call can't stall this shared subscriber
            # (same reasoning as the oauth_notification branch above).
            try:
                from core.stream_notifications import _post_discord_notification

                server_id = data.get("_server_id")
                if server_id is None:
                    logger.info("[StreamNotify] ⚠️ go-live alert missing _server_id, dropping")
                    return

                asyncio.create_task(
                    _post_discord_notification(
                        server_id,
                        data.get("streamer", ""),
                        data.get("title", ""),
                        data.get("category", ""),
                        data.get("platform", "kick"),
                    )
                )
            except Exception as e:
                logger.warning(f"⚠️ Failed to handle go-live alert event: {e}")
            return

        if event_type != "twitch_chat_message":
            logger.debug(f"[bot_events] Ignoring unknown type: {event_type}")
            return

        try:
            server_id = data.get("_server_id")
            msg = data.get("msg", {}) or {}
            if server_id is None:
                logger.info("[Twitch Chat] ⚠️ Missing _server_id, dropping message")
                return
            guild_id = int(server_id)

            # IMPORTANT: bot.py runs as the "__main__" module (python bot.py), so
            # its configured Bot/engine/kick_ws_manager live in sys.modules["__main__"].
            # `from bot import ...` would RE-IMPORT bot.py as a SECOND module with a
            # fresh, unconfigured Bot instance (no on_ready → guilds=0, no trackers).
            # Always resolve the live instances from __main__ to avoid that split.
            import sys as _sys

            _main = _sys.modules.get("__main__")
            engine = getattr(_main, "engine", None)
            kick_ws_manager = getattr(_main, "kick_ws_manager", None)
            if engine is None or kick_ws_manager is None:
                # Fallback for when bot IS imported as 'bot' (e.g. tests).
                from bot import engine, kick_ws_manager

            # Multi-platform paywall: Twitch is the secondary platform. If this
            # server also runs Kick (both configured) but lacks the 'multi_platform'
            # tier, skip Twitch chat. Single-platform Twitch is always allowed.
            try:
                from utils.bot_settings import BotSettingsManager
                from utils.subscription_tier import server_has_feature

                platforms_raw = BotSettingsManager(engine, guild_id).get("stream_platforms", "kick") or "kick"
                active = {p.strip() for p in str(platforms_raw).split(",") if p.strip()}
                if len(active) > 1 and not server_has_feature(engine, guild_id, "multi_platform"):
                    logger.debug(f"[Twitch Chat] Skipping (multi_platform not entitled) for {guild_id}")
                    return
            except Exception:
                pass  # never block chat on a gating hiccup

            # Preserve the REAL chatter display name (their Twitch name) so replies
            # address them correctly — e.g. "@MadcatsTV", not their canonical Kick
            # name. Identity crediting still uses the canonical username below.
            msg["display_username"] = msg.get("username", "")

            # Unified identity: remap the Twitch chatter to the viewer's canonical
            # username so username-keyed downstream tables (watchtime/points/GTB/
            # tickets) credit + dedupe to ONE shared viewer across platforms.
            try:
                from core.stream_links import resolve_canonical_identity

                _discord_id, canonical = resolve_canonical_identity(engine, msg.get("username", ""), guild_id, "twitch")
                if canonical:
                    msg["username"] = canonical
                    msg["sender_username"] = canonical
            except Exception as e:
                logger.debug(f"[Twitch Chat] canonical resolve skipped: {e}")

            guild = self.bot.get_guild(guild_id)
            guild_name = guild.name if guild else str(guild_id)

            await kick_ws_manager._handle_incoming_message(guild_id, guild_name, msg)
            logger.info(f"[Twitch Chat] 💬 Processed {msg.get('username')} via shared handler")
        except Exception as e:
            logger.error(f"[Twitch Chat] Error handling forwarded message: {e}")

    async def listen(self):
        """Listen for events on all dashboard channels"""
        if not self.enabled:
            logger.info("Redis subscriber not enabled, skipping...")
            return

        # Subscribe to all dashboard channels (webhook events disabled - using direct WebSocket)
        await asyncio.to_thread(self.pubsub.subscribe, *SUBSCRIBED_CHANNELS)

        if signing_enabled():
            logger.info("🎧 Redis subscriber listening (message signatures REQUIRED)...")
        else:
            logger.warning(
                "🎧 Redis subscriber listening WITHOUT message authentication - "
                "set REDIS_MSG_SECRET on the dashboard and bot to reject forged events."
            )

        while True:
            try:
                # Run blocking listen() in a thread to avoid blocking event loop
                message = await asyncio.to_thread(self.pubsub.get_message, timeout=1.0)

                if message and message["type"] == "message":
                    channel = message["channel"]
                    try:
                        payload = json.loads(message["data"])

                        # Reject forged commands: every publisher signs with the
                        # shared REDIS_MSG_SECRET. No-op when the secret is unset.
                        if not verify_payload(payload):
                            logger.warning(f"Dropped Redis message on {channel}: bad or missing signature")
                            continue

                        action = payload.get("action")
                        data = payload.get("data", {})

                        # Tag all logging for this event with its server. Events are
                        # processed sequentially, so one wrap covers every handler.
                        _sid = data.get("discord_server_id") if isinstance(data, dict) else None
                        _sname = None
                        if _sid is not None:
                            try:
                                _g = self.bot.get_guild(int(_sid))
                                _sname = _g.name if _g else None
                            except (ValueError, TypeError, AttributeError):
                                _sname = None

                        with server_context(_sid, _sname):
                            # Route to appropriate handler
                            if channel == "dashboard:slot_requests":
                                await self.handle_slot_requests_event(action, data)
                            elif channel == "dashboard:timed_messages":
                                await self.handle_timed_messages_event(action, data)
                            elif channel == "dashboard:gtb":
                                await self.handle_gtb_event(action, data)
                            elif channel == "dashboard:management":
                                await self.handle_management_event(action, data)
                            elif channel == "dashboard:raffle":
                                await self.handle_raffle_event(action, data)
                            elif channel == "dashboard:commands":
                                await self.handle_commands_event(action, data)
                            elif channel == "dashboard:point_shop":
                                await self.handle_point_shop_event(action, data)
                            elif channel == "dashboard:notifications":
                                await self.handle_notifications_event(action, data)
                            elif channel == "dashboard:bot_settings":
                                await self.handle_bot_settings_event(action, data)
                            elif channel == "dashboard:giveaway":
                                await self.handle_giveaway_event(action, data)
                            elif channel == "dashboard:stream_notification":
                                await self.handle_stream_notification_event(action, data)
                            elif channel == "dashboard:subscriptions":
                                await self.handle_subscriptions_event(action, data)
                            elif channel == "dashboard:tournament":
                                await self.handle_tournament_event(action, data)
                            elif channel == "dashboard:clips":
                                await self.handle_clips_event(action, data)
                            elif channel == "dashboard:trivia":
                                await self.handle_trivia_event(action, data)
                            elif channel == "dashboard:giveaway_verified":
                                try:
                                    from features.giveaway.giveaway_panel import process_giveaway_verification

                                    await process_giveaway_verification(self.bot, get_engine(), data)
                                except Exception as e:
                                    logger.error(f"Error handling giveaway verification: {e}")
                            elif channel == "bot_events":
                                # bot_events uses {type, data} rather than {action, data}.
                                await self.handle_bot_event(payload)

                    except json.JSONDecodeError as e:
                        logger.info(f"Failed to decode message: {e}")
                    except Exception as e:
                        logger.error(f"Error handling message: {e}")

                # Small delay to prevent busy loop
                await asyncio.sleep(0.01)

            except Exception as e:
                logger.info(f"Redis listener error: {e}")
                # Reconnect after delay
                await asyncio.sleep(5)
                if self.enabled:
                    # Resubscribe after error — same list as the initial subscribe.
                    await asyncio.to_thread(self.pubsub.subscribe, *SUBSCRIBED_CHANNELS)


async def start_redis_subscriber(bot, send_message_callback=None):
    """
    Start the Redis subscriber in the background with retry logic.

    Args:
        bot: Discord bot instance
        send_message_callback: Async function to send messages to Kick chat (e.g., send_kick_message)
    """
    subscriber = RedisSubscriber(bot, send_message_callback)

    if subscriber.enabled:
        # Auto-sync point shop embeds on bot startup for all guilds
        logger.debug("🔄 Auto-syncing point shop embeds on startup...")
        for guild in bot.guilds:
            # Scope each guild's sync logging to that guild; server_context auto-resets
            # on exit so the trailing context doesn't bleed into the listen() loop below.
            with server_context(guild.id, guild.name):
                try:
                    from bot import post_point_shop_to_discord

                    await post_point_shop_to_discord(bot, guild_id=guild.id, update_existing=True)
                    logger.debug(f"✅ Synced shop for {guild.name} (ID: {guild.id})")
                except ImportError:
                    logger.warning(f"⚠️  post_point_shop_to_discord not available - skipping auto-sync")
                    break  # Don't try other guilds if function doesn't exist
                except Exception as e:
                    logger.warning(f"⚠️  Failed to auto-sync shop: {e}")

        # Run the listener with automatic retry on connection failures
        retry_delay = 5
        max_delay = 60
        while True:
            try:
                await subscriber.listen()
            except Exception as e:
                logger.warning(f"⚠️  Redis subscriber error: {e} — retrying in {retry_delay}s")
                # Fully recreate the Redis client and pubsub for a clean reconnect
                try:
                    subscriber.pubsub.close()
                except Exception:
                    pass
                try:
                    subscriber.client.close()
                except Exception:
                    pass
                try:
                    subscriber.client = redis.from_url(
                        subscriber.redis_url,
                        decode_responses=True,
                        socket_connect_timeout=5,
                        socket_timeout=5,
                    )
                    subscriber.pubsub = subscriber.client.pubsub()
                    subscriber.enabled = True
                    logger.info("🔄 Redis subscriber client recreated")
                except Exception as re:
                    logger.warning(f"⚠️  Failed to recreate Redis client: {re}")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_delay)
            else:
                # listen() returned normally (shouldn't happen), reset delay
                retry_delay = 5
    else:
        logger.warning("⚠️  Redis subscriber disabled, bot will poll database instead")


# Example integration in your bot's main file:
"""
import asyncio
from redis_subscriber import start_redis_subscriber

# After your bot is defined and ready
@bot.event
async def on_ready():
    print(f'Logged in as {bot.user}')

    # Start Redis subscriber for dashboard events
    asyncio.create_task(start_redis_subscriber(bot))

    # Your other startup tasks...
"""
