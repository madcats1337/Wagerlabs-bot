"""Giveaway entry lists: giveaways open to the viewers a website vouches for.

A site replaces a list through the dashboard's public API; a giveaway names it
in `entry_list`, and with `list_active_only` takes only the members the site
marks active. With a Discord role as well, either one lets someone in.
Kick chat carries only the sender's username, so Kick members match by name;
an account id, when the chat event has one, outranks a name. A member pressing
Join on a Discord giveaway matches by their Discord account or the chat
accounts they linked.
"""

import asyncio
from types import SimpleNamespace

import discord
import pytest
from sqlalchemy import create_engine, text

from features.giveaway import entry_lists, giveaway_commands
from features.giveaway import giveaway_manager as gm
from features.giveaway import giveaway_panel as gp
from features.giveaway.entry_lists import entry_requirement, member_standing, on_entry_list, refresh_list_names
from features.giveaway.giveaway_manager import GiveawayManager

SERVER = 42
OTHER_SERVER = 43
ROLE = 7001
DISCORD_ID = 900001


@pytest.fixture
def engine():
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE giveaways (
                    id INTEGER PRIMARY KEY, discord_server_id BIGINT, title TEXT,
                    entry_method TEXT, keyword TEXT, status TEXT, required_role_id BIGINT, entry_list TEXT,
                    allow_multiple_entries BOOLEAN DEFAULT 0, max_entries_per_user INTEGER DEFAULT 1, list_bonus_entries INTEGER,
                    list_active_only BOOLEAN NOT NULL DEFAULT 0, description TEXT, started_at TIMESTAMP, ends_at TIMESTAMP,
                    ended_at TIMESTAMP, max_winners INTEGER DEFAULT 1, discord_channel_id BIGINT, discord_message_id TEXT,
                    entry_prompt TEXT, entry_prompts TEXT, bonus_roles TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE giveaway_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, giveaway_id INTEGER, discord_server_id BIGINT,
                    discord_id BIGINT, discord_username TEXT, entry_answer TEXT, entry_answers TEXT,
                    kick_username TEXT, kick_user_id INTEGER, entry_method TEXT,
                    entry_count INTEGER DEFAULT 1, bonus_entries INTEGER DEFAULT 0, profile_pic_url TEXT, display_name TEXT, platform TEXT, platform_user_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE links (
                    discord_id BIGINT, kick_name TEXT, discord_server_id BIGINT, platform TEXT,
                    platform_user_id TEXT, linked_at TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE giveaway_lists (
                    id INTEGER PRIMARY KEY, discord_server_id BIGINT, list_key TEXT, name TEXT, hint TEXT,
                    member_count INTEGER DEFAULT 0
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE giveaway_list_members (
                    list_id INTEGER, member_no INTEGER, platform TEXT, platform_user_id TEXT,
                    username_key TEXT, display_name TEXT, active BOOLEAN DEFAULT 0
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE giveaway_list_discord_names (
                    discord_server_id BIGINT, discord_id TEXT, display_name TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (discord_server_id, discord_id)
                )
                """
            )
        )
    return eng


def make_list(engine, key="affiliates", server=SERVER, members=(), name="Verified affiliates", hint=None):
    """`members`: (platform, platform_user_id, username[, active]) tuples, one person each."""
    with engine.begin() as conn:
        list_id = conn.execute(
            text(
                "INSERT INTO giveaway_lists (discord_server_id, list_key, name, hint) VALUES (:s, :k, :n, :h) RETURNING id"
            ),
            {"s": server, "k": key, "n": name, "h": hint},
        ).scalar()
        for n, (platform, uid, username, *rest) in enumerate(members):
            conn.execute(
                text(
                    "INSERT INTO giveaway_list_members (list_id, member_no, platform, platform_user_id, username_key, "
                    "display_name, active) VALUES (:l, :n, :p, :u, :k, :d, :a)"
                ),
                {
                    "l": list_id,
                    "n": n,
                    "p": platform,
                    "u": uid,
                    "k": username.lower() if username else None,
                    "d": username,
                    "a": bool(rest[0]) if rest else False,
                },
            )


def add_giveaway(engine, gid, role_id=None, entry_list=None, active_only=False, method="keyword"):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO giveaways (id, discord_server_id, title, entry_method, keyword, status, required_role_id, "
                "entry_list, list_active_only) VALUES (:id, :sid, :title, :method, '!aff', 'active', :role, :list, :active)"
            ),
            {
                "id": gid,
                "sid": SERVER,
                "title": f"Giveaway {gid}",
                "method": method,
                "role": role_id,
                "list": entry_list,
                "active": active_only,
            },
        )
    return {"id": gid, "entry_method": "keyword", "keyword": "!aff"}


def link(engine, handle, platform="kick", discord_id=DISCORD_ID):
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO links (discord_id, kick_name, discord_server_id, platform) VALUES (:d, :u, :s, :p)"),
            {"d": discord_id, "u": handle, "s": SERVER, "p": platform},
        )


def entrants(engine, gid):
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text("SELECT kick_username, discord_id FROM giveaway_entries WHERE giveaway_id = :g ORDER BY id"),
                {"g": gid},
            )
        ]


class FakeGuild:
    def __init__(self, members=None, roles=None):
        self.members = members or {}
        self.roles = roles or {}
        self.lookups = []
        self.fetches = 0

    def get_member(self, discord_id):
        self.lookups.append(discord_id)
        return self.members.get(discord_id)

    async def fetch_member(self, discord_id):
        self.fetches += 1
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")

    def get_role(self, role_id):
        return self.roles.get(role_id)


def manager(engine, guild, monkeypatch):
    m = GiveawayManager(engine, guild_id=SERVER, bot=SimpleNamespace(get_guild=lambda gid: guild))

    async def no_avatar(username, platform="kick"):
        return None

    monkeypatch.setattr(m, "_fetch_avatar", no_avatar)
    return m


def enter(m, giveaway, username="viewer", platform="kick", platform_user_id=None):
    return asyncio.run(m.add_entry(username, platform=platform, giveaway=giveaway, platform_user_id=platform_user_id))


# ---------------------------------------------------------------------------
# Who is on a list
# ---------------------------------------------------------------------------
def test_kick_members_match_by_username_since_kick_chat_carries_no_id(engine):
    make_list(engine, members=[("kick", "123", "NickFan")])
    assert on_entry_list(engine, SERVER, "affiliates", "kick", "nickfan")
    assert not on_entry_list(engine, SERVER, "affiliates", "kick", "someoneelse")


def test_an_account_id_outranks_a_username(engine):
    make_list(engine, members=[("twitch", "55", "streamfan")])
    assert on_entry_list(engine, SERVER, "affiliates", "twitch", "renamed", "55")
    assert not on_entry_list(
        engine, SERVER, "affiliates", "twitch", "streamfan", "66"
    ), "the name now belongs to a different account"


def test_a_member_sent_without_an_id_matches_by_name_even_from_an_id_carrying_chat(engine):
    make_list(engine, members=[("twitch", None, "streamfan")])
    assert on_entry_list(engine, SERVER, "affiliates", "twitch", "StreamFan", "66")


def test_a_discord_member_matches_the_account_they_linked(engine):
    make_list(engine, members=[("discord", str(DISCORD_ID), None)])
    assert on_entry_list(engine, SERVER, "affiliates", "kick", None, discord_id=DISCORD_ID)
    assert not on_entry_list(engine, SERVER, "affiliates", "kick", "viewer")


def test_a_list_counts_only_on_its_own_platform_server_and_key(engine):
    make_list(engine, members=[("kick", None, "viewer")])
    make_list(engine, key="others", server=OTHER_SERVER, members=[("kick", None, "stranger")])
    assert not on_entry_list(engine, SERVER, "affiliates", "twitch", "viewer")
    assert not on_entry_list(engine, OTHER_SERVER, "affiliates", "kick", "viewer")
    assert not on_entry_list(engine, SERVER, "others", "kick", "stranger")
    assert not on_entry_list(engine, SERVER, "missing", "kick", "viewer"), "a missing list matches nobody"


# ---------------------------------------------------------------------------
# Entering a gated giveaway
# ---------------------------------------------------------------------------
def test_a_list_only_giveaway_takes_whoever_is_on_the_list(engine, monkeypatch):
    make_list(engine, members=[("kick", "1", "viewer")])
    g = add_giveaway(engine, 1, entry_list="affiliates")
    m = manager(engine, FakeGuild(), monkeypatch)

    assert enter(m, g, username="viewer")
    outcome = enter(m, g, username="stranger")
    assert (outcome.refusal, outcome.list_key, outcome.role_id) == (gm.NOT_ON_LIST, "affiliates", None)
    assert entrants(engine, 1) == [("viewer", None)]


def test_a_list_member_known_only_by_discord_gets_in_through_their_link(engine, monkeypatch):
    make_list(engine, members=[("discord", str(DISCORD_ID), None)])
    link(engine, "viewer")
    g = add_giveaway(engine, 1, entry_list="affiliates")
    assert enter(manager(engine, FakeGuild(), monkeypatch), g, username="viewer")
    assert entrants(engine, 1) == [("viewer", DISCORD_ID)], "the link's Discord id rides on the entry"


def test_with_a_role_and_a_list_either_one_gets_a_chatter_in(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "affiliate")])
    link(engine, "rolemember")
    g = add_giveaway(engine, 1, role_id=ROLE, entry_list="affiliates")
    guild = FakeGuild({DISCORD_ID: SimpleNamespace(roles=[SimpleNamespace(id=ROLE)])})
    m = manager(engine, guild, monkeypatch)

    assert enter(m, g, username="affiliate"), "on the list, no role needed"
    assert guild.lookups == [], "the list is asked before Discord"
    assert enter(m, g, username="rolemember"), "the role, no list needed"
    outcome = enter(m, g, username="stranger")
    assert (outcome.refusal, outcome.role_id, outcome.list_key) == (gm.NOT_LINKED, ROLE, "affiliates")


def test_the_list_is_read_from_the_row_on_every_attempt(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "viewer")])
    g = add_giveaway(engine, 1)
    m = manager(engine, FakeGuild(), monkeypatch)
    with engine.begin() as conn:
        conn.execute(text("UPDATE giveaways SET entry_list = 'affiliates' WHERE id = 1"))
    assert enter(m, g, username="stranger").refusal == gm.NOT_ON_LIST, "a live edit applies to the next message"
    assert enter(m, g, username="viewer")


# ---------------------------------------------------------------------------
# Only the members the site marks active
# ---------------------------------------------------------------------------
def test_active_only_turns_away_list_members_who_are_not_active(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "player", True), ("kick", None, "signup", False)])
    g = add_giveaway(engine, 1, entry_list="affiliates", active_only=True)
    m = manager(engine, FakeGuild(), monkeypatch)

    assert enter(m, g, username="player")
    outcome = enter(m, g, username="signup")
    assert (outcome.refusal, outcome.active_only) == (gm.NOT_ACTIVE, True)
    assert outcome.refusal in gm.GATE_REFUSALS, "chat answers it as it answers any gate"
    assert enter(m, g, username="stranger").refusal == gm.NOT_ON_LIST
    assert entrants(engine, 1) == [("player", None)]


def test_active_only_still_takes_a_role_holder(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "signup", False)])
    link(engine, "signup")
    g = add_giveaway(engine, 1, role_id=ROLE, entry_list="affiliates", active_only=True)
    guild = FakeGuild({DISCORD_ID: SimpleNamespace(roles=[SimpleNamespace(id=ROLE)])})
    assert enter(manager(engine, guild, monkeypatch), g, username="signup")


def test_active_under_any_identity_is_active(engine, monkeypatch):
    """One person, known to the site by Kick and by Discord: each row carries their flag."""
    make_list(engine, members=[("discord", str(DISCORD_ID), None, True)])
    link(engine, "viewer")
    g = add_giveaway(engine, 1, entry_list="affiliates", active_only=True)
    assert enter(manager(engine, FakeGuild(), monkeypatch), g, username="viewer")


# ---------------------------------------------------------------------------
# Discord giveaways: the Join button
# ---------------------------------------------------------------------------
def member(discord_id=DISCORD_ID, roles=(), name="fan"):
    return SimpleNamespace(
        id=discord_id, name=name, display_name=name, display_avatar=None, roles=[SimpleNamespace(id=r) for r in roles]
    )


def live(engine, gid):
    return gp._active_discord_giveaway(engine, SERVER, giveaway_id=gid)


def refusal(engine, gid, who):
    return gp._gate_refusal(engine, SERVER, live(engine, gid), who)


def test_a_member_stands_on_a_list_by_discord_or_a_linked_chat_account(engine):
    make_list(
        engine,
        members=[
            ("discord", "1", None, True),
            ("kick", "77", "NickFan", False),
            ("twitch", "88", "streamfan", True),
        ],
    )
    assert member_standing(engine, SERVER, "affiliates", 1) == (True, False)
    link(engine, "nickfan", discord_id=2)
    assert member_standing(engine, SERVER, "affiliates", 2) == (False, True)
    link(engine, "streamfan", platform="twitch", discord_id=2)
    assert member_standing(engine, SERVER, "affiliates", 2) == (True, True), "their best standing counts"
    assert member_standing(engine, SERVER, "affiliates", 3) == (None, False)


def test_join_is_open_to_whoever_is_on_the_list(engine):
    make_list(engine, members=[("discord", str(DISCORD_ID), None)], hint="Verify at nickcleveland.com.")
    add_giveaway(engine, 1, entry_list="affiliates", method="discord")
    assert refusal(engine, 1, member()) is None

    told = refusal(engine, 1, member(discord_id=5))
    assert told.startswith("This giveaway is only for Verified affiliates. Verify at nickcleveland.com.")
    assert "Link that account" in told, "they may be on it by a chat account they haven't linked"
    link(engine, "someone", discord_id=5)
    assert "Link that account" not in refusal(engine, 1, member(discord_id=5))


def test_join_with_active_only_tells_a_listed_member_why(engine):
    make_list(engine, members=[("discord", "5", None, False), ("discord", "6", None, True)], hint="Verify first.")
    add_giveaway(engine, 1, entry_list="affiliates", active_only=True, method="discord")
    assert refusal(engine, 1, member(discord_id=6)) is None
    assert refusal(engine, 1, member(discord_id=5)) == (
        "This giveaway is only for active Verified affiliates. You are on the list, but not marked active right now."
    )


def test_join_with_a_role_and_a_list_takes_either(engine):
    make_list(engine, members=[("discord", "5", None, True)])
    add_giveaway(engine, 1, role_id=ROLE, entry_list="affiliates", active_only=True, method="discord")
    assert refusal(engine, 1, member(discord_id=5)) is None
    assert refusal(engine, 1, member(discord_id=7, roles=[ROLE])) is None
    assert f"active Verified affiliates or members with <@&{ROLE}>" in refusal(engine, 1, member(discord_id=8))


def test_a_role_only_giveaway_reads_as_it_did(engine):
    add_giveaway(engine, 1, role_id=ROLE, method="discord")
    add_giveaway(engine, 2, method="discord")
    assert refusal(engine, 1, member(roles=[ROLE])) is None
    assert refusal(engine, 1, member()) == f"This giveaway is limited to <@&{ROLE}> members."
    assert refusal(engine, 2, member()) is None
    assert gp._requirement_line(engine, SERVER, live(engine, 1)) == f"Requires <@&{ROLE}>"
    assert gp._requirement_line(engine, SERVER, live(engine, 2)) == ""


def test_the_panel_says_who_can_join(engine):
    make_list(engine, hint="Verify your Stake account at nickcleveland.com to enter.")
    add_giveaway(engine, 1, role_id=ROLE, entry_list="affiliates", active_only=True, method="discord")
    assert gp._requirement_line(engine, SERVER, live(engine, 1)) == (
        f"Only for active Verified affiliates or members with <@&{ROLE}>. "
        "Verify your Stake account at nickcleveland.com to enter."
    )


def join(engine, gid, who):
    """One Join press past the gates, as the panel commits it."""
    return gp.GiveawayPanelView._do_commit_entry(SimpleNamespace(engine=engine), SERVER, who, live(engine, gid))


def discord_tickets(engine, gid):
    with engine.connect() as conn:
        return {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                text("SELECT discord_id, entry_count, bonus_entries FROM giveaway_entries WHERE giveaway_id = :g"),
                {"g": gid},
            )
        }


def test_an_active_member_joins_with_the_extra_entries_outside_their_cap(engine):
    make_list(engine, members=[("discord", "5", None, True), ("discord", "6", None, False)])
    add_giveaway(engine, 1, entry_list="affiliates", method="discord")
    set_bonus(engine, 1, 4, allow_multiple=True, max_entries=2)

    assert [join(engine, 1, member(discord_id=5))[0] for _ in range(3)] == [True, True, False]
    assert [join(engine, 1, member(discord_id=6))[0] for _ in range(3)] == [True, True, False]
    assert discord_tickets(engine, 1) == {5: (6, 4), 6: (2, 0)}
    # The check before the questions are asked agrees with the commit.
    check = gp.GiveawayPanelView._entry_block_reason
    assert "maximum of 2" in check(SimpleNamespace(engine=engine), live(engine, 1), SERVER, 5)


def test_the_list_bonus_stacks_on_a_role_bonus(engine, monkeypatch):
    make_list(engine, members=[("discord", "5", None, True)])
    add_giveaway(engine, 1, entry_list="affiliates", method="discord")
    set_bonus(engine, 1, 4, allow_multiple=True, max_entries=2)
    giveaway = {**live(engine, 1), "bonus_roles": {str(ROLE): 2}}
    monkeypatch.setattr(gp, "_active_discord_giveaway", lambda *a, **k: giveaway)

    # Two joins at 1 + 2 tickets each, and the list's 4 once.
    assert [join(engine, 1, member(discord_id=5, roles=[ROLE]))[0] for _ in range(3)] == [True, True, False]
    assert discord_tickets(engine, 1) == {5: (10, 4)}


def test_a_template_takes_its_list_to_a_discord_giveaway():
    """What /giveaway start inserts, with the list, its active-only rule and its bonus."""
    described = giveaway_commands._describe_template(
        {"name": "Weekly", "entry_method": "discord", "entry_list": "affiliates", "list_active_only": True}
    )
    assert "limited to an entry list’s active members" in described
    assert "affiliates" not in described, "the list is the owner's; whoever opens this panel may not be"

    class Row:
        def __init__(self):
            self.params = None

        def begin(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, statement, params=None):
            self.params = self.params or params
            raise StopHere

    class StopHere(Exception):
        pass

    def inserted(**tpl):
        row = Row()
        interaction = SimpleNamespace(guild_id=SERVER, user=SimpleNamespace(id=1, name="op"), channel_id=9)
        with pytest.raises(StopHere):
            asyncio.run(
                giveaway_commands._create_giveaway_from_template(
                    SimpleNamespace(), row, interaction, {"id": 1, "entry_method": "discord", **tpl}, "T", None, 10
                )
            )
        return tuple(row.params[k] for k in ("entry_list", "list_active_only", "list_bonus"))

    assert inserted(entry_list="affiliates", list_active_only=True, list_bonus_entries=3) == ("affiliates", True, 3)
    assert inserted(entry_list=None, list_active_only=True, list_bonus_entries=3) == (None, False, None)


# ---------------------------------------------------------------------------
# What chat is told
# ---------------------------------------------------------------------------
def test_the_requirement_reads_as_either_one(engine):
    make_list(engine, hint="Verify your Stake account at nickcleveland.com to enter.")
    guild = FakeGuild(roles={ROLE: SimpleNamespace(name="Affiliate")})

    who, hint = entry_requirement(engine, guild, SERVER, ROLE, "affiliates")
    assert who == "Verified affiliates or members with the Affiliate role in Discord"
    assert hint == "Verify your Stake account at nickcleveland.com to enter."

    who, _ = entry_requirement(engine, guild, SERVER, ROLE, "affiliates", mention_role=True)
    assert who == f"Verified affiliates or members with <@&{ROLE}>"
    assert entry_requirement(engine, guild, SERVER, None, None) == (None, None)
    assert entry_requirement(engine, guild, SERVER, None, "missing") == ("the giveaway's entry list", None)

    who, _ = entry_requirement(engine, guild, SERVER, None, "affiliates", active_only=True)
    assert who == "active Verified affiliates"
    who, _ = entry_requirement(engine, guild, SERVER, None, "missing", active_only=True)
    assert who == "active viewers on the giveaway's entry list"


# ---------------------------------------------------------------------------
# Names for the Discord ids on a list (the dashboard's Entry lists tab)
# ---------------------------------------------------------------------------
class NamesBot:
    """The bot's user cache, and Discord's API behind fetch_user."""

    def __init__(self, users=None, api=None):
        self.users = users or {}
        self.api = api or {}
        self.fetched = []

    def get_user(self, discord_id):
        return self.users.get(discord_id)

    async def fetch_user(self, discord_id):
        self.fetched.append(discord_id)
        if discord_id not in self.api:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown User")
        return self.api[discord_id]


def person(global_name, name):
    return SimpleNamespace(global_name=global_name, name=name)


def guild_with(members=None, server=SERVER):
    guild = FakeGuild(members=members)
    guild.id = server
    return guild


def names(engine, server=SERVER):
    with engine.connect() as conn:
        return dict(
            conn.execute(
                text("SELECT discord_id, display_name FROM giveaway_list_discord_names WHERE discord_server_id = :s"),
                {"s": server},
            ).fetchall()
        )


def refresh(engine, guild, bot):
    return asyncio.run(refresh_list_names(bot, engine, guild))


def test_a_discord_member_on_a_list_is_named_from_the_member_cache(engine):
    make_list(engine, members=[("discord", "111", None), ("discord", "222", None), ("kick", "5", "kickguy")])
    guild = guild_with({111: person("Nick Fan", "nickfan")})
    bot = NamesBot(users={222: person(None, "plain_name")})

    assert refresh(engine, guild, bot) == 2
    # Display name = global_name, else the account username.
    assert names(engine) == {"111": "Nick Fan", "222": "plain_name"}
    assert bot.fetched == []


def test_someone_no_cache_holds_is_fetched_once(engine):
    make_list(engine, members=[("discord", "333", None), ("discord", "444", None)])
    bot = NamesBot(api={333: person("Fetched", "fetched")})

    refresh(engine, guild_with(), bot)
    assert names(engine) == {"333": "Fetched"} and sorted(bot.fetched) == [333, 444]
    # 333 has a name now: only the unknown one is asked about again.
    refresh(engine, guild_with(), bot)
    assert sorted(bot.fetched) == [333, 444, 444]


def test_lookups_through_the_api_are_capped_per_refresh(engine, monkeypatch):
    monkeypatch.setattr(entry_lists, "NAME_FETCHES_PER_REFRESH", 2)
    make_list(engine, members=[("discord", str(500 + i), None) for i in range(5)])
    bot = NamesBot()
    refresh(engine, guild_with(), bot)
    assert len(bot.fetched) == 2


def test_a_rename_is_picked_up_and_someone_off_every_list_is_forgotten(engine):
    make_list(engine, members=[("discord", "111", None), ("discord", "222", None)])
    make_list(engine, key="theirs", server=OTHER_SERVER, members=[("discord", "111", None)])
    guild = guild_with({111: person("Old", "x"), 222: person("Stays", "y")})
    refresh(engine, guild, NamesBot())
    refresh(engine, guild_with({111: person("Theirs", "x")}, server=OTHER_SERVER), NamesBot())

    guild.members[111] = person("New", "x")
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM giveaway_list_members WHERE platform_user_id = '222'"))
    assert refresh(engine, guild, NamesBot()) == 1
    assert names(engine) == {"111": "New"}
    # Another server's names are its own.
    assert names(engine, OTHER_SERVER) == {"111": "Theirs"}


def test_an_unchanged_name_is_not_written_again(engine):
    make_list(engine, members=[("discord", "111", None)])
    guild = guild_with({111: person("Same", "s")})
    assert refresh(engine, guild, NamesBot()) == 1
    assert refresh(engine, guild, NamesBot()) == 0


def test_an_entry_records_its_chat_and_the_chatter_id(engine, monkeypatch):
    """The dashboard's public API names a chat winner's linked Discord account from these."""
    giveaway = add_giveaway(engine, 30)
    m = manager(engine, FakeGuild(), monkeypatch)
    assert enter(m, giveaway, "kickfan")
    assert enter(m, giveaway, "twitchfan", platform="twitch", platform_user_id=777)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT kick_username, platform, platform_user_id FROM giveaway_entries "
                "WHERE giveaway_id = 30 ORDER BY id"
            )
        ).fetchall()
    assert [tuple(r) for r in rows] == [("kickfan", "kick", None), ("twitchfan", "twitch", "777")]


# ---------------------------------------------------------------------------
# Extra entries for the members a list marks active
# ---------------------------------------------------------------------------
def set_bonus(engine, gid, bonus, allow_multiple=False, max_entries=1):
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE giveaways SET list_bonus_entries = :b, allow_multiple_entries = :m, max_entries_per_user = :x "
                "WHERE id = :g"
            ),
            {"b": bonus, "m": allow_multiple, "x": max_entries, "g": gid},
        )


def tickets(engine, gid):
    with engine.connect() as conn:
        return {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                text("SELECT kick_username, entry_count, bonus_entries FROM giveaway_entries WHERE giveaway_id = :g"),
                {"g": gid},
            )
        }


def test_an_active_member_enters_with_the_extra_entries(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "player", True), ("kick", None, "signup", False)])
    g = add_giveaway(engine, 1, entry_list="affiliates")
    set_bonus(engine, 1, 4)
    m = manager(engine, FakeGuild(), monkeypatch)

    assert enter(m, g, username="player")
    assert enter(m, g, username="signup")
    # 1 + 4 tickets in the draw for the active member, 1 for the rest.
    assert tickets(engine, 1) == {"player": (5, 4), "signup": (1, 0)}


def test_no_bonus_is_given_until_the_giveaway_sets_one(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "player", True)])
    g = add_giveaway(engine, 1, entry_list="affiliates")
    assert enter(manager(engine, FakeGuild(), monkeypatch), g, username="player")
    assert tickets(engine, 1) == {"player": (1, 0)}


def test_an_active_member_known_by_their_linked_discord_gets_it_too(engine, monkeypatch):
    make_list(engine, members=[("discord", str(DISCORD_ID), None, True)])
    link(engine, "viewer")
    g = add_giveaway(engine, 1, entry_list="affiliates")
    set_bonus(engine, 1, 2)
    assert enter(manager(engine, FakeGuild(), monkeypatch), g, username="viewer")
    assert tickets(engine, 1) == {"viewer": (3, 2)}


def test_the_bonus_never_uses_up_the_per_user_cap(engine, monkeypatch):
    """Multiple entries allowed, three per viewer: the active member still gets
    three joins, the bonus on top, given once."""
    make_list(engine, members=[("kick", None, "player", True)])
    g = add_giveaway(engine, 1, entry_list="affiliates")
    set_bonus(engine, 1, 10, allow_multiple=True, max_entries=3)
    m = manager(engine, FakeGuild(), monkeypatch)

    assert [bool(enter(m, g, username="player")) for _ in range(3)] == [True, True, True]
    assert enter(m, g, username="player").refusal == gm.MAX_ENTRIES
    assert tickets(engine, 1) == {"player": (13, 10)}


def test_a_bonus_set_mid_run_counts_for_entries_from_then_on(engine, monkeypatch):
    make_list(engine, members=[("kick", None, "early", True), ("kick", None, "late", True)])
    g = add_giveaway(engine, 1, entry_list="affiliates")
    m = manager(engine, FakeGuild(), monkeypatch)
    assert enter(m, g, username="early")
    set_bonus(engine, 1, 3)
    assert enter(m, g, username="late")
    assert tickets(engine, 1) == {"early": (1, 0), "late": (4, 3)}
