import asyncio
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from rbb_bot.application.status_rotation.catalogue import Catalogue, Song, song_weights
from rbb_bot.application.status_rotation.constants import MIN_SPACING
from rbb_bot.application.status_rotation.rotation import Status, StatusRotation
from rbb_bot.infrastructure.status_rotation.catalogue_file import (
    CatalogueError,
    load_catalogue,
    parse_catalogue,
)
from rbb_bot.infrastructure.status_rotation.presence import StatusRotationTask

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)


def song(title, duration=timedelta(minutes=3), **changes):
    return Song(title, "Red Velvet", duration, **changes)


def rotation(*songs, seed=1):
    return StatusRotation(Catalogue(songs), rng=random.Random(seed))


async def play(engine, count, start=NOW):
    statuses, now = [], start
    for _ in range(count):
        status = await engine.next(now)
        statuses.append(status)
        now = status.until
    return statuses


async def test_weights_follow_stream_root_floor_favourite_solo_and_bias():
    weights = song_weights(
        (
            song("Hit", streams=10_000),
            song("Half", streams=2_500),
            song("Obscure", streams=1),
            song("Unknown"),
            song("Favourite", streams=10_000, favourite=True),
            song("Solo", streams=10_000, member_solo=True),
            song("Pushed", streams=2_500, bias=3),
        )
    )
    assert weights == pytest.approx((1.0, 0.5, 0.15, 0.15, 2.0, 0.4, 1.5))


async def test_heavier_song_plays_more_and_never_twice_in_a_row():
    engine = rotation(
        song("Psycho", streams=100_000_000), song("B1"), song("B2"), song("B3")
    )
    texts = [status.text for status in await play(engine, 2000)]
    assert all(a != b for a, b in zip(texts, texts[1:]))
    counts = Counter(texts)
    hit = counts["🎧 Listening to Psycho — Red Velvet"]
    assert all(
        hit > 2 * counts[f"🎧 Listening to {b} — Red Velvet"]
        for b in "B1 B2 B3".split()
    )


async def test_zero_bias_song_never_plays_and_a_lone_song_may_repeat():
    engine = rotation(song("Psycho"), song("Off", bias=0.0))
    texts = {status.text for status in await play(engine, 50)}
    assert texts == {"🎧 Listening to Psycho — Red Velvet"}


async def test_song_holds_for_its_duration_but_at_least_min_spacing():
    long = await rotation(song("Psycho", timedelta(minutes=3, seconds=30))).next(NOW)
    short = await rotation(song("Intro", timedelta(seconds=20))).next(NOW)
    assert long.until == NOW + timedelta(minutes=3, seconds=30)
    assert short.until == NOW + MIN_SPACING


async def test_status_text_is_cut_to_128_characters():
    status = await rotation(song("x" * 200)).next(NOW)
    assert len(status.text) == 128 and status.text.endswith("…")


def catalogue_data(**song_changes):
    return {
        "snapshot": {
            "streams_source": ["https://kworb.net", "https://example.com"],
            "streams_date": NOW.date(),
            "durations_source": "Spotify",
            "schedule_source": "KBS",
            "schedule_checked": NOW.date(),
        },
        "songs": [
            {"title": "Psycho", "artist": "Red Velvet", "duration": "3:30"}
            | song_changes
        ],
    }


async def test_catalogue_reads_optional_song_fields():
    catalogue = parse_catalogue(
        catalogue_data(
            streams=5, member_solo=True, favourite_source="interview", bias=2
        )
    )
    assert catalogue.songs == (
        Song(
            "Psycho",
            "Red Velvet",
            timedelta(minutes=3, seconds=30),
            streams=5,
            member_solo=True,
            favourite=True,
            bias=2.0,
        ),
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"duration": "3:75"},
        {"duration": 210},
        {"duration": "0:00"},
        {"streams": -1},
        {"streams": "many"},
        {"member_solo": "yes"},
        {"bias": -1},
        {"bias": True},
        {"favorite_source": "typo"},
        {"title": "  "},
    ],
)
async def test_catalogue_refuses_bad_song_fields(changes):
    with pytest.raises(CatalogueError):
        parse_catalogue(catalogue_data(**changes))


async def test_catalogue_refuses_bad_snapshot_and_duplicates():
    data = catalogue_data()
    data["snapshot"]["streams_source"] = []
    with pytest.raises(CatalogueError):
        parse_catalogue(data)
    data = catalogue_data()
    data["songs"].append(dict(data["songs"][0], title="PSYCHO"))
    with pytest.raises(CatalogueError):
        parse_catalogue(data)


async def test_shipped_catalogue_loads():
    catalogue = load_catalogue()
    assert catalogue.songs
    assert any(weight > 0 for weight in song_weights(catalogue.songs))


class SteppedRotation:
    """Hands out queued statuses; the task's behaviour, not the engine's, is under test."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.called = asyncio.Event()

    async def next(self, now):
        self.called.set()
        return self.statuses.pop(0)


def presence_bot():
    return SimpleNamespace(change_presence=AsyncMock(), logger=Mock())


async def test_task_sends_custom_status_once_and_resends_on_reconnect():
    far = NOW + timedelta(hours=1)
    bot = presence_bot()
    engine = SteppedRotation(Status("🎧 Listening to Psycho — Red Velvet", far))
    task = StatusRotationTask(engine, bot, clock=lambda: NOW)
    await task.ready()
    await engine.called.wait()
    await asyncio.sleep(0)
    first = task.task
    await task.ready()
    assert task.task is first
    sent = [call.kwargs["activity"] for call in bot.change_presence.await_args_list]
    assert len(sent) == 2
    assert all(isinstance(activity, discord.CustomActivity) for activity in sent)
    assert {activity.state for activity in sent} == {
        "🎧 Listening to Psycho — Red Velvet"
    }
    await task.close()
