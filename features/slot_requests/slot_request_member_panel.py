"""Member slot request panel (Components V2).

A panel any member can use to request a slot from Discord, for example while
the stream is offline and `!call` in chat is not an option. Posted with
`/slotrequestpanel`.

Distinct from `slot_request_panel.py`, which is the admin CONTROL panel
(pick random, open/close, limit, administrator-only). This one is member-facing.

Same rules as `!call` in chat: the request goes through
`SlotCallTracker.handle_slot_call`, so the open/closed state, blacklist,
cooldown, per-user limit, banned slots and duplicate check all apply, and the
request lands in the same queue, dashboard page and Discord slot-calls channel.
The only difference is where the answer goes: privately to the member in
Discord instead of into stream chat.

Requests are credited to the member's LINKED Kick/Twitch handle, never to their
Discord name. The queue, the per-user limit, the blacklist and pick-time rewards
are all keyed by that handle, so an unlinked member cannot use the panel, and a
linked member shares one limit across chat and Discord.

Persistence model (same as the GTB announcement and the point shop):
  * `SlotRequestMemberView.template()` is registered once via `bot.add_view()`
    in on_ready. It carries the `slot_member_request` custom_id, so buttons on
    panels posted BEFORE a restart re-bind their handler afterwards.
  * The callback is therefore stateless: it resolves the guild, the tracker and
    the member's linked handle from `interaction` + the DB on every click.
"""

import logging

import discord
from discord import app_commands
from discord.ext import commands
from sqlalchemy import text

from features.discord_app_commands import defer_slash_response

logger = logging.getLogger(__name__)

ACCENT = 0xFACC15  # Wagerlabs yellow
CUSTOM_ID = "slot_member_request"

NOT_LINKED = (
    "Link your Kick or Twitch account first with the Link Account panel in this server. "
    "Slot requests are credited to your linked account."
)


def _tracker_for(client, guild_id):
    """The guild's SlotCallTracker, or None (key type tolerant, like bot.py)."""
    trackers = getattr(client, "slot_call_trackers_by_guild", None) or {}
    return trackers.get(guild_id) or trackers.get(str(guild_id))


def linked_handle(engine, guild_id, discord_id):
    """The handle this member's requests are credited to, or None.

    Same ordering as `core.stream_links.resolve_canonical_identity` (prefer the
    Kick link, then the earliest one), so a member with both a Kick and a Twitch
    link is one requester, the same one their `!call` in chat counts as.
    `links.kick_name` is stored lowercase, which is also what the reward check
    at pick time matches on.
    """
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT LOWER(kick_name) FROM links
                    WHERE discord_id = :d AND discord_server_id = :sid AND kick_name IS NOT NULL
                    ORDER BY (platform <> 'kick'), linked_at ASC
                    LIMIT 1
                    """
                ),
                {"d": int(discord_id), "sid": int(guild_id)},
            ).fetchone()
        return row[0] if row else None
    except Exception as e:
        # Fail CLOSED: a DB blip must not let a request through uncredited.
        logger.error(f"[slot-member-panel] link lookup failed for {discord_id} in {guild_id}: {e}")
        return None


def _slot_requests_allowed(engine, guild_id):
    """The tier gate `!call` in chat applies (a free feature, gated for suspended servers)."""
    try:
        from utils.subscription_tier import server_has_feature

        return server_has_feature(engine, guild_id, "slot_requests")
    except Exception as e:
        logger.error(f"[slot-member-panel] tier check failed for {guild_id}: {e}")
        return False


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------
class SlotRequestMemberView(discord.ui.LayoutView):
    """Static panel: a short explanation and a Request a Slot button.

    It shows no open/closed state on purpose: the button checks that on every
    click, so the panel never needs editing and can never show a stale state.
    """

    def __init__(self, engine):
        super().__init__(timeout=None)
        self.engine = engine

        container = discord.ui.Container(accent_colour=ACCENT)
        container.add_item(
            discord.ui.TextDisplay(
                "# Slot Requests\n"
                "Request a slot for the stream. Press the button below and type the slot's name.\n"
                "-# Your Discord account must be linked to Kick or Twitch. "
                "Requests here count toward the same limit as `!call` in chat."
            )
        )
        self.add_item(container)

        # Button OUTSIDE the container, as a sibling ActionRow, so it renders
        # below the panel body, like the GTB announcement and the giveaway panel.
        self.add_item(discord.ui.ActionRow(self._RequestButton()))

    @classmethod
    def template(cls, engine):
        """Stateless instance for `bot.add_view` at startup."""
        return cls(engine)

    class _RequestButton(discord.ui.Button):
        def __init__(self):
            super().__init__(
                label="Request a Slot",
                style=discord.ButtonStyle.success,
                custom_id=CUSTOM_ID,
            )

        async def callback(self, interaction: discord.Interaction):
            view: "SlotRequestMemberView" = self.view  # type: ignore[assignment]
            try:
                await view._handle_click(interaction)
            except Exception as e:
                logger.error(f"[slot-member-panel] click error: {e}", exc_info=True)
                if not interaction.response.is_done():
                    await interaction.response.send_message("Something went wrong.", ephemeral=True)

    async def _handle_click(self, interaction: discord.Interaction):
        """Check the gates, then open the request modal.

        Checked BEFORE the modal so nobody types a slot into a popup that was
        never going to be accepted. Everything is checked again on submit,
        because a modal can sit open for minutes.
        """
        guild_id = interaction.guild_id
        if not guild_id:
            await interaction.response.send_message("This only works in a server.", ephemeral=True)
            return

        tracker = _tracker_for(interaction.client, guild_id)
        if tracker is None or not _slot_requests_allowed(self.engine, guild_id):
            await interaction.response.send_message("Slot requests are not available right now.", ephemeral=True)
            return

        if not tracker.is_enabled():
            await interaction.response.send_message("Slot requests are not open at the moment.", ephemeral=True)
            return

        if not linked_handle(self.engine, guild_id, interaction.user.id):
            await interaction.response.send_message(NOT_LINKED, ephemeral=True)
            return

        # A modal must be the FIRST response to an interaction.
        await interaction.response.send_modal(SlotRequestModal(self.engine))


class SlotRequestModal(discord.ui.Modal, title="Request a Slot"):
    """Collects the slot name and files it through the tracker.

    Built per click, never persistent: a modal only exists between the click
    that opened it and its submit.
    """

    slot_name = discord.ui.TextInput(
        label="Slot name",
        placeholder="e.g. Gates of Olympus",
        required=True,
        min_length=2,
        max_length=200,  # SlotCallTracker.max_slot_call_length
    )

    def __init__(self, engine):
        super().__init__()
        self.engine = engine

    async def on_submit(self, interaction: discord.Interaction):
        slot = " ".join(self.slot_name.value.split())
        if not slot:
            await interaction.response.send_message("Type the name of a slot.", ephemeral=True)
            return

        # The tracker reads and writes the DB and posts to the slot-calls
        # channel, which can outlast Discord's 3-second answer window.
        await interaction.response.defer(ephemeral=True, thinking=True)

        guild_id = interaction.guild_id
        tracker = _tracker_for(interaction.client, guild_id)
        if tracker is None or not _slot_requests_allowed(self.engine, guild_id):
            await interaction.followup.send("Slot requests are not available right now.", ephemeral=True)
            return

        handle = linked_handle(self.engine, guild_id, interaction.user.id)
        if not handle:
            await interaction.followup.send(NOT_LINKED, ephemeral=True)
            return

        answered = False

        async def reply(message: str):
            nonlocal answered
            answered = True
            await interaction.followup.send(message, ephemeral=True)

        # The SAME path `!call` in chat takes. display_username is left unset,
        # so the queue shows the linked handle the streamer knows from chat.
        await tracker.handle_slot_call(
            handle,
            slot,
            avatar_url=interaction.user.display_avatar.url,
            platform="discord",
            reply=reply,
        )
        if not answered:
            await interaction.followup.send("Your request could not be submitted. Try again later.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.error(f"[slot-member-panel] request modal error: {error}", exc_info=True)
        if interaction.response.is_done():
            await interaction.followup.send("Something went wrong.", ephemeral=True)
        else:
            await interaction.response.send_message("Something went wrong.", ephemeral=True)


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------
class SlotRequestMemberPanelCommands(commands.Cog):
    """Posts the member slot request panel."""

    def __init__(self, bot, engine):
        self.bot = bot
        self.engine = engine

    @commands.hybrid_command(name="slotrequestpanel", aliases=["requestpanel"])
    @app_commands.default_permissions(administrator=True)
    @commands.has_permissions(administrator=True)
    async def post_member_slot_panel(self, ctx, channel: discord.TextChannel = None):
        """[ADMIN] Post the slot request panel members use to request slots"""
        await defer_slash_response(ctx, ephemeral=True)
        target = channel or ctx.channel
        try:
            await target.send(view=SlotRequestMemberView(self.engine))
        except discord.Forbidden:
            await ctx.send(f"❌ I can't post in {target.mention}. Check my permissions there.")
            return
        except Exception as e:
            logger.error(f"[slot-member-panel] could not post panel in {target.id}: {e}")
            await ctx.send("❌ Failed to post the panel. Check logs for details.")
            return

        logger.info(f"[slot-member-panel] posted in #{target} by {ctx.author}")
        # A slash invocation needs its own response or Discord reports it as failed.
        await ctx.send(f"✅ Slot request panel posted in {target.mention}.", ephemeral=True)
