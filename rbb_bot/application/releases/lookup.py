import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Awaitable, Callable

import pendulum

from rbb_bot.application.releases.contracts import (
    ReleaseCatalogue,
    ReleaseFilter,
    ReleaseListing,
)

# `comebacks` without a start date shows releases from this many days ago onwards,
# so a release from the last couple of days still shows up.
RECENT_DAYS = 2

# Longest `comebacks` keeps the requester waiting for a running release refresh.
REFRESH_WAIT_SECONDS = 5


class WaitForRefresh:
    """Hold a release lookup back while a refresh rewrites the stored releases.

    A refresh replaces the release list in place, so a lookup during it can read a
    half-refreshed list. The wait is capped so a stuck refresh never blocks the
    requester: after the cap the lookup answers from whatever is stored.
    """

    def __init__(
        self,
        refreshing: Callable[[], bool],
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        timeout: float = REFRESH_WAIT_SECONDS,
        poll: float = 1,
    ):
        self.refreshing = refreshing
        self.sleep = sleep
        self.timeout = timeout
        self.poll = poll

    async def execute(self) -> bool:
        """Return False when the refresh was still running at the cap."""
        waited = 0.0
        while self.refreshing():
            if waited >= self.timeout:
                return False
            await self.sleep(self.poll)
            waited += self.poll
        return True


class SearchTermMissing(Exception):
    """`videos` was asked to search with neither an artist nor a release name."""


class FindVideos:
    """List every stored MV link of the matching releases, newest release first."""

    def __init__(self, catalogue: ReleaseCatalogue):
        self.catalogue = catalogue

    async def execute(
        self, artist: str | None, title: str | None
    ) -> tuple[tuple[str, ReleaseListing], ...]:
        if artist is None and title is None:
            raise SearchTermMissing
        releases = await self.catalogue.search(
            ReleaseFilter(artist=artist, title=title), newest_first=True
        )
        return tuple((url, release) for release in releases for url in release.urls)


@dataclass(frozen=True)
class UpcomingReleases:
    """`showing_older` marks the fallback to releases before today, newest first."""

    releases: tuple[ReleaseListing, ...]
    showing_older: bool


class ListReleases:
    """Show releases from a start date onwards, falling back to older ones when none match.

    The fallback only applies when the requester gave no start date. A start date the
    command could not parse still counts as given: the window then starts at the default,
    but no fallback follows, as the command always behaved.
    """

    def __init__(
        self,
        catalogue: ReleaseCatalogue,
        today: Callable[[], date] = lambda: pendulum.today().date(),
    ):
        self.catalogue = catalogue
        self.today = today

    async def execute(
        self,
        criteria: ReleaseFilter,
        start: date | None = None,
        start_requested: bool = False,
    ) -> UpcomingReleases:
        if start is None:
            start = self.today() - timedelta(days=RECENT_DAYS)
        releases = await self.catalogue.search(
            criteria, on_or_after=start, newest_first=False
        )
        if releases or start_requested:
            return UpcomingReleases(releases, showing_older=False)
        older = await self.catalogue.search(
            criteria, before=self.today(), newest_first=True
        )
        return UpcomingReleases(older, showing_older=True)
