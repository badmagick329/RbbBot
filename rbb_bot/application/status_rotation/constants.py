"""Every tunable of the status rotation, kept together so pacing and weighting change in one place."""

from datetime import timedelta, timezone

# Music shows broadcast on Korean time, and Korea has no daylight saving.
KST = timezone(timedelta(hours=9), "KST")

# Discord truncates custom status text; cutting it ourselves keeps the ellipsis visible.
STATUS_MAX_LENGTH = 128

# Discord rate-limits presence updates, so no status stays up for less than this.
MIN_SPACING = timedelta(minutes=1)

# Song weight = popularity x favourite boost x member-solo factor x catalogue bias.
# Popularity is sqrt(streams) relative to the most-streamed song, so hits lead without
# drowning out the rest; the floor also stands in for songs with no stream count.
POPULARITY_FLOOR = 0.15
FAVOURITE_BOOST = 2.0
MEMBER_SOLO_FACTOR = 0.4
