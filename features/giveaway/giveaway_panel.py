"""Discord-hosted giveaway panel (Components V2).

A per-giveaway message posted to the channel chosen on the dashboard. It shows
the title/description, the live entry count, an optional countdown, and a Join
button. Unlike the standing panels (link/rules/shop) this is NOT a singleton
bound to a bot_settings channel key — each giveaway owns its own message, and
the channel comes from `giveaways.discord_channel_id`.

Persistence model (the part that matters):
  * `GiveawayPanelView.template()` is registered once via `bot.add_view()` in
    on_ready. It carries the `giveaway_enter` custom_id, so Join buttons on
    messages posted BEFORE a restart re-bind their handler afterwards.
  * The callback is therefore stateless: it resolves everything from
    `interaction.guild_id` + the DB. Nothing about a specific giveaway may be
    captured in the view, because the template instance has no giveaway.
  * `GiveawayAnswerButton` is the one control that must know WHICH giveaway it
    belongs to (it opens that giveaway's entry-prompt modal). It carries the id
    in its custom_id and registers via `bot.add_dynamic_items()` instead, which
    keeps it stateless on the same terms.

Rendered with Components V2 — a LayoutView only, no embed and no top-level
content (a V2 message cannot carry an embed).
"""

import asyncio
import json
import logging
from datetime import datetime, timezone

import discord
from sqlalchemy import text

logger = logging.getLogger(__name__)

ACCENT = 0xFACC15  # Wagerlabs yellow

# A Discord modal holds at most five components, and every entry question
# becomes one TextInput in the join modal — so five is a hard ceiling.
MAX_ENTRY_PROMPTS = 5

# Discord caps a TextInput LABEL at 45 characters, which is what a question
# becomes when a member joins.
MAX_ENTRY_PROMPT_LEN = 45


def entry_prompts_of(row):
    """The questions a giveaway/template asks, as a clean ordered list.

    Reads the `entry_prompts` JSONB array and falls back to the legacy scalar
    `entry_prompt` — rows written before multi-question support (or by a
    dashboard that hasn't been redeployed yet) only have the scalar. Never read
    either column directly.
    """
    raw = (row or {}).get("entry_prompts")
    if isinstance(raw, str):
        # Some drivers hand back JSONB as text depending on the column type.
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    if isinstance(raw, list):
        prompts = [p.strip() for p in raw if isinstance(p, str) and p.strip()]
        if prompts:
            return prompts[:MAX_ENTRY_PROMPTS]
    single = ((row or {}).get("entry_prompt") or "").strip()
    return [single] if single else []


# Panel edits are coalesced per giveaway: a burst of Join clicks would otherwise
# issue one Discord edit each and hit the per-channel rate limit. The entry count
# is cosmetic, so eventual consistency within a few seconds is fine.
_EDIT_DEBOUNCE_SECONDS = 5
_pending_edits: set[int] = set()


# How long a captcha pass is remembered for a (server, member) pair. Applied at
# READ time so no cleanup job is needed.
_VERIFY_VALID_DAYS = 30
# The one-time verify link. Short enough that a shared link is useless, long
# enough to solve a challenge on a phone.
_VERIFY_TOKEN_TTL_SECONDS = 10 * 60


# Last successfully-read policy per guild. A DB blip must not silently disable
# the gates — that is precisely the alt flood the feature exists to stop — but
# failing fully CLOSED would block every legitimate entrant instead. Replaying
# the last known policy keeps enforcing what the operator configured, and only
# a guild whose rules were never read falls back to "no gates".
_rules_cache: dict[int, dict] = {}


def _entry_rules(engine, guild_id):
    """The server's giveaway entry rules, read FRESH from bot_settings.

    Server-wide policy, not per-giveaway: every Discord-hosted giveaway in a
    guild enforces the same gates, configured on the dashboard's Giveaway
    Management -> Entry rules tab.

    Read straight from the DB rather than through BotSettingsManager, which
    caches — a dashboard change must take effect on the very next Join click,
    not after a bot restart. The cache below is a FAILURE fallback only; the
    happy path always hits the DB.

    Returns {min_account_age_days, min_server_days, require_captcha}.
    """
    rules = {"min_account_age_days": 0, "min_server_days": 0, "require_captcha": False}
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT key, value FROM bot_settings
                    WHERE discord_server_id = :sid
                      AND key IN ('giveaway_min_account_age_days',
                                  'giveaway_min_server_days',
                                  'giveaway_require_captcha')
                    """
                ),
                # bot_settings.discord_server_id is BIGINT — bind an int, the
                # same way the dashboard writes it and BotSettingsManager reads
                # it. A string here relies on driver-side coercion.
                {"sid": int(guild_id)},
            ).fetchall()
    except Exception as e:
        cached = _rules_cache.get(int(guild_id))
        logger.error(
            f"[giveaway] entry-rules lookup failed for {guild_id}: {e} — "
            f"{'replaying last known rules' if cached else 'no cached rules, gates off'}"
        )
        return dict(cached) if cached else rules

    for key, value in rows:
        raw = (value or "").strip()
        if key == "giveaway_require_captcha":
            rules["require_captcha"] = raw.lower() in ("true", "1", "yes", "on")
        else:
            field = "min_account_age_days" if key.endswith("account_age_days") else "min_server_days"
            try:
                rules[field] = max(0, int(raw))
            except (TypeError, ValueError):
                pass  # keep the 0 default; a malformed value must not gate entry

    _rules_cache[int(guild_id)] = dict(rules)
    return rules


def _captcha_configured() -> bool:
    """Are the Turnstile keys present?

    The dashboard serves the challenge page, so both services need the keys in
    their environment. When they are missing the captcha gate must be SKIPPED —
    handing a member a link that can never validate would silently take a
    giveaway to zero entries.
    """
    import os

    return bool(os.getenv("TURNSTILE_SITE_KEY") and os.getenv("TURNSTILE_SECRET_KEY"))


def _is_verified(engine, guild_id, giveaway_id, discord_id) -> bool:
    """Has this member passed the captcha for this giveaway recently?

    Scoped per giveaway on purpose: one solved challenge must not buy entry
    across every giveaway. Fails OPEN on a DB error — a verification lookup
    failing must not block a giveaway.
    """
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT 1 FROM giveaway_verified_members
                    WHERE discord_server_id = :sid AND giveaway_id = :gid AND discord_id = :did
                      AND verified_at > CURRENT_TIMESTAMP - (:days * INTERVAL '1 day')
                    """
                ),
                {"sid": int(guild_id), "gid": int(giveaway_id), "did": int(discord_id), "days": _VERIFY_VALID_DAYS},
            ).fetchone()
        return row is not None
    except Exception as e:
        logger.error(f"[giveaway] verify lookup failed for {discord_id}: {e}")
        return True


def _issue_verify_link(engine, guild_id, giveaway_id, discord_id, interaction_token=None):
    """Mint a one-time verify URL, or None if one can't be built.

    The Discord id is stored SERVER-SIDE against an opaque token and never
    appears in the URL, so a shared link cannot verify someone else — it
    always writes the row for whoever the token was minted for.
    """
    import os
    import secrets

    import redis as _redis

    from utils.server_urls import get_server_public_page_url

    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        logger.error("[giveaway] REDIS_URL not configured; cannot issue verify link")
        return None
    if "://" not in redis_url:
        redis_url = f"redis://{redis_url}"

    token = secrets.token_urlsafe(32)
    client = None
    try:
        client = _redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5)
        payload = {
            "discord_server_id": str(guild_id),
            "giveaway_id": int(giveaway_id),
            "discord_id": str(discord_id),
        }
        if interaction_token:
            payload["interaction_token"] = interaction_token

        client.setex(
            f"giveaway_verify:{token}",
            _VERIFY_TOKEN_TTL_SECONDS,
            json.dumps(payload, separators=(",", ":")),
        )
    except Exception as e:
        logger.error(f"[giveaway] could not store verify token: {e}")
        return None
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # Resolves subdomain servers, free-tier (?server=slug) and the generic
    # apex fallback — always returns a usable URL.
    return f"https://verify.wagerlabs.app/verify/{token}"


def _fmt_deadline(ends_at) -> str:
    """Discord relative timestamp, e.g. "ends <t:1699999999:R>".

    Rendered and ticked CLIENT-side by Discord, which is why the panel doesn't
    need a fast edit loop to keep a countdown current.
    """
    if not ends_at:
        return ""
    if isinstance(ends_at, str):
        try:
            ends_at = datetime.fromisoformat(ends_at)
        except ValueError:
            return ""
    if ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    return f"<t:{int(ends_at.timestamp())}:R>"


def _fmt_stamp(value) -> str:
    """Absolute Discord timestamp: "14 August 2026 21:00".

    `<t:...:f>` renders date + time in each VIEWER's own timezone, which a
    preformatted UTC string cannot do.
    """
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return f"<t:{int(value.timestamp())}:f>"


def winner_label(winner) -> str:
    """How a winner should appear in a Discord announcement.

    Prefers a real <@id> mention (which pings them and renders their current
    name) and falls back to the stored display name for chat-only entrants who
    have no Discord id.
    """
    if isinstance(winner, dict):
        discord_id = winner.get("discord_id")
        name = (
            winner.get("display")
            or winner.get("winner")
            or winner.get("kick_username")
            or winner.get("display_name")
            or "Unknown"
        )
    else:
        discord_id, name = None, str(winner)
    if discord_id:
        try:
            return f"<@{int(discord_id)}>"
        except (TypeError, ValueError):
            pass
    return f"**{name}**"


def is_discord_hosted(engine, giveaway_id) -> bool:
    """Whether this giveaway is entered through the Discord panel.

    Discord-hosted giveaways have no relationship to stream chat — the entrants
    are Discord members and the panel lives in a Discord channel — so their
    winners must NOT be announced on Kick/Twitch. Chat-based giveaways
    (keyword / active_chatter) still announce there.

    Fails CLOSED (returns False) when the row can't be read, so an outage
    degrades to the old behaviour rather than silently dropping announcements
    for chat giveaways.
    """
    if giveaway_id is None:
        return False
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT entry_method FROM giveaways WHERE id = :gid"),
                {"gid": giveaway_id},
            ).fetchone()
        return bool(row) and (row[0] or "") == "discord"
    except Exception as e:
        logger.debug(f"[giveaway] entry_method lookup failed: {e}")
        return False


# The announcement settings, keyed by which announcement is being sent. Both
# kinds have the same shape — a Discord toggle, a stream-chat toggle and a
# Discord channel — so one reader serves both.
_ANNOUNCE_KEYS = {
    "winner": {
        "discord": "giveaway_winner_announce_discord_enabled",
        "chat": "giveaway_winner_announce_chat_enabled",
        "channel": "giveaway_winner_announce_channel_id",
    },
    "started": {
        "discord": "giveaway_started_announce_discord_enabled",
        "chat": "giveaway_started_announce_chat_enabled",
        "channel": "giveaway_started_announce_channel_id",
    },
}

# Last successfully-read announcement settings per (guild, kind). Read FRESH on
# every announcement so a dashboard toggle takes effect on the next draw rather
# than after a bot restart; this cache is the DB-FAILURE fallback only.
_announce_cache: dict[tuple, dict] = {}


def announce_settings(engine, guild_id, kind):
    """This server's announcement policy for `kind` ("winner" or "started").

    Returns {discord: bool, chat: bool, channel_id: int|None}.

    Both toggles default to ON when unset, so a server that never opens the
    Announcements tab keeps announcing exactly as it did before the toggles
    existed. `channel_id` defaults to None, which leaves the caller on its
    existing per-giveaway channel resolution.

    On a DB error the last known policy is replayed, and only a guild whose
    settings were never read falls back to the defaults — the same
    fail-to-last-known shape as `_entry_rules`, for the same reason: a blip
    must not silently start posting where the operator turned announcements
    off.
    """
    keys = _ANNOUNCE_KEYS[kind]
    result = {"discord": True, "chat": True, "channel_id": None}
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT key, value FROM bot_settings
                    WHERE discord_server_id = :sid AND key IN (:k_discord, :k_chat, :k_channel)
                    """
                ),
                # bot_settings.discord_server_id is BIGINT — bind an int, the
                # same way the dashboard writes it.
                {
                    "sid": int(guild_id),
                    "k_discord": keys["discord"],
                    "k_chat": keys["chat"],
                    "k_channel": keys["channel"],
                },
            ).fetchall()
    except Exception as e:
        cached = _announce_cache.get((int(guild_id), kind))
        logger.error(
            f"[giveaway] announce-settings lookup failed for {guild_id}/{kind}: {e} — "
            f"{'replaying last known settings' if cached else 'no cached settings, announcing'}"
        )
        return dict(cached) if cached else result

    for key, value in rows:
        raw = (value or "").strip()
        if not raw:
            continue  # blank = unset = keep the default
        if key == keys["channel"]:
            try:
                result["channel_id"] = int(raw)
            except (TypeError, ValueError):
                pass  # malformed id: fall back to the giveaway's own channel
        else:
            field = "discord" if key == keys["discord"] else "chat"
            result[field] = raw.lower() in ("true", "1", "yes", "on")

    _announce_cache[(int(guild_id), kind)] = dict(result)
    return result


async def resolve_announce_channel(bot, engine, guild_id, giveaway_id=None, kind="winner"):
    """Where a giveaway announcement of `kind` should be posted.

    Order: the channel configured for this announcement type on the dashboard,
    then the giveaway's OWN channel (the one chosen when it was created, so the
    announcement lands where the panel and the entrants are), and only then the
    guild's raffle announcement channel.

    The raffle channel is a LAST resort rather than the default it used to be:
    operators keep that channel for raffles, and giveaway announcements landing
    there was the complaint this configuration exists to answer.

    ONE EXCEPTION, and it is the important one: a DISCORD-HOSTED giveaway always
    announces in its own channel, overriding the configured one. That channel is
    not an announcement preference — it is where the join panel was posted, so it
    is where the entrants are and where the panel is edited to show the winners.
    Sending the announcement elsewhere would split the two halves of the same
    giveaway across channels and leave the people who actually entered watching a
    panel that never names a winner. Chat giveaways (keyword/active_chatter) have
    no such anchor, so the configured channel applies to them normally.
    """
    channel_id = announce_settings(engine, guild_id, kind)["channel_id"]

    if giveaway_id is not None:
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT discord_channel_id, entry_method FROM giveaways WHERE id = :gid"),
                    {"gid": giveaway_id},
                ).fetchone()
            own_channel, entry_method = (row[0], row[1]) if row else (None, None)
            # Discord-hosted wins outright; otherwise it is only the fallback.
            if own_channel and ((entry_method or "") == "discord" or not channel_id):
                channel_id = int(own_channel)
        except Exception as e:
            logger.debug(f"[giveaway] could not read giveaway channel: {e}")

    if not channel_id:
        try:
            get_guild_settings = getattr(bot, "get_guild_settings", None)
            settings = get_guild_settings(guild_id) if get_guild_settings else None
            raw = getattr(settings, "raffle_announcement_channel_id", None) if settings else None
            channel_id = int(raw) if raw else None
        except Exception as e:
            logger.debug(f"[giveaway] could not read raffle channel: {e}")

    if not channel_id:
        return None

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            return None
    return channel


def _tickets_per_join(giveaway, member) -> int:
    """How many tickets one join is worth for this member.

    A role bonus is a WEIGHTING, not an extra click: `max_entries_per_user` caps
    how many times someone may enter, and each entry is then worth 1 + bonus
    tickets. (Capping the ticket total instead would make bonuses a no-op in the
    usual setup, where multiple entries are off and the cap is 1.)

    When several configured roles match, the HIGHEST bonus wins rather than
    stacking, so overlapping roles stay predictable.
    """
    bonus_roles = giveaway.get("bonus_roles")
    if not isinstance(bonus_roles, dict) or not hasattr(member, "roles"):
        return 1
    member_role_ids = {str(r.id) for r in member.roles}
    extra = 0
    for role_id, bonus in bonus_roles.items():
        if str(role_id) in member_role_ids:
            try:
                extra = max(extra, int(bonus))
            except (TypeError, ValueError):
                continue
    return 1 + max(0, extra)


def _list_bonus(engine, guild_id, giveaway, discord_id) -> int:
    """Extra tickets for a member the entry list marks active, or 0.

    As in chat (giveaway_manager.add_entry): given on their first entry only and
    recorded on it, so it counts once in the draw and never toward the per-user
    cap. On top of any role bonus, which weighs every join.
    """
    bonus = int(giveaway.get("list_bonus_entries") or 0)
    if not giveaway.get("entry_list") or bonus <= 0:
        return 0
    from .entry_lists import member_standing

    standing, _ = member_standing(engine, guild_id, giveaway["entry_list"], discord_id)
    return min(bonus, 100) if standing is True else 0


def _gate_refusal(engine, guild_id, giveaway, member):
    """Why the giveaway's role or entry list turns this member away, or None.

    With a role and a list, either one lets them in; `list_active_only` narrows
    the list to the members the site marks active, not the role. Checked against
    the member's CURRENT roles and the stored list on every click, so a change
    to either applies without re-posting the panel.

    The answer is ephemeral, so unlike the bot's reply in stream chat it may
    tell a member that they are on the list but not active.
    """
    role_id = giveaway.get("required_role_id")
    list_key = giveaway.get("entry_list")
    if not role_id and not list_key:
        return None
    if role_id and int(role_id) in {r.id for r in getattr(member, "roles", [])}:
        return None
    if not list_key:
        return f"This giveaway is limited to <@&{int(role_id)}> members."

    from .entry_lists import admits, entry_requirement, member_standing

    active_only = bool(giveaway.get("list_active_only"))
    standing, has_links = member_standing(engine, guild_id, list_key, member.id)
    if admits(standing, active_only):
        return None
    who, hint = entry_requirement(engine, None, guild_id, role_id, list_key, active_only, mention_role=True)
    reason = f"This giveaway is only for {who}."
    if standing is not None:
        return f"{reason} You are on the list, but not marked active right now."
    if hint:
        reason += f" {hint}"
    if not has_links:
        # The site may know them by the chat account they signed up with.
        reason += " Already on it with your Kick or Twitch account? Link that account in this server, then join again."
    return reason


def _requirement_line(engine, guild_id, giveaway) -> str:
    """The panel's line on who can join, or "" when anyone can."""
    role_id = giveaway.get("required_role_id")
    if not giveaway.get("entry_list"):
        return f"Requires <@&{int(role_id)}>" if role_id else ""

    from .entry_lists import entry_requirement

    who, hint = entry_requirement(
        engine,
        None,
        guild_id,
        role_id,
        giveaway["entry_list"],
        bool(giveaway.get("list_active_only")),
        mention_role=True,
    )
    return f"Only for {who}." + (f" {hint}" if hint else "")


# Enough to show a normal setup in full without letting an operator with a long
# bonus list push the panel body around; the rest collapse into a count.
_MAX_BONUS_ROLES_SHOWN = 5


def _format_bonus_roles(bonus_roles) -> str:
    """The panel's bonus-entry line, or "" when there is nothing to show.

    Ordered by DESCENDING bonus because the highest match is the one that
    actually applies — `_tickets_per_join` takes the max rather than stacking —
    so the first pair a member reads is the one they would get.

    Rows that are not a positive whole number of entries are skipped rather than
    rendered: `bonus_roles` is operator-supplied JSON, and one bad value must not
    break the panel for everybody.
    """
    if not isinstance(bonus_roles, dict) or not bonus_roles:
        return ""

    pairs = []
    for role_id, bonus in bonus_roles.items():
        try:
            rid, extra = int(role_id), int(bonus)
        except (TypeError, ValueError):
            continue
        if extra > 0:
            pairs.append((rid, extra))
    if not pairs:
        return ""

    pairs.sort(key=lambda pair: (-pair[1], pair[0]))
    shown = ", ".join(f"<@&{rid}> +{extra}" for rid, extra in pairs[:_MAX_BONUS_ROLES_SHOWN])
    hidden = len(pairs) - _MAX_BONUS_ROLES_SHOWN
    if hidden > 0:
        shown += f" and {hidden} more"
    return f"Bonus entries: {shown}"


def _entry_count(engine, giveaway_id, guild_id) -> int:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT COALESCE(SUM(entry_count), 0) AS n
                FROM giveaway_entries
                WHERE giveaway_id = :gid AND discord_server_id = :sid
                """
            ),
            {"gid": giveaway_id, "sid": guild_id},
        ).fetchone()
    return int(row[0]) if row else 0


def _active_discord_giveaway(engine, guild_id, message_id=None, giveaway_id=None):
    """The guild's live Discord-hosted giveaway, or None.

    Read fresh on every interaction — the persistent view is shared across all
    guilds and all giveaways, so this is the only source of truth.
    If message_id is provided, accurately finds the specific giveaway.
    If giveaway_id is provided, looks up by ID directly.
    """
    with engine.connect() as conn:
        if giveaway_id:
            row = conn.execute(
                text(
                    """
                    SELECT id, title, description, status, started_at, ends_at, ended_at,
                           max_winners, discord_channel_id, discord_message_id,
                           allow_multiple_entries, max_entries_per_user,
                           required_role_id, entry_list, list_active_only, list_bonus_entries,
                           entry_prompt, entry_prompts, bonus_roles
                    FROM giveaways
                    WHERE discord_server_id = :sid
                      AND id = :gid
                      AND entry_method = 'discord'
                      AND status = 'active'
                    LIMIT 1
                    """
                ),
                {"sid": guild_id, "gid": giveaway_id},
            ).fetchone()
        elif message_id:
            row = conn.execute(
                text(
                    """
                    SELECT id, title, description, status, started_at, ends_at, ended_at,
                           max_winners, discord_channel_id, discord_message_id,
                           allow_multiple_entries, max_entries_per_user,
                           required_role_id, entry_list, list_active_only, list_bonus_entries,
                           entry_prompt, entry_prompts, bonus_roles
                    FROM giveaways
                    WHERE discord_server_id = :sid
                      AND discord_message_id = :mid
                      AND entry_method = 'discord'
                      AND status = 'active'
                    LIMIT 1
                    """
                ),
                {"sid": guild_id, "mid": str(message_id)},
            ).fetchone()
        else:
            row = conn.execute(
                text(
                    """
                    SELECT id, title, description, status, started_at, ends_at, ended_at,
                           max_winners, discord_channel_id, discord_message_id,
                           allow_multiple_entries, max_entries_per_user,
                           required_role_id, entry_list, list_active_only, list_bonus_entries,
                           entry_prompt, entry_prompts, bonus_roles
                    FROM giveaways
                    WHERE discord_server_id = :sid
                      AND entry_method = 'discord'
                      AND status = 'active'
                    ORDER BY started_at DESC NULLS LAST
                    LIMIT 1
                    """
                ),
                {"sid": guild_id},
            ).fetchone()
    return dict(row._mapping) if row else None


class GiveawayPanelView(discord.ui.LayoutView):
    """Giveaway panel: title/description, entry count, optional countdown, Join.

    `giveaway=None` builds the stateless TEMPLATE registered at startup — it
    still carries the Join button (and therefore its custom_id) so previously
    posted panels keep working across restarts.
    """

    def __init__(self, engine, giveaway=None, entry_count=0, winners=None, ended=False, requirement=""):
        super().__init__(timeout=None)
        self.engine = engine

        container = discord.ui.Container(accent_colour=ACCENT)

        g = giveaway or {}
        title = g.get("title") or "Giveaway"
        description = g.get("description") or ""
        max_winners = int(g.get("max_winners") or 1)

        # No decorative emojis anywhere in this panel — any emoji a viewer sees
        # comes from the title/description the operator typed.
        lines = [f"# {title}"]
        if description:
            lines.append(description)

        if ended:
            if winners:
                names = "\n".join(f"**{w}**" for w in winners)
                lines.append(f"\n**Winner{'s' if len(winners) != 1 else ''}:**\n{names}")
            else:
                lines.append("\nThis giveaway has ended.")
        else:
            meta = [f"**{entry_count}** {'entry' if entry_count == 1 else 'entries'}"]
            # Negative = the dashboard's "unlimited winners" sentinel; showing the
            # raw -1 here would read as nonsense to entrants.
            if max_winners < 0:
                meta.append("**unlimited** winners")
            elif max_winners > 1:
                meta.append(f"**{max_winners}** winners")
            deadline = _fmt_deadline(g.get("ends_at"))
            if deadline:
                meta.append(f"ends {deadline}")
            lines.append("\n" + " · ".join(meta))

            # Bonus roles sit ABOVE the requirement: one is an incentive to
            # enter and the other is a restriction on entering, so they read
            # better in that order than interleaved.
            bonus_line = _format_bonus_roles(g.get("bonus_roles"))
            if bonus_line:
                lines.append(bonus_line)

            # State the gate up front (_requirement_line) so members know before
            # clicking, rather than only discovering it from the ephemeral refusal.
            if requirement:
                lines.append(requirement)

        container.add_item(discord.ui.TextDisplay("\n".join(lines)))

        # Footer: started / ended stamps as Discord timestamps, so each viewer
        # sees them in their own timezone. `-#` renders as small subtext.
        footer = []
        started = _fmt_stamp(g.get("started_at"))
        if started:
            footer.append(f"Started {started}")
        ended_stamp = _fmt_stamp(g.get("ended_at"))
        if ended and ended_stamp:
            footer.append(f"Ended {ended_stamp}")
        if footer:
            container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay("-# " + "  ·  ".join(footer)))

        self.add_item(container)

        # Buttons live OUTSIDE the container (a sibling ActionRow on the view),
        # so they render below the panel body rather than inside it — the same
        # arrangement the point-shop storefront uses. Omitted once the giveaway
        # is over: the message stays as a record with nothing left to join.
        if not ended:
            self.add_item(discord.ui.ActionRow(self._JoinButton()))

    @classmethod
    def template(cls, engine):
        """Stateless instance for bot.add_view at startup.

        Carries `giveaway_enter` so Join buttons on already-posted panels
        re-bind after a restart; the callback reads all state from the
        interaction + DB, never from this instance.
        """
        return cls(engine, giveaway=None)

    class _JoinButton(discord.ui.Button):
        def __init__(self):
            # No emoji: the panel carries none unless the operator typed one.
            super().__init__(
                label="Join giveaway",
                style=discord.ButtonStyle.success,
                custom_id="giveaway_enter",
            )

        async def callback(self, interaction: discord.Interaction):
            view: "GiveawayPanelView" = self.view  # type: ignore[assignment]
            try:
                await view._handle_join(interaction)
            except Exception as e:
                logger.error(f"[giveaway] join error: {e}", exc_info=True)
                if not interaction.response.is_done():
                    await interaction.response.send_message("Something went wrong.", ephemeral=True)

    async def _handle_join(self, interaction: discord.Interaction):
        """Validate eligibility, then either commit the entry or open the modal."""
        guild_id = interaction.guild_id
        if not guild_id:
            await interaction.response.send_message(
                embed=discord.Embed(description="❌ This only works in a server.", color=discord.Color.red()),
                ephemeral=True,
            )
            return

        giveaway = _active_discord_giveaway(
            self.engine, guild_id, interaction.message.id if interaction.message else None
        )
        if not giveaway:
            await interaction.response.send_message(
                embed=discord.Embed(description="❌ This giveaway has ended.", color=discord.Color.red()),
                ephemeral=True,
            )
            return

        # Deadline is enforced here as well as by the expiry loop: a click can
        # land in the gap between the deadline passing and the loop's next tick.
        ends_at = giveaway.get("ends_at")
        if ends_at:
            deadline = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= deadline:
                await interaction.response.send_message(
                    embed=discord.Embed(description="❌ This giveaway has ended.", color=discord.Color.red()),
                    ephemeral=True,
                )
                return

        # Role and entry list. Read at click time, so losing either later does
        # not retroactively matter.
        refusal = _gate_refusal(self.engine, guild_id, giveaway, interaction.user)
        if refusal:
            await interaction.response.send_message(
                embed=discord.Embed(description=f"❌ {refusal}", color=discord.Color.red()), ephemeral=True
            )
            return

        # Alt/bot gates. Ordered cheapest-first and placed before the modal so
        # nobody fills in an entry prompt only to be rejected afterwards.
        # All three are optional; NULL/False means "no requirement".
        blocked_msg, verify_url = await self._alt_gate_reason(giveaway, interaction)
        if blocked_msg:
            embed = discord.Embed(
                description=blocked_msg, color=discord.Color.orange() if verify_url else discord.Color.red()
            )
            if verify_url:
                view = discord.ui.View()
                view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, url=verify_url, label="Verify"))
                await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Cheap pre-check so an ineligible member is told BEFORE being shown a
        # modal they would fill in for nothing. The authoritative check runs
        # again inside the write transaction.
        blocked = self._entry_block_reason(
            giveaway, guild_id, interaction.user.id, per_join=_tickets_per_join(giveaway, interaction.user)
        )
        if blocked:
            await interaction.response.send_message(
                embed=discord.Embed(description=f"❌ {blocked}", color=discord.Color.red()), ephemeral=True
            )
            return

        prompts = entry_prompts_of(giveaway)
        if prompts:
            # A modal must be the FIRST response to the interaction - it cannot
            # follow a defer or a send_message.
            await interaction.response.send_modal(GiveawayEntryModal(self, giveaway, prompts))
            return

        await self._commit_entry(interaction, giveaway)

    async def _alt_gate_reason(self, giveaway, interaction, skip_captcha=False):
        """Why this member fails the alt/bot gates right now, or None if they pass.
        Returns a tuple of (message, verify_url). If blocked but no verify URL, verify_url is None.
        If passed, returns (None, None).

        Three optional gates, evaluated against the member's state at click time:
        account age, server tenure, and a captcha. Each returns its own specific
        message naming the member's actual value — a bare "you cannot enter"
        just generates support tickets.

        `skip_captcha` is set by the post-verification path, which has just
        recorded the pass itself and must NOT re-derive it from a fresh read: a
        replica lag or a lookup blip there would mint a second verify link and
        strand the member on a dead end instead of entering them.

        The rules are SERVER-WIDE (bot_settings), not per-giveaway, and are read
        fresh on every click so a dashboard change applies immediately.
        """
        member = interaction.user
        guild_id = interaction.guild_id
        now = datetime.now(timezone.utc)

        rules = _entry_rules(self.engine, guild_id)

        # Account age. `created_at` is decoded from the snowflake, so this needs
        # no API call and no privileged intent.
        min_age = rules["min_account_age_days"]
        if min_age:
            age_days = (now - member.created_at).days
            if age_days < int(min_age):
                return (
                    f"Your Discord account must be at least {int(min_age)} days old to enter "
                    f"this giveaway. Yours is {age_days} {'day' if age_days == 1 else 'days'} old.",
                    None,
                )

        # Server tenure. `joined_at` can be absent on an uncached member, so
        # fetch once. If it still can't be resolved we fail OPEN and log —
        # failing closed on a Discord API hiccup would block every entrant.
        min_tenure = rules["min_server_days"]
        if min_tenure:
            joined = getattr(member, "joined_at", None)
            if joined is None and interaction.guild is not None:
                try:
                    member = await interaction.guild.fetch_member(member.id)
                    joined = member.joined_at
                except (discord.HTTPException, AttributeError) as e:
                    logger.warning(f"[giveaway] joined_at fetch failed for {member.id}: {e}")
            if joined is None:
                logger.warning(f"[giveaway] no joined_at for {member.id}; tenure gate skipped")
            else:
                tenure_days = (now - joined).days
                if tenure_days < int(min_tenure):
                    return (
                        f"You must have been in this server for at least {int(min_tenure)} days "
                        f"to enter. You have been here {tenure_days} "
                        f"{'day' if tenure_days == 1 else 'days'}.",
                        None,
                    )

        # Captcha. Runs last so only members who already passed the cheap gates
        # pay the click-out cost. Verification is remembered per (server,
        # GIVEAWAY, member) — one solved challenge must not buy entry into every
        # later giveaway — so it recurs once per giveaway, and the copy below
        # must not promise otherwise.
        if (
            rules["require_captcha"]
            and not skip_captcha
            and not _is_verified(self.engine, guild_id, giveaway["id"], member.id)
        ):
            if not _captcha_configured():
                # Keys missing on the dashboard side: degrade to the age/tenure
                # gates rather than handing out a link nobody can ever pass.
                logger.error("[giveaway] TURNSTILE_SITE_KEY/SECRET_KEY unset; captcha gate skipped")
                return None, None
            url = _issue_verify_link(
                self.engine, guild_id, giveaway["id"], member.id, interaction_token=interaction.token
            )
            if not url:
                # Redis unavailable or no link could be built. Fail OPEN: a
                # broken verification service must not silently kill a giveaway.
                logger.error(f"[giveaway] could not issue verify link for {member.id}; allowing entry")
                return None, None
            # What happens AFTER the pass differs: an entry-prompt giveaway still
            # needs an answer, everything else is committed automatically. Say
            # which one applies rather than leaving the member guessing whether
            # to come back and press Join again.
            prompts = entry_prompts_of(giveaway)
            if prompts:
                tail = (
                    "Once you pass, you can answer the entry question"
                    f"{'s' if len(prompts) > 1 else ''} and finish entering here."
                )
            else:
                tail = "Once you pass, you are entered automatically — no need to press Join again."
            return (
                "One quick check before you enter — it takes a few seconds, and it is required "
                f"once for each giveaway. Please click the Verify button below to complete the captcha. {tail}",
                url,
            )

        return None, None

    def _entry_block_reason(self, giveaway, guild_id, discord_id, per_join=1):
        """Why this member may not enter right now, or None if they may.

        `per_join` is how many tickets one join is worth for THIS member (1 plus
        any role bonus), so the stored ticket count, less the entry list's bonus
        their first entry was given, can be converted back into a join count for
        the cap check.
        """
        allow_multiple = bool(giveaway.get("allow_multiple_entries"))
        max_per_user = int(giveaway.get("max_entries_per_user") or 1)
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT entry_count - COALESCE(bonus_entries, 0) FROM giveaway_entries
                    WHERE giveaway_id = :gid AND discord_server_id = :sid AND discord_id = :did
                    """
                ),
                {"gid": giveaway["id"], "sid": guild_id, "did": discord_id},
            ).fetchone()
        if not row:
            return None
        if not allow_multiple:
            return "You are already entered - good luck!"
        joins_so_far = -(-int(row[0]) // max(1, per_join))  # ceil division
        if joins_so_far >= max_per_user:
            return f"You have reached the maximum of {max_per_user} entries."
        return None

    def _do_commit_entry(self, guild_id, user, giveaway, answers=None):
        giveaway_id = giveaway["id"]
        display = user.display_name or user.name
        allow_multiple = bool(giveaway.get("allow_multiple_entries"))
        max_per_user = int(giveaway.get("max_entries_per_user") or 1)

        # Both shapes are written: the array is authoritative, and the legacy
        # scalar carries answer #1 so a dashboard that hasn't been redeployed
        # yet still shows something for the winner.
        answers = [a for a in (answers or [])]
        answers_json = json.dumps(answers) if answers else None
        answer = answers[0] if answers else None

        entries_to_add = _tickets_per_join(giveaway, user)
        list_bonus = _list_bonus(self.engine, guild_id, giveaway, user.id)

        with self.engine.begin() as conn:
            existing = conn.execute(
                text(
                    """
                    SELECT id, entry_count, COALESCE(bonus_entries, 0) FROM giveaway_entries
                    WHERE giveaway_id = :gid AND discord_server_id = :sid AND discord_id = :did
                    """
                ),
                {"gid": giveaway_id, "sid": guild_id, "did": user.id},
            ).fetchone()

            if existing:
                if not allow_multiple:
                    return False, "You are already entered - good luck!"
                per_join = max(1, entries_to_add)
                joins_so_far = -(-(int(existing[1]) - int(existing[2])) // per_join)
                if joins_so_far >= max_per_user:
                    return False, f"You have reached the maximum of {max_per_user} entries."
                conn.execute(
                    text(
                        """
                        UPDATE giveaway_entries
                        SET entry_count = entry_count + :entries_to_add,
                            entry_answer = COALESCE(:answer, entry_answer),
                            entry_answers = COALESCE(CAST(:answers AS JSONB), entry_answers),
                            -- Refresh on re-entry: rows written before avatars
                            -- were stored have a NULL pic and would otherwise
                            -- never get one, and a member may have changed it.
                            profile_pic_url = COALESCE(:pfp, profile_pic_url)
                        WHERE id = :id
                        """
                    ),
                    {
                        "id": existing[0],
                        "answer": answer,
                        "answers": answers_json,
                        "entries_to_add": entries_to_add,
                        "pfp": str(user.display_avatar.url) if user.display_avatar else None,
                    },
                )
                new_count = int(existing[1]) + entries_to_add
            else:
                conn.execute(
                    text(
                        """
                        INSERT INTO giveaway_entries
                          (giveaway_id, discord_server_id, discord_id, discord_username,
                           display_name, entry_method, entry_count, bonus_entries, profile_pic_url,
                           entry_answer, entry_answers)
                        VALUES (:gid, :sid, :did, :uname, :display, 'discord', :entries_to_add + :list_bonus,
                                :list_bonus, :pfp, :answer, CAST(:answers AS JSONB))
                        """
                    ),
                    {
                        "gid": giveaway_id,
                        "sid": guild_id,
                        "did": user.id,
                        "uname": user.name,
                        "display": display,
                        "pfp": str(user.display_avatar.url) if user.display_avatar else None,
                        "answer": answer,
                        "answers": answers_json,
                        "entries_to_add": entries_to_add,
                        "list_bonus": list_bonus,
                    },
                )
                new_count = entries_to_add + list_bonus

        msg = f"✅ You are in **{giveaway.get('title', 'Giveaway')}**! ({new_count} {'entry' if new_count == 1 else 'entries'})"

        try:
            from bot import publish_redis_event

            publish_redis_event(
                channel="dashboard:giveaway",
                action="giveaway_entry",
                data={
                    "discord_server_id": guild_id,
                    "giveaway_id": giveaway_id,
                    "kick_username": display,
                },
            )
        except Exception as e:
            logger.debug(f"[giveaway] entry publish failed (non-fatal): {e}")

        return True, msg

    async def _commit_entry(self, interaction: discord.Interaction, giveaway, answers=None):
        """Record the entry and acknowledge. Safe to call from the modal too."""
        guild_id = interaction.guild_id
        user = interaction.user

        success, msg = self._do_commit_entry(guild_id, user, giveaway, answers)

        await interaction.response.send_message(msg, ephemeral=True)

        if success:
            asyncio.create_task(schedule_panel_refresh(interaction.client, self.engine, guild_id, giveaway["id"]))


class GiveawayEntryModal(discord.ui.Modal):
    """Collects the operator-configured text answers when a member joins.

    Every configured question becomes one TextInput, all in the SAME modal —
    Discord allows at most five components, which is exactly the cap enforced
    when the questions are saved, so they always fit in one popup and an entry
    is never left half-answered across two interactions.

    Holds a reference to the panel view purely to reuse its commit path; all
    giveaway state is passed in per-interaction, so nothing here is captured
    across restarts.
    """

    def __init__(self, view, giveaway, prompts):
        super().__init__(title=(giveaway.get("title") or "Giveaway")[:45])
        self._view = view
        self._giveaway = giveaway
        self._answers = []
        # Defensive slice: a row written before the cap was enforced could
        # carry more questions than a modal can hold, and Discord rejects the
        # whole modal rather than dropping the extras.
        for prompt in prompts[:MAX_ENTRY_PROMPTS]:
            # Discord caps a TextInput label at 45 chars; questions are
            # validated to that length on save so this never truncates.
            field = discord.ui.TextInput(
                label=prompt[:MAX_ENTRY_PROMPT_LEN],
                required=True,
                max_length=300,
                style=discord.TextStyle.short,
            )
            self._answers.append(field)
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        # Positional: answers[i] belongs to prompts[i], which is how the
        # dashboard pairs them back up for display.
        answers = [(field.value or "").strip() for field in self._answers]
        await self._view._commit_entry(interaction, self._giveaway, answers=answers)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.error(f"[giveaway] entry modal error: {error}", exc_info=True)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong.", ephemeral=True)


class GiveawayAnswerButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"giveaway_answer:(?P<giveaway_id>\d+)",
):
    """Finishes an entry that still owes an entry-prompt answer.

    A modal must be the FIRST response to an interaction, so one cannot be
    opened by editing the ephemeral a member is looking at once their captcha
    lands. This button gives them somewhere to open it from, instead of telling
    them to go back to the panel and press Join a second time.

    The giveaway id rides in the custom_id and the engine is resolved at dispatch
    time, so nothing is captured in the constructor and already-issued buttons
    keep working across a restart (registered once via `bot.add_dynamic_items`).
    """

    def __init__(self, engine, giveaway_id):
        self.engine = engine
        self.giveaway_id = int(giveaway_id)
        super().__init__(
            discord.ui.Button(
                label="Answer & enter",
                style=discord.ButtonStyle.success,
                custom_id=f"giveaway_answer:{int(giveaway_id)}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        # Imported here rather than at module scope: redis_subscriber imports
        # this module lazily, and a top-level import would close the cycle.
        from redis_subscriber import get_engine

        return cls(get_engine(), int(match["giveaway_id"]))

    async def callback(self, interaction: discord.Interaction):
        guild_id = interaction.guild_id
        if not guild_id:
            await interaction.response.send_message(
                embed=discord.Embed(description="❌ This only works in a server.", color=discord.Color.red()),
                ephemeral=True,
            )
            return

        # Re-read everything: the button may have been sitting on an ephemeral
        # for minutes, and the captcha pass is not a licence to skip the gates
        # that can have changed since.
        giveaway = _active_discord_giveaway(self.engine, guild_id, None, giveaway_id=self.giveaway_id)
        if not giveaway:
            await interaction.response.send_message(
                embed=discord.Embed(description="❌ This giveaway has ended.", color=discord.Color.red()),
                ephemeral=True,
            )
            return

        ends_at = giveaway.get("ends_at")
        if ends_at:
            deadline = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= deadline:
                await interaction.response.send_message(
                    embed=discord.Embed(description="❌ This giveaway has ended.", color=discord.Color.red()),
                    ephemeral=True,
                )
                return

        refusal = _gate_refusal(self.engine, guild_id, giveaway, interaction.user)
        if refusal:
            await interaction.response.send_message(
                embed=discord.Embed(description=f"❌ {refusal}", color=discord.Color.red()), ephemeral=True
            )
            return

        view = GiveawayPanelView(self.engine)
        blocked = view._entry_block_reason(
            giveaway, guild_id, interaction.user.id, per_join=_tickets_per_join(giveaway, interaction.user)
        )
        if blocked:
            await interaction.response.send_message(
                embed=discord.Embed(description=f"❌ {blocked}", color=discord.Color.red()), ephemeral=True
            )
            return

        prompts = entry_prompts_of(giveaway)
        if not prompts:
            # The operator cleared the questions after this button was issued —
            # there is nothing left to ask, so just enter them.
            await view._commit_entry(interaction, giveaway)
            return

        await interaction.response.send_modal(GiveawayEntryModal(view, giveaway, prompts))


async def schedule_panel_refresh(bot, engine, guild_id, giveaway_id):
    """Coalesced panel edit — at most one per _EDIT_DEBOUNCE_SECONDS per giveaway."""
    if giveaway_id in _pending_edits:
        return
    _pending_edits.add(giveaway_id)
    try:
        await asyncio.sleep(_EDIT_DEBOUNCE_SECONDS)
        await refresh_panel(bot, engine, guild_id, giveaway_id)
    except Exception as e:
        logger.warning(f"[giveaway] panel refresh failed: {e}")
    finally:
        _pending_edits.discard(giveaway_id)


async def _fetch_panel_message(bot, giveaway):
    channel_id = giveaway.get("discord_channel_id")
    message_id = giveaway.get("discord_message_id")
    if not channel_id or not message_id:
        return None
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except Exception:
            return None
    try:
        return await channel.fetch_message(int(message_id))
    except discord.NotFound:
        logger.info(f"[giveaway] panel message {message_id} is gone; not re-posting")
        return None


async def refresh_panel(bot, engine, guild_id, giveaway_id, ended=False, winners=None):
    """Re-render the panel in place from current DB state."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT id, title, description, status, started_at, ends_at, ended_at,
                       max_winners, discord_channel_id, discord_message_id,
                       required_role_id, entry_list, list_active_only,
                       entry_prompt, entry_prompts, bonus_roles
                FROM giveaways
                WHERE id = :gid AND discord_server_id = :sid
                """
            ),
            {"gid": giveaway_id, "sid": guild_id},
        ).fetchone()
    if not row:
        return
    giveaway = dict(row._mapping)

    message = await _fetch_panel_message(bot, giveaway)
    if message is None:
        return

    count = _entry_count(engine, giveaway_id, guild_id)
    view = GiveawayPanelView(
        engine,
        giveaway,
        entry_count=count,
        winners=winners,
        ended=ended,
        requirement="" if ended else _requirement_line(engine, guild_id, giveaway),
    )
    await message.edit(view=view)


async def post_panel(bot, engine, guild_id, giveaway):
    """Post the panel for a freshly-started giveaway and record its message id."""
    channel_id = giveaway.get("discord_channel_id")
    if not channel_id:
        logger.warning(f"[giveaway] giveaway {giveaway.get('id')} has no discord_channel_id")
        return False

    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except Exception as e:
            logger.warning(f"[giveaway] channel {channel_id} unavailable: {e}")
            return False

    count = _entry_count(engine, giveaway["id"], guild_id)
    view = GiveawayPanelView(
        engine, giveaway, entry_count=count, requirement=_requirement_line(engine, guild_id, giveaway)
    )
    message = await channel.send(view=view)

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE giveaways SET discord_message_id = :mid WHERE id = :gid"),
            {"mid": message.id, "gid": giveaway["id"]},
        )
    logger.info(f"[giveaway] posted panel for giveaway {giveaway['id']} in #{channel} ({message.id})")
    return True


async def process_giveaway_verification(bot, engine, payload):
    """Handle a completed captcha from the dashboard and enter the user."""
    guild_id = int(payload.get("discord_server_id", 0))
    giveaway_id = int(payload.get("giveaway_id", 0))
    discord_id = int(payload.get("discord_id", 0))
    interaction_token = payload.get("interaction_token")

    if not guild_id or not giveaway_id or not discord_id or not interaction_token:
        logger.error("[giveaway] missing required fields in verification payload")
        return

    try:
        guild = bot.get_guild(guild_id)
        if not guild:
            guild = await bot.fetch_guild(guild_id)

        member = guild.get_member(discord_id)
        if not member:
            member = await guild.fetch_member(discord_id)

        giveaway = _active_discord_giveaway(engine, guild_id, None, giveaway_id=giveaway_id)
        if not giveaway:
            await _edit_webhook_message(bot, interaction_token, "❌ This giveaway has ended.")
            return

        # Check deadline
        ends_at = giveaway.get("ends_at")
        if ends_at:
            deadline = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= deadline:
                await _edit_webhook_message(bot, interaction_token, "❌ This giveaway has ended.")
                return

        # Check the role and entry list
        refusal = _gate_refusal(engine, guild_id, giveaway, member)
        if refusal:
            await _edit_webhook_message(bot, interaction_token, f"❌ {refusal}")
            return

        # Mock an interaction to use the existing gates
        class MockInteraction:
            def __init__(self, guild_id, user, guild):
                self.guild_id = guild_id
                self.user = user
                self.guild = guild
                self.token = interaction_token

        mock_interaction = MockInteraction(guild_id, member, guild)
        view = GiveawayPanelView(engine)

        # The remaining alt gates (account age, tenure). The captcha gate is
        # skipped EXPLICITLY rather than by trusting a re-read of the row the
        # dashboard just wrote: if that lookup came back empty or errored, the
        # gate would mint a second verify link and leave the member on a dead
        # end, which is indistinguishable from auto-entry never firing.
        blocked_msg, _ = await view._alt_gate_reason(giveaway, mock_interaction, skip_captcha=True)
        if blocked_msg:
            await _edit_webhook_message(bot, interaction_token, f"❌ {blocked_msg}")
            return

        blocked = view._entry_block_reason(giveaway, guild_id, member.id, per_join=_tickets_per_join(giveaway, member))
        if blocked:
            await _edit_webhook_message(bot, interaction_token, f"❌ {blocked}")
            return

        prompts = entry_prompts_of(giveaway)
        if prompts:
            # A modal cannot be opened by editing a message, so swap the spent
            # Verify button for one that can open it. The entry is NOT committed
            # here: this giveaway asks a question, and an entry without the
            # answer would defeat the point of having asked.
            answer_view = discord.ui.View(timeout=None)
            answer_view.add_item(GiveawayAnswerButton(engine, giveaway_id))
            asks = "a question" if len(prompts) == 1 else f"{len(prompts)} questions"
            await _edit_webhook_message(
                bot,
                interaction_token,
                f"✅ Verified. This giveaway asks {asks} before you enter — "
                "press **Answer & enter** to finish. You are not entered yet.",
                view=answer_view,
            )
            return

        success, msg = view._do_commit_entry(guild_id, member, giveaway)
        await _edit_webhook_message(bot, interaction_token, msg)

        if success:
            asyncio.create_task(schedule_panel_refresh(bot, engine, guild_id, giveaway_id))

    except Exception as e:
        logger.error(f"[giveaway] verification process failed: {e}", exc_info=True)
        await _edit_webhook_message(
            bot, interaction_token, "❌ Something went wrong while entering you into the giveaway."
        )


async def _edit_webhook_message(bot, interaction_token, content, view=None):
    """Replace the original ephemeral interaction response.

    `view=None` clears the components, which is what most outcomes want — the
    Verify button is spent the moment the member is through it. Pass a view to
    swap in a follow-up control instead.

    Logged at ERROR because a failure here is exactly what "nothing happened
    after I passed the captcha" looks like from the member's side: they are left
    holding the original Verify prompt with no sign the entry went through.
    """
    try:
        webhook = discord.Webhook.partial(bot.user.id, interaction_token, client=bot)

        if isinstance(content, str):
            embed = discord.Embed(
                description=content, color=discord.Color.red() if "❌" in content else discord.Color.green()
            )
        elif isinstance(content, discord.Embed):
            embed = content
        else:
            embed = discord.Embed(description=str(content))

        await webhook.edit_message("@original", embed=embed, view=view)
    except Exception as e:
        logger.error(f"[giveaway] failed to edit ephemeral message: {e}", exc_info=True)
