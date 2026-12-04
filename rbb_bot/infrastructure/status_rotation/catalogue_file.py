import math
import re
import tomllib
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from rbb_bot.application.status_rotation.catalogue import Catalogue, Song

CATALOGUE_PATH = Path(__file__).resolve().parents[2] / "data" / "status_rotation.toml"

_DURATION = re.compile(r"(\d+):([0-5]\d)")
_SNAPSHOT_SOURCES = ("streams_source", "durations_source", "schedule_source")
_SNAPSHOT_DATES = ("streams_date", "schedule_checked")


class CatalogueError(ValueError):
    pass


def load_catalogue(path: Path = CATALOGUE_PATH) -> Catalogue:
    """Read the owner-edited catalogue, refusing anything the rotation cannot trust.

    The file is hand-edited, so typos in field names fail loudly instead of silently
    dropping a boost; startup stops on a bad file, and CI loads the shipped one.
    """
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except tomllib.TOMLDecodeError as error:
        raise CatalogueError(f"{path.name}: {error}") from error
    return parse_catalogue(data)


def parse_catalogue(data: dict[str, Any]) -> Catalogue:
    _check_keys(data, "catalogue", {"snapshot", "songs"}, {"shows"})
    _check_snapshot(data["snapshot"])
    songs = data["songs"]
    if not isinstance(songs, list) or not songs:
        raise CatalogueError("catalogue needs at least one [[songs]] entry")
    parsed = tuple(_song(entry, f"songs[{index}]") for index, entry in enumerate(songs))
    seen = set()
    for song in parsed:
        key = (song.title.casefold(), song.artist.casefold())
        if key in seen:
            raise CatalogueError(f"song {song.title} by {song.artist} is listed twice")
        seen.add(key)
    if not any(song.bias > 0 for song in parsed):
        raise CatalogueError("every song has bias 0, so nothing can play")
    return Catalogue(parsed)


def _check_keys(table, where, required, optional=frozenset(), extra_allowed=False):
    if not isinstance(table, dict):
        raise CatalogueError(f"{where} must be a table")
    missing = required - table.keys()
    if missing:
        raise CatalogueError(f"{where} is missing {', '.join(sorted(missing))}")
    unknown = table.keys() - required - optional
    if unknown and not extra_allowed:
        raise CatalogueError(f"{where} has unknown {', '.join(sorted(unknown))}")


def _check_snapshot(snapshot):
    # Provenance only: the rotation never reads it, but the owner relies on it to
    # know when stream counts and show times were last refreshed.
    _check_keys(
        snapshot,
        "snapshot",
        set(_SNAPSHOT_SOURCES + _SNAPSHOT_DATES),
        extra_allowed=True,
    )
    for key in _SNAPSHOT_SOURCES:
        value = snapshot[key]
        if isinstance(value, list):
            if not value or not all(_is_text(item) for item in value):
                raise CatalogueError(f"snapshot.{key} must list non-empty strings")
        elif not _is_text(value):
            raise CatalogueError(f"snapshot.{key} must be a string or list of strings")
    for key in _SNAPSHOT_DATES:
        if not isinstance(snapshot[key], date):
            raise CatalogueError(f"snapshot.{key} must be a date such as 2026-12-04")


def _song(entry, where) -> Song:
    _check_keys(
        entry,
        where,
        {"title", "artist", "duration"},
        {"streams", "member_solo", "favourite_source", "bias"},
    )
    title = _text(entry, "title", where)
    where = f"{where} ({title})"
    match = isinstance(entry["duration"], str) and _DURATION.fullmatch(
        entry["duration"]
    )
    if not match:
        raise CatalogueError(f"{where}: duration must be m:ss")
    duration = timedelta(minutes=int(match[1]), seconds=int(match[2]))
    if not duration:
        raise CatalogueError(f"{where}: duration must be longer than 0:00")
    streams = entry.get("streams")
    if streams is not None and (_is_bool(streams) or not isinstance(streams, int)):
        raise CatalogueError(f"{where}: streams must be a whole number")
    if streams is not None and streams < 0:
        raise CatalogueError(f"{where}: streams cannot be negative")
    member_solo = entry.get("member_solo", False)
    if not _is_bool(member_solo):
        raise CatalogueError(f"{where}: member_solo must be true or false")
    if "favourite_source" in entry:
        _text(entry, "favourite_source", where)
    bias = entry.get("bias", 1.0)
    if (
        _is_bool(bias)
        or not isinstance(bias, (int, float))
        or not math.isfinite(bias)
        or bias < 0
    ):
        raise CatalogueError(f"{where}: bias must be a number of 0 or more")
    return Song(
        title=title,
        artist=_text(entry, "artist", where),
        duration=duration,
        streams=streams,
        member_solo=member_solo,
        favourite="favourite_source" in entry,
        bias=float(bias),
    )


def _text(table, key, where) -> str:
    if not _is_text(table[key]):
        raise CatalogueError(f"{where}: {key} must be non-empty text")
    return table[key].strip()


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_bool(value) -> bool:
    return isinstance(value, bool)
