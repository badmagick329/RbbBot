"""Every tunable of the status rotation, kept together so pacing and weighting change in one place."""

from datetime import timedelta, timezone

# Music shows broadcast on Korean time, and Korea has no daylight saving.
KST = timezone(timedelta(hours=9), "KST")

# Discord truncates custom status text; cutting it ourselves keeps the ellipsis visible.
STATUS_MAX_LENGTH = 128

# Discord rate-limits presence updates, so no status stays up for less than this.
MIN_SPACING = timedelta(minutes=1)

# After this many songs comes an interlude slot; a slot with nothing due is skipped.
SONGS_PER_SLOT = 3

# A music-show line is due on its KST broadcast day until the broadcast starts, at most
# once per gap, and is cut short when the broadcast starts while it is up. Start times
# are the only times broadcasters publish.
SHOW_GAP = timedelta(hours=1)
SHOW_LENGTH = timedelta(minutes=6)

# A recorded win is due for this long after its broadcast started, at most once per gap.
WIN_WINDOW = timedelta(hours=48)
WIN_GAP = timedelta(hours=3)
WIN_LENGTH = timedelta(minutes=5)

# Song weight =popularity x favourite boost x member-solo factor x catalogue bias.
# Popularity is sqrt(streams) relative to the most-streamed song, so hits lead without
# drowning out the rest; the floor also stands in for songs with no stream count.
POPULARITY_FLOOR = 0.15
FAVOURITE_BOOST = 2.0
MEMBER_SOLO_FACTOR = 0.4
