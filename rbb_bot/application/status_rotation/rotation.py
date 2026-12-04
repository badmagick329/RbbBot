import logging
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, Protocol

from rbb_bot.application.wins.latest import RecordedWin, WinsUnavailable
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
    WIN_GAP,
    WIN_LENGTH,
    WIN_WINDOW,
)


class WinsFeed(Protocol):
    """Recent recorded wins; `LatestWins` fits, and its cache bounds the calls."""

    async def execute(self) -> tuple[RecordedWin, ...]: ...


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

    def __init__(
        self,
        catalogue: Catalogue,
        *,
        wins: WinsFeed | None = None,
        rng: random.Random | None = None,
        logger: logging.Logger | None = None,
    ):
        self.wins = wins
        self.rng = rng or random.Random()
        self.logger = logger or logging.getLogger(__name__)
        self._songs = catalogue.songs
        self._weights = song_weights(catalogue.songs)
        self._shows = sorted(catalogue.shows, key=lambda show: show.start)
        self._shows_by_name = {show.name.casefold(): show for show in catalogue.shows}
        self._last_song: Song | None = None
        self._songs_since_slot = 0
        self._last_interlude: Literal["show", "win"] | None = None
        self._show_shown: dict[Show, datetime] = {}
        self._win_shown: dict[int, datetime] = {}
        self._wins_failing = False
        self._override: Status | None = None

    def override(self, text: str, until: datetime) -> Status:
        """Hold the owner's text until it expires; the rotation then picks up where it was."""
        self._override = Status(fit_status(text), until)
        return self._override

    def end_override(self, now: datetime) -> bool:
        active = self._override is not None and now < self._override.until
        self._override = None
        return active

    async def next(self, now: datetime) -> Status:
        if self._override is not None:
            if now < self._override.until:
                return self._override
            self._override = None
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
        show = self._due_show(now)
        win = await self._due_win(now)
        # Alternate when both are due, so neither kind crowds out the other.
        if show is not None and (win is None or self._last_interlude != "show"):
            self._last_interlude = "show"
            self._show_shown[show] = now
            return _status(
                f"📺 {show.name} today at {show.start:%H:%M} KST",
                now,
                min(now + SHOW_LENGTH, show.starts_on(now.astimezone(KST).date())),
            )
        if win is not None:
            self._last_interlude = "win"
            self._win_shown[win.id] = now
            return _status(
                f"🏆 {win.artist} won {win.show} with {win.song}",
                now,
                now + WIN_LENGTH,
            )
        return None

    def _due_show(self, now: datetime) -> Show | None:
        today = now.astimezone(KST).date()
        for show in self._shows:
            last = self._show_shown.get(show)
            if (
                show.weekday == today.weekday()
                and now < show.starts_on(today)
                and (last is None or now - last > SHOW_GAP)
            ):
                return show
        return None

    async def _due_win(self, now: datetime) -> RecordedWin | None:
        if self.wins is None:
            return None
        try:
            wins = await self.wins.execute()
        except Exception as error:
            # One warning per outage; the 60-second wins cache bounds the retries.
            if not self._wins_failing:
                self.logger.warning(
                    "Status rotation skips wins until the wins API recovers",
                    exc_info=not isinstance(error, WinsUnavailable),
                )
            self._wins_failing = True
            return None
        if self._wins_failing:
            self.logger.info("Status rotation shows wins again")
            self._wins_failing = False
        due = [
            (self._win_anchor(win), win)
            for win in wins
            if win.id not in self._win_shown or now - self._win_shown[win.id] > WIN_GAP
        ]
        due = [(anchor, win) for anchor, win in due if now < anchor + WIN_WINDOW]
        return max(due, key=lambda pair: pair[0], default=(None, None))[1]

    def _win_anchor(self, win: RecordedWin) -> datetime:
        """Place a win, which carries only a KST date, at the start of its broadcast.

        The start is the only published time; the win is decided during the broadcast,
        so its window opens a little early rather than at a guessed end. A show missing
        from the schedule is anchored at the end of that KST day, so its window never
        opens before the win could have happened.
        """
        show = self._shows_by_name.get(win.show.casefold())
        if show is not None:
            return show.starts_on(win.date)
        return datetime.combine(win.date + timedelta(days=1), time(), KST)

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
