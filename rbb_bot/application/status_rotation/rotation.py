import random
from dataclasses import dataclass
from datetime import datetime

from rbb_bot.application.status_rotation.catalogue import (
    Catalogue,
    Show,
    Song,
    song_weights,
)
from rbb_bot.application.status_rotation.constants import (
    KST,
    MIN_SPACING,
    SHOW_GAP,
    SHOW_LENGTH,
    SONGS_PER_SLOT,
    STATUS_MAX_LENGTH,
)


@dataclass(frozen=True)
class Status:
    """Text to show and the moment the rotation wants to move on."""

    text: str
    until: datetime


def fit_status(text: str) -> str:
    if len(text) <= STATUS_MAX_LENGTH:
        return text
    return text[: STATUS_MAX_LENGTH - 1] + "…"


class StatusRotation:
    """Decide what the bot's custom status says next.

    A pure state machine: the caller supplies the time and owns Discord, so tests can
    walk a whole day of rotation without sleeping. State lives only in memory; after a
    restart the playlist starts fresh and every interlude is due again.
    """

    def __init__(self, catalogue: Catalogue, *, rng: random.Random | None = None):
        self.rng = rng or random.Random()
        self._songs = catalogue.songs
        self._weights = song_weights(catalogue.songs)
        self._shows = sorted(catalogue.shows, key=lambda show: show.start)
        self._last_song: Song | None = None
        self._songs_since_slot = 0
        self._show_shown: dict[Show, datetime] = {}

    async def next(self, now: datetime) -> Status:
        if self._songs_since_slot >= SONGS_PER_SLOT:
            self._songs_since_slot = 0
            interlude = await self._interlude(now)
            if interlude is not None:
                return interlude
        self._songs_since_slot += 1
        song = self._pick_song()
        return _status(
            f"🎧 Listening to {song.title} — {song.artist}", now, now + song.duration
        )

    async def _interlude(self, now: datetime) -> Status | None:
        return self._show_line(now)

    def _show_line(self, now: datetime) -> Status | None:
        today = now.astimezone(KST).date()
        for show in self._shows:
            end = show.ends_on(today)
            last = self._show_shown.get(show)
            if (
                show.weekday == today.weekday()
                and now < end
                and (last is None or now - last > SHOW_GAP)
            ):
                self._show_shown[show] = now
                return _status(
                    f"📺 {show.name} today at {show.start:%H:%M} KST",
                    now,
                    min(now + SHOW_LENGTH, end),
                )
        return None

    def _pick_song(self) -> Song:
        # Zero-bias songs are switched off; repeating is allowed only when nothing else can play.
        playable = [
            (song, weight)
            for song, weight in zip(self._songs, self._weights)
            if weight > 0
        ]
        fresh = [pair for pair in playable if pair[0] is not self._last_song]
        songs, weights = zip(*(fresh or playable))
        self._last_song = self.rng.choices(songs, weights)[0]
        return self._last_song


def _status(text: str, now: datetime, until: datetime) -> Status:
    # Discord rate-limits presence updates; a status cut short still stays up this long.
    return Status(fit_status(text), max(until, now + MIN_SPACING))
