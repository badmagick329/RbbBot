import asyncio
import random
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from rbb_bot.application.status_rotation.catalogue import (
    Catalogue,
    Show,
    Song,
    song_weights,
)
from rbb_bot.application.status_rotation.constants import (
    MIN_SPACING,
    SHOW_LENGTH,
    SONGS_PER_SLOT,
    WIN_GAP,
    WIN_LENGTH,
    WIN_WINDOW,
)
from rbb_bot.application.wins.latest import RecordedWin, WinsUnavailable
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


def rotation(*songs, shows=(), wins=None, seed=1, logger=None):
    return StatusRotation(
        Catalogue(songs, shows), wins=wins, rng=random.Random(seed), logger=logger
    )


async def play(engine, count, start=NOW):
    statuses, now = [], start
    for _ in range(count):
        status = await engine.next(now)
        statuses.append(status)
        now = status.until
    return statuses


async def slot_at(engine, now):
    """Play a fresh engine's first songs, then fill its first interlude slot at `now`."""
    for _ in range(SONGS_PER_SLOT):
        assert (await engine.next(now)).text.startswith("🎧")
    return await engine.next(now)


# 2026-12-04 is a Friday; Music Bank starts at 17:05 KST (08:05 UTC).
MUSIC_BANK = Show("Music Bank", 4, time(17, 5))
FRIDAY_KST_MIDNIGHT = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
BROADCAST_START = datetime(2026, 12, 4, 8, 5, tzinfo=timezone.utc)
SHOW_TEXT = "📺 Music Bank today at 17:05 KST"


def show_rotation(duration=timedelta(minutes=3)):
    return rotation(
        song("Psycho", duration), song("Bad Boy", duration), shows=(MUSIC_BANK,)
    )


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


async def test_show_line_fills_the_slot_after_every_third_song():
    statuses = await play(show_rotation(), 8)
    assert [status.text[0] for status in statuses] == list("🎧🎧🎧📺🎧🎧🎧🎧")
    assert statuses[3].text == SHOW_TEXT
    assert statuses[3].until == statuses[2].until + SHOW_LENGTH
    # The second slot has nothing due (shown 9 minutes ago), so a song starts at once.
    assert statuses[7].until == statuses[6].until + timedelta(minutes=3)


async def test_show_line_returns_only_after_more_than_the_gap():
    # Show line (6 min) + three songs puts the next slot exactly SHOW_GAP later.
    exact = await play(show_rotation(timedelta(minutes=18)), 8)
    assert exact[3].text == SHOW_TEXT and exact[7].text.startswith("🎧")
    later = await play(show_rotation(timedelta(minutes=18, seconds=1)), 8)
    assert later[3].text == SHOW_TEXT and later[7].text == SHOW_TEXT


@pytest.mark.parametrize(
    "now, due",
    [
        (FRIDAY_KST_MIDNIGHT - timedelta(seconds=1), False),
        (FRIDAY_KST_MIDNIGHT, True),
        (BROADCAST_START - timedelta(seconds=1), True),
        (BROADCAST_START, False),
        (BROADCAST_START + timedelta(hours=1), False),
        (FRIDAY_KST_MIDNIGHT + timedelta(days=1), False),
    ],
)
async def test_show_line_is_due_from_kst_midnight_until_the_broadcast_starts(now, due):
    status = await slot_at(show_rotation(), now)
    assert (status.text == SHOW_TEXT) is due


async def test_show_line_is_cut_short_when_the_broadcast_starts():
    status = await slot_at(show_rotation(), BROADCAST_START - timedelta(minutes=2))
    assert status.until == BROADCAST_START
    late = BROADCAST_START - timedelta(seconds=10)
    status = await slot_at(show_rotation(), late)
    assert status.until == late + MIN_SPACING


def win(id, day, show, artist="Red Velvet", title="Psycho"):
    return RecordedWin(id, day, show, 1, title, 1, "red-velvet", artist)


def wins_feed(*wins):
    return SimpleNamespace(execute=AsyncMock(return_value=wins))


def win_text(recorded):
    return f"🏆 {recorded.artist} won {recorded.show} with {recorded.song}"


SATURDAY_NOON_KST = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)


def win_rotation(*wins, duration=timedelta(minutes=3)):
    return rotation(
        song("Psycho", duration),
        song("Bad Boy", duration),
        shows=(MUSIC_BANK,),
        wins=wins_feed(*wins),
    )


@pytest.mark.parametrize(
    "recorded, anchor",
    [
        # A scheduled show is anchored at its broadcast start, matched ignoring case.
        (win(1, date(2026, 12, 4), "MUSIC BANK"), BROADCAST_START),
        # Unscheduled: the end of the win's KST date.
        (
            win(1, date(2026, 12, 4), "Show Champion"),
            datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc),
        ),
    ],
)
async def test_win_is_due_within_its_window_from_the_anchor(recorded, anchor):
    inside = await slot_at(
        win_rotation(recorded), anchor + WIN_WINDOW - timedelta(seconds=1)
    )
    assert inside.text == win_text(recorded)
    assert inside.until == anchor + WIN_WINDOW - timedelta(seconds=1) + WIN_LENGTH
    outside = await slot_at(win_rotation(recorded), anchor + WIN_WINDOW)
    assert outside.text.startswith("🎧")


async def test_most_recent_win_first_and_each_returns_only_after_the_gap():
    older = win(1, date(2026, 12, 3), "M Countdown", artist="Yeri")
    newer = win(2, date(2026, 12, 4), "Music Bank", artist="Wendy")
    # Seven-minute songs: a slot every 21-26 minutes, all on a Saturday with no show.
    statuses = await play(
        win_rotation(older, newer, duration=timedelta(minutes=7)),
        48,
        SATURDAY_NOON_KST,
    )
    starts = [SATURDAY_NOON_KST] + [status.until for status in statuses]
    shown = [
        (start, status.text)
        for start, status in zip(starts, statuses)
        if status.text.startswith("🏆")
    ]
    assert [text for _, text in shown[:2]] == [win_text(newer), win_text(older)]
    for text in {win_text(newer), win_text(older)}:
        times = [start for start, shown_text in shown if shown_text == text]
        assert len(times) >= 2
        assert all(b - a > WIN_GAP for a, b in zip(times, times[1:]))


async def test_show_lines_and_wins_alternate_when_both_are_due():
    first = win(1, date(2026, 12, 3), "M Countdown", artist="Yeri")
    second = win(2, date(2026, 12, 2), "Show Champion", artist="Joy")
    # Show line + three songs, or win + three songs, puts slots just over SHOW_GAP apart.
    statuses = await play(
        win_rotation(first, second, duration=timedelta(minutes=18, seconds=20)),
        16,
    )
    interludes = [
        status.text for status in statuses if not status.text.startswith("🎧")
    ]
    assert interludes == [SHOW_TEXT, win_text(first), SHOW_TEXT, win_text(second)]


@pytest.mark.parametrize("error", [WinsUnavailable(), RuntimeError("bug")])
async def test_wins_failure_keeps_the_playlist_and_warns_once(error):
    feed = SimpleNamespace(execute=AsyncMock(side_effect=error))
    logger = Mock()
    engine = rotation(song("Psycho"), song("Bad Boy"), wins=feed, logger=logger)
    statuses = await play(engine, 12, SATURDAY_NOON_KST)
    assert all(status.text.startswith("🎧") for status in statuses)
    assert feed.execute.await_count == 3
    logger.warning.assert_called_once()
    recorded = win(1, date(2026, 12, 4), "Music Bank")
    feed.execute.side_effect = None
    feed.execute.return_value = (recorded,)
    statuses = await play(engine, 4, statuses[-1].until)
    assert win_text(recorded) in [status.text for status in statuses]
    logger.warning.assert_called_once()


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
        "shows": [{"name": "Music Bank", "day": "Friday", "start": "17:05"}],
    }


async def test_catalogue_reads_shows_in_kst():
    assert parse_catalogue(catalogue_data()).shows == (MUSIC_BANK,)


@pytest.mark.parametrize(
    "changes",
    [
        {"day": "Fri"},
        {"start": "5:05"},
        {"start": "24:00"},
        # End times were dropped; an `end` key is refused like any unknown key.
        {"end": "18:30"},
        {"channel": "KBS"},
    ],
)
async def test_catalogue_refuses_bad_shows(changes):
    data = catalogue_data()
    data["shows"][0] |= changes
    with pytest.raises(CatalogueError):
        parse_catalogue(data)


async def test_catalogue_refuses_show_names_that_differ_only_in_case():
    data = catalogue_data()
    data["shows"].append(dict(data["shows"][0], name="MUSIC BANK", day="Monday"))
    with pytest.raises(CatalogueError):
        parse_catalogue(data)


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
    assert catalogue.songs and catalogue.shows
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


async def test_override_holds_until_it_expires_then_the_rotation_resumes():
    engine = show_rotation()
    await play(engine, 3)
    until = NOW + timedelta(hours=2)
    engine.override("Comeback today!", until)
    assert await engine.next(NOW) == Status("Comeback today!", until)
    assert await engine.next(until - timedelta(seconds=1)) == Status(
        "Comeback today!", until
    )
    # The slot that was due before the override comes next.
    assert (await engine.next(until)).text == SHOW_TEXT
    assert not engine.end_override(until)


async def test_ending_an_override_early_resumes_the_rotation_at_once():
    engine = show_rotation()
    engine.override("x" * 200, NOW + timedelta(hours=1))
    assert len((await engine.next(NOW)).text) == 128
    assert engine.end_override(NOW + timedelta(minutes=5))
    assert (await engine.next(NOW + timedelta(minutes=5))).text.startswith("🎧")


async def sent_texts(bot, count):
    for _ in range(100):
        if bot.change_presence.await_count >= count:
            break
        await asyncio.sleep(0)
    return [
        call.kwargs["activity"].state for call in bot.change_presence.await_args_list
    ]


async def test_task_shows_an_override_at_once_and_drops_it_when_ended():
    bot = presence_bot()
    task = StatusRotationTask(show_rotation(), bot, clock=lambda: NOW)
    await task.ready()
    assert (await sent_texts(bot, 1))[0].startswith("🎧")
    task.override("Back soon", timedelta(minutes=30))
    assert (await sent_texts(bot, 2))[1] == "Back soon"
    assert task.end_override()
    assert (await sent_texts(bot, 3))[2].startswith("🎧")
    await task.close()
