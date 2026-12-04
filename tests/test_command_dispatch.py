"""RBB-31 regressions driven through real command dispatch.

Each test runs the production bot and cogs against the test database, with Discord
faked at the wire by `tests/test_helpers/discord_harness.py`. Assertions read what the
bot sent over HTTP and what it stored, so decorators, checks, aliases and the global
error handler are all on the path.
"""

from dataclasses import dataclass

import discord
import pytest
import pytest_asyncio

from rbb_bot.infrastructure.guild_prefixes.repository import (
    TortoiseGuildPrefixRepository,
)
from rbb_bot.models import CustomRole
from tests.test_helpers.discord_harness import running_bot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PREFIX = "!"  # tests/fixtures/test_config.yaml
MISSING_MANAGE_SERVER = (
    "❌ You are missing Manage Server permission(s) to run this command."
)


@pytest_asyncio.fixture
async def harness(test_database, monkeypatch):
    async with running_bot(monkeypatch) as harness:
        yield harness
        assert harness.api.unhandled == []


# --- prefix (RBB-32) ----------------------------------------------------------------


@pytest.fixture
def prefix_guild(harness):
    g = harness.guild()
    admin_role = g.role("Admin", permissions=discord.Permissions(manage_guild=True))
    general = g.text_channel("general")
    member = g.member("member")  # @everyone permissions only
    admin = g.member("admin", roles=[admin_role])
    guild = g.build()
    return guild.get_channel(general), member, admin


async def stored_prefix(guild_id):
    return await TortoiseGuildPrefixRepository().prefix(guild_id)


async def test_member_without_manage_server_can_view_but_not_change_prefix(
    harness, prefix_guild
):
    channel, member, _ = prefix_guild

    assert await harness.run(channel, member, "!prefix") == ["Current prefix: !"]
    assert await harness.run(channel, member, "!prefix !!") == [MISSING_MANAGE_SERVER]

    assert await stored_prefix(channel.guild.id) == PREFIX
    assert channel.guild.id not in harness.bot.guild_prefixes
    assert harness.logged_errors == []


async def test_member_without_manage_server_is_refused_over_slash(
    harness, prefix_guild
):
    channel, member, _ = prefix_guild

    await harness.slash(
        channel, member, "prefix", [{"name": "new_prefix", "type": 3, "value": "!!"}]
    )

    callback = harness.api.requests(
        "POST", "/interactions/{webhook_id}/{webhook_token}/callback"
    )
    assert [call.json["data"]["content"] for call in callback] == [
        MISSING_MANAGE_SERVER
    ]
    assert await stored_prefix(channel.guild.id) == PREFIX
    assert harness.logged_errors == []


async def test_admin_changes_prefix_and_the_new_prefix_dispatches(
    harness, prefix_guild
):
    channel, member, admin = prefix_guild

    assert await harness.run(channel, admin, "!prefix !!") == ["Setting prefix to !!"]

    assert await stored_prefix(channel.guild.id) == "!!"
    assert harness.bot.guild_prefixes[channel.guild.id] == "!!"
    assert await harness.run(channel, member, "!!prefix") == ["Current prefix: !!"]
    assert await harness.run(channel, member, "!prefix") == []


async def test_prefix_length_limit_is_ten_characters(harness, prefix_guild):
    channel, _, admin = prefix_guild

    assert await harness.run(channel, admin, "!prefix 0123456789") == [
        "Setting prefix to 0123456789"
    ]
    assert await harness.run(channel, admin, "0123456789prefix 0123456789a") == [
        "Prefix must be at most 10 characters"
    ]
    assert await stored_prefix(channel.guild.id) == "0123456789"


async def test_prefix_in_direct_messages_replies_guild_only(harness):
    user = harness.user("dm-user")
    channel = harness.dm_channel(user)

    assert await harness.run(channel, user, "!prefix") == [
        "❌ This command cannot be used in private messages."
    ]
    assert await harness.run(channel, user, "!prefix !!") == [
        "❌ This command cannot be used in private messages."
    ]
    assert harness.logged_errors == []


# --- comebacks (RBB-33) -------------------------------------------------------------


@pytest.mark.parametrize("invocation", ["comebacks", "cb", "cbs", "comeback"])
async def test_comebacks_aliases_invoke_the_command(harness, invocation):
    g = harness.guild()
    general = g.text_channel("general")
    member = g.member("member")
    channel = g.build().get_channel(general)

    replies = await harness.run(channel, member, f"!{invocation}")

    # The release store is empty, so the command falls back to older releases and
    # finds none either; any reply at all proves the alias reached the command.
    assert replies == ["No releases found"]
    assert harness.api.requests("POST", "/channels/{channel_id}/typing")
    assert harness.logged_errors == []


# --- custom roles (RBB-34) ----------------------------------------------------------


@pytest.fixture
def roles_guild(harness):
    g = harness.guild()
    manager_role = g.role(
        "Mods", permissions=discord.Permissions(manage_roles=True, manage_guild=True)
    )
    bot_role = g.role("RBB", permissions=discord.Permissions(manage_roles=True))
    loner_role = g.role("Loner")
    general = g.text_channel("general")
    mod = g.member("mod", roles=[manager_role])
    alice = g.member("alice", roles=[loner_role])
    bob = g.member("bob")
    guild = g.build(bot_roles=[bot_role])
    return RolesGuild(guild, guild.get_channel(general), mod, alice, bob)


@dataclass
class RolesGuild:
    guild: discord.Guild
    channel: discord.TextChannel
    mod: int
    alice: int
    bob: int


async def enable_custom_roles(harness, g, max_roles):
    assert await harness.run(g.channel, g.mod, "!roles enable true") == [
        "Custom roles are now enabled. I will need `manage roles` permission. "
        "For a custom role's colour to show, my role must be above the member's "
        "other coloured roles."
    ]
    assert await harness.run(g.channel, g.mod, f"!roles max {max_roles}") == [
        f"Maximum number of custom roles per user is now {max_roles}"
    ]


def created_roles(harness):
    return [
        call.json for call in harness.api.requests("POST", "/guilds/{guild_id}/roles")
    ]


async def test_roles_add_expands_short_hex_colour(harness, roles_guild):
    g = roles_guild
    await enable_custom_roles(harness, g, 1)

    replies = await harness.run(g.channel, g.alice, "!roles add #abc Fancy")

    [created] = created_roles(harness)
    assert created["name"] == "Fancy"
    assert created["colors"]["primary_color"] == 0xAABBCC
    role = discord.utils.get(g.guild.roles, name="Fancy")
    assert replies == [f"Created role <@&{role.id}>"]
    assert role in g.guild.get_member(g.alice).roles
    assert harness.logged_errors == []


async def test_unrelated_unshared_role_does_not_count_towards_the_limit(
    harness, roles_guild
):
    # Alice alone holds "Loner", which the bot never recorded. With a limit of one
    # she still gets one custom role; the second request meets the limit. (`roles add`
    # allows two uses per five seconds, so the test stays within two.)
    g = roles_guild
    await enable_custom_roles(harness, g, 1)

    first = await harness.run(g.channel, g.alice, "!roles add #111111 One")
    second = await harness.run(g.channel, g.alice, "!roles add #222222 Two")

    one = discord.utils.get(g.guild.roles, name="One")
    assert first == [f"Created role <@&{one.id}>"]
    assert second == [
        "You already have 1 custom roles. Remove one or ask a server administrator for help."
    ]
    assert [role["name"] for role in created_roles(harness)] == ["One"]


async def privacy_delete(harness, channel, member_id):
    """Run /privacy delete and press its confirmation; return the final reply."""
    token = await harness.slash(
        channel, member_id, "privacy", [{"name": "delete", "type": 1, "options": []}]
    )
    prompt_id = harness.api.originals[token]
    await harness.press(channel, member_id, prompt_id, "Delete my data")
    return harness.api.messages[prompt_id]


async def alice_owns_solo_and_shared_roles(harness, g):
    await enable_custom_roles(harness, g, 2)
    await harness.run(g.channel, g.alice, "!roles add #abcdef Solo")
    await harness.run(g.channel, g.alice, "!roles add #fedcba Shared")
    solo = discord.utils.get(g.guild.roles, name="Solo")
    shared = discord.utils.get(g.guild.roles, name="Shared")
    # A moderator hands Alice's role to Bob by hand.
    harness.member_update(g.guild.id, g.bob, add_roles=[shared.id])
    assert {m.id for m in shared.members} == {g.alice, g.bob}
    return solo, shared


async def test_privacy_delete_removes_unshared_role_and_keeps_shared_one(
    harness, roles_guild
):
    g = roles_guild
    solo, shared = await alice_owns_solo_and_shared_roles(harness, g)

    reply = await privacy_delete(harness, g.channel, g.alice)

    deletes = harness.api.requests("DELETE", "/guilds/{guild_id}/roles/{role_id}")
    assert [call.path for call in deletes] == [f"/guilds/{g.guild.id}/roles/{solo.id}"]
    assert g.guild.get_role(solo.id) is None
    assert g.guild.get_role(shared.id) is not None
    assert not await CustomRole.filter(guild__id=g.guild.id).exists()
    assert reply["content"] == "Your stored data has been deleted."
    assert reply["flags"] & 64
    assert harness.logged_errors == []


async def test_privacy_delete_forgets_role_discord_refuses_and_names_it(
    harness, roles_guild
):
    g = roles_guild
    solo, _ = await alice_owns_solo_and_shared_roles(harness, g)
    harness.api.fail("DELETE", f"/guilds/{g.guild.id}/roles/{solo.id}")

    reply = await privacy_delete(harness, g.channel, g.alice)

    assert not await CustomRole.filter(guild__id=g.guild.id).exists()
    assert g.guild.get_role(solo.id) is not None
    assert reply["content"] == (
        "Your stored data has been deleted.\n\n"
        "I could not delete these custom roles in Discord. Their records are deleted, "
        "so ask each server's moderators to remove them:\n"
        f"- Solo in {g.guild.name}"
    )
    # The refusal is logged for the owner; nothing else went wrong.
    assert harness.logged_errors == [
        f"Custom role deletion failed guild_id={g.guild.id} role_id={solo.id}"
    ]


# --- sources (RBB-35) ---------------------------------------------------------------


@pytest.fixture
def sources_guild(harness, monkeypatch):
    g = harness.guild()
    general = g.text_channel("general")
    confirmations = g.text_channel("confirmations")
    alice = g.member("alice")
    twin_one = g.member("same")
    twin_two = g.member("same")
    guild = g.build()
    monkeypatch.setenv("RBB_CONFIRMATION_CHANNEL_ID", str(confirmations))
    monkeypatch.setenv("RBB_CONFIRMATION_GUILD_ID", str(guild.id))
    return guild.get_channel(general), confirmations, alice, twin_one, twin_two


async def submit_source(harness, channel, user_id, command):
    """Run a source add/edit and press Yes on its confirmation prompt."""
    before = len(harness.api.calls)
    task = harness.start(channel, user_id, command)
    prompt = await harness.wait_for_request(
        lambda call: call.method == "POST"
        and call.path == f"/channels/{channel.id}/messages"
        and bool(call.json.get("components")),
        since=before,
    )
    await harness.press(channel, user_id, int(prompt.response["id"]), "Yes")
    await task
    await harness.settle()


async def test_source_find_credits_submitter_by_current_name(harness, sources_guild):
    channel, confirmations, alice, *_ = sources_guild
    emote = "<:pog:123456789012345678>"

    await submit_source(
        harness, channel, alice, f"!source add {emote} https://example.com/one"
    )
    harness.member_update(channel.guild.id, alice, username="alice-renamed")
    await submit_source(
        harness, channel, alice, f"!source edit {emote} https://example.com/two"
    )

    assert await harness.run(channel, alice, f"!source find {emote}") == [
        "https://example.com/two\nSubmitted by alice-renamed"
    ]
    posts = harness.api.sent_to(confirmations)
    assert len(posts) == 2
    assert "User name: alice-renamed" in posts[1]["content"]
    replies = [body["content"] for body in harness.api.sent_to(channel.id)]
    assert replies.count("Source added. Thank you! (ﾉ◕ヮ◕)ﾉ*:･ﾟ✧") == 1
    assert replies.count("Source edited. Thank you! (ﾉ◕ヮ◕)ﾉ*:･ﾟ✧") == 1
    assert harness.logged_errors == []


async def test_source_list_counts_same_named_submitters_separately(
    harness, sources_guild
):
    channel, _, _, twin_one, twin_two = sources_guild

    await submit_source(
        harness,
        channel,
        twin_one,
        "!source add <:one:111111111111111111> https://a.io/1",
    )
    await submit_source(
        harness,
        channel,
        twin_two,
        "!source add <:two:222222222222222222> https://a.io/2",
    )

    before = len(harness.api.calls)
    await harness.run(channel, twin_one, "!source list")
    [listing] = [
        call.json
        for call in harness.api.calls[before:]
        if call.path == f"/channels/{channel.id}/messages"
    ]
    [embed] = listing["embeds"]
    assert [(field["name"], field["value"]) for field in embed["fields"]] == [
        ("same", "1 submissions"),
        ("same", "1 submissions"),
    ]
    assert harness.logged_errors == []


# --- emotes (RBB-36) ----------------------------------------------------------------


@pytest.mark.parametrize("delete_previous", ["true", "false"])
async def test_post_now_refuses_once_when_bot_cannot_send_in_emotes_channel(
    harness, delete_previous
):
    g = harness.guild()
    admin_role = g.role("Admin", permissions=discord.Permissions(manage_emojis=True))
    bot_role = g.role(
        "RBB",
        permissions=discord.Permissions(
            manage_messages=True, read_message_history=True, view_channel=True
        ),
    )
    general = g.text_channel("general")
    emotes = g.text_channel(
        "emotes", deny={bot_role: discord.Permissions(send_messages=True)}
    )
    g.emoji("kekw")
    g.emoji("dance", animated=True)
    admin = g.member("admin", roles=[admin_role])
    channel = g.build(bot_roles=[bot_role]).get_channel(general)
    assert await harness.run(
        channel, admin, f"!emote post assign <#{emotes}> {delete_previous}"
    ) == [f"Assigned <#{emotes}> to post emotes in"]
    before = len(harness.api.calls)

    replies = await harness.run(channel, admin, "!emote post now")

    assert replies == ["I don't have send messages permission in the emotes channel"]
    assert harness.api.touching(emotes) == []
    assert [call.path for call in harness.api.calls[before:]] == [
        f"/channels/{general}/messages"
    ]
    assert harness.logged_errors == []
