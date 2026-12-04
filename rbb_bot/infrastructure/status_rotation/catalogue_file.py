import math
import re
import tomllib
from datetime import date, time, timedelta
from pathlib import Path
from typing import Any

from rbb_bot.application.status_rotation.catalogue import Catalogue, Show, Song

CATALOGUE_PATH = Path(__file__).resolve().parents[2] / "data" / "status_rotation.toml"

_DURATION = re.compile(r"(\d+):([0-5]\d)")
_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
# Spelled out rather than taken from `calendar`, whose names follow the process locale.
_WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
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
    shows = data.get("shows", [])
    if not isinstance(shows, list):
        raise CatalogueError("shows must be a list of [[shows]] tables")
    parsed_shows = tuple(
        _show(entry, f"shows[{index}]") for index, entry in enumerate(shows)
    )
    # Wins name their show, matched case-insensitively, so names must stay distinct.
    names = [show.name.casefold() for show in parsed_shows]
    if len(names) != len(set(names)):
        raise CatalogueError("a show is listed twice")
    return Catalogue(parsed, parsed_shows)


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


def _show(entry, where) -> Show:
    _check_keys(entry, where, {"name", "day", "start", "end"})
    name = _text(entry, "name", where)
    where = f"{where} ({name})"
    day = entry["day"]
    if not isinstance(day, str) or day.strip().capitalize() not in _WEEKDAYS:
        raise CatalogueError(f"{where}: day must be an English weekday")
    start, end = (_clock(entry, key, where) for key in ("start", "end"))
    if start >= end:
        raise CatalogueError(f"{where}: start must be before end on the same day")
    return Show(name, _WEEKDAYS.index(day.strip().capitalize()), start, end)


def _clock(table, key, where) -> time:
    match = isinstance(table[key], str) and _CLOCK.fullmatch(table[key])
    if not match:
        raise CatalogueError(f"{where}: {key} must be HH:MM in KST")
    return time(int(match[1]), int(match[2]))


def _text(table, key, where) -> str:
    if not _is_text(table[key]):
        raise CatalogueError(f"{where}: {key} must be non-empty text")
    return table[key].strip()


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_bool(value) -> bool:
    return isinstance(value, bool)
