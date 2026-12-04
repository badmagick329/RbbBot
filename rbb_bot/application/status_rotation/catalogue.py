from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import sqrt

from rbb_bot.application.status_rotation.constants import (
    KST,
    FAVOURITE_BOOST,
    MEMBER_SOLO_FACTOR,
    POPULARITY_FLOOR,
)


@dataclass(frozen=True)
class Song:
    title: str
    artist: str
    duration: timedelta
    streams: int | None = None
    member_solo: bool = False
    favourite: bool = False
    bias: float = 1.0


@dataclass(frozen=True)
class Show:
    """A weekly music show; weekday (Monday 0) and broadcast start are KST.

    Only the start is kept: broadcasters publish start times, and an end time would be
    an estimate the rotation cannot trust.
    """

    name: str
    weekday: int
    start: time

    def starts_on(self, day: date) -> datetime:
        return datetime.combine(day, self.start, KST)


@dataclass(frozen=True)
class Catalogue:
    """The owner-edited songs and show schedule the rotation draws from, already validated."""

    songs: tuple[Song, ...]
    shows: tuple[Show, ...] = ()


def song_weights(songs: tuple[Song, ...]) -> tuple[float, ...]:
    """Weigh each song against the whole catalogue.

    Popularity is relative to the catalogue's most-streamed song, so refreshing every
    stream count at once keeps the balance; a missing count takes the floor rather than
    zero because unstreamed favourites and B-sides should still come up.
    """
    top = max((sqrt(song.streams) for song in songs if song.streams), default=0.0)

    def weight(song: Song) -> float:
        popularity = sqrt(song.streams) / top if song.streams and top else 0.0
        return (
            max(popularity, POPULARITY_FLOOR)
            * (FAVOURITE_BOOST if song.favourite else 1.0)
            * (MEMBER_SOLO_FACTOR if song.member_solo else 1.0)
            * song.bias
        )

    return tuple(weight(song) for song in songs)
