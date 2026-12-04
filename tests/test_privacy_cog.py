from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from rbb_bot.application.custom_roles.contracts import GuildRole
from rbb_bot.application.custom_roles.manage_roles import EraseOwnerCustomRoles
from rbb_bot.cogs.privacy_cog import PrivacyCog, PrivacyDeleteView
from rbb_bot.domain.custom_roles import RoleOwnership
from tests.test_custom_roles import (
    FakeGuild,
    FakeGuilds,
    FakeRepository,
    FakeRoleRecords,
)


@pytest.mark.asyncio
async def test_privacy_export_is_an_ephemeral_json_attachment():
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=AsyncMock())
    )
    cog = PrivacyCog(SimpleNamespace(logger=Mock()))

    with patch(
        "rbb_bot.cogs.privacy_cog.UserDataService.export",
        new=AsyncMock(
            return_value={"discord_user": None, "reminders": [], "source_entries": []}
        ),
    ):
        await PrivacyCog.export.callback(cog, interaction)

    kwargs = interaction.response.send_message.await_args.kwargs
    assert interaction.response.send_message.await_args.args == (
        "Here is your stored data.",
    )
    assert kwargs["ephemeral"] is True
    assert kwargs["file"].filename == "rbb-user-data.json"


@pytest.mark.asyncio
async def test_privacy_tags_updates_the_cached_global_preference():
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=AsyncMock())
    )
    cog = PrivacyCog(SimpleNamespace(logger=Mock()))

    with patch(
        "rbb_bot.cogs.privacy_cog.UserDataService.set_tag_opt_out",
        new=AsyncMock(return_value=True),
    ) as set_tag_opt_out:
        await PrivacyCog.tags.callback(cog, interaction, False)

    set_tag_opt_out.assert_awaited_once_with(1, True)
    interaction.response.send_message.assert_awaited_once_with(
        "Automatic tag responses are now disabled for you.", ephemeral=True
    )


@pytest.mark.asyncio
async def test_privacy_policy_returns_the_public_link_ephemerally():
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    config = SimpleNamespace(privacy_policy_url="https://example.test/privacy")
    cog = PrivacyCog(SimpleNamespace(logger=Mock(), config=config))

    await PrivacyCog.policy.callback(cog, interaction)

    interaction.response.send_message.assert_awaited_once_with(
        "RBB's Privacy Policy: https://example.test/privacy", ephemeral=True
    )


@pytest.mark.asyncio
async def test_privacy_delete_confirmation_is_requester_bound_and_pending_on_failure():
    cog = PrivacyCog(SimpleNamespace(logger=Mock()))
    view = PrivacyDeleteView(cog, user_id=1)
    other = SimpleNamespace(
        user=SimpleNamespace(id=2), response=SimpleNamespace(send_message=AsyncMock())
    )
    assert await view.interaction_check(other) is False
    other.response.send_message.assert_awaited_once()

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    cog.erase_custom_roles = Mock(execute=AsyncMock())
    with patch(
        "rbb_bot.cogs.privacy_cog.UserDataService.source_entries_for_deletion",
        new=AsyncMock(return_value=[SimpleNamespace()]),
    ), patch.object(
        cog.source_confirmation_service,
        "delete_confirmation_messages",
        new=AsyncMock(return_value=False),
    ):
        await view.children[0].callback(interaction)

    interaction.edit_original_response.assert_awaited_once()
    assert (
        "Deletion is pending"
        in interaction.edit_original_response.await_args.kwargs["content"]
    )

    # Nothing is erased while a confirmation post remains, so a retry finds everything.
    cog.erase_custom_roles.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_privacy_delete_removes_custom_roles_and_names_those_discord_refused():
    records = FakeRepository([RoleOwnership(10, 1), RoleOwnership(11, 1)])
    guild = FakeGuild(
        [GuildRole(10, frozenset({1})), GuildRole(11, frozenset())],
        refuse={10},
        guild_id=5,
    )
    discord_guild = SimpleNamespace(
        name="Fan Club",
        get_role=lambda role_id: SimpleNamespace(name="Pink *Star*"),
    )
    bot = SimpleNamespace(logger=Mock(), get_guild={5: discord_guild}.get)
    cog = PrivacyCog(bot)
    cog.erase_custom_roles = EraseOwnerCustomRoles(
        FakeRoleRecords({5: records}), FakeGuilds(guild)
    )
    view = PrivacyDeleteView(cog, user_id=1)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    with patch(
        "rbb_bot.cogs.privacy_cog.UserDataService.source_entries_for_deletion",
        new=AsyncMock(return_value=[]),
    ), patch.object(
        cog.source_confirmation_service,
        "delete_confirmation_messages",
        new=AsyncMock(return_value=True),
    ), patch(
        "rbb_bot.cogs.privacy_cog.UserDataService.delete_user_data",
        new=AsyncMock(return_value=True),
    ) as delete_user_data:
        await view.children[0].callback(interaction)

    assert guild.deleted == [11]
    assert records.records == []
    delete_user_data.assert_awaited_once_with(1)
    content = interaction.edit_original_response.await_args.kwargs["content"]
    assert content.startswith("Your stored data has been deleted.")
    assert "- Pink \*Star\* in Fan Club" in content
    assert bot.logger.error.call_args.args[1:] == (5, 10)
