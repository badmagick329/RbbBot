from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from rbb_bot.application.status_rotation.catalogue import Catalogue, Song
from rbb_bot.application.status_rotation.rotation import Status, StatusRotation
from rbb_bot.cogs.admin_cog import AdminCog
from rbb_bot.infrastructure.status_rotation.presence import StatusRotationTask


@pytest.mark.asyncio
async def test_reconcile_guilds_command_uses_ready_guild_ids():
    ctx = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(
        guilds=[SimpleNamespace(id=1), SimpleNamespace(id=2)], logger=Mock()
    )
    cog = AdminCog(bot)

    with patch(
        "rbb_bot.cogs.admin_cog.GuildDataService.reconcile_departed_guilds",
        new=AsyncMock(return_value=[3]),
    ) as reconcile_departed_guilds:
        await AdminCog.reconcile_guilds.callback(cog, ctx)

    reconcile_departed_guilds.assert_awaited_once_with([1, 2])
    ctx.send.assert_awaited_once_with("Marked 1 legacy departed server.")
    bot.logger.info.assert_called_once_with(
        "Legacy guild reconciliation complete count=%s guild_ids=%s", 1, "3"
    )


@pytest.mark.asyncio
async def test_privacy_status_contains_only_counts_and_state():
    ctx = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(logger=Mock())
    cog = AdminCog(bot)

    with patch(
        "rbb_bot.cogs.admin_cog.UserDataService.status",
        new=AsyncMock(
            return_value={
                "exists": True,
                "reminder_count": 2,
                "source_entry_count": 3,
                "tag_opt_out": True,
                "has_blacklist": True,
            }
        ),
    ):
        await AdminCog.privacy_status.callback(cog, ctx, 123)

    sent = ctx.send.await_args.args[0]
    assert "reminders=2" in sent
    assert "source_entries=3" in sent
    assert "text" not in sent
    assert "url" not in sent


NOW = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)


def presence_cog():
    engine = StatusRotation(
        Catalogue((Song("Psycho", "Red Velvet", timedelta(minutes=3)),))
    )
    rotation = StatusRotationTask(engine, SimpleNamespace(), clock=lambda: NOW)
    return AdminCog(SimpleNamespace(status_rotation=rotation)), engine


async def run_cmd(cog, text):
    ctx = SimpleNamespace(send=AsyncMock())
    await AdminCog.cmd.callback(cog, ctx, cmd_text=text)
    return ctx.send.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, text, duration",
    [
        ("presence Back at 9 PM KST 2h", "Back at 9 PM KST", timedelta(hours=2)),
        ("Presence  Comeback Day  1D", "Comeback Day", timedelta(days=1)),
        ("presence Ice Cream Cake", "Ice Cream Cake", timedelta(hours=1)),
        ("presence 30m", "30m", timedelta(hours=1)),
    ],
)
async def test_presence_overrides_status_with_original_casing(command, text, duration):
    cog, engine = presence_cog()
    reply = await run_cmd(cog, command)
    assert await engine.next(NOW) == Status(text, NOW + duration)
    assert f'"{text}"' in reply
    assert f"<t:{int((NOW + duration).timestamp())}:R>" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["presence Hi 0m", "presence Hi 31d"])
async def test_presence_refuses_out_of_range_durations(command):
    cog, engine = presence_cog()
    assert "between 1m and 30d" in await run_cmd(cog, command)
    assert (await engine.next(NOW)).text.startswith("🎧")


@pytest.mark.asyncio
async def test_presence_without_text_ends_the_override_early():
    cog, engine = presence_cog()
    await run_cmd(cog, "presence Back soon")
    assert "ended" in await run_cmd(cog, "presence")
    assert (await engine.next(NOW)).text.startswith("🎧")
    assert "No status override" in await run_cmd(cog, "presence")
