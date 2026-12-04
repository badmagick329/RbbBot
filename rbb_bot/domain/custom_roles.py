import re
from collections.abc import Mapping
from dataclasses import dataclass

# Discord rejects role names longer than this.
ROLE_NAME_LIMIT = 100
# Upper bound administrators may set for custom roles per member.
MAX_ROLES_LIMIT = 5

_HEX_COLOUR = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


def parse_colour(text: str, named: Mapping[str, str]) -> int | None:
    """Read a member's colour as `#rgb`, `#rrggbb` or a name from `named` (name to `#rrggbb`).

    Short hex expands as CSS does (`#abc` is `#aabbcc`), since that is what members
    who type it expect. Names match case-insensitively. None means the text is no colour.
    """
    text = text.strip()
    match = _HEX_COLOUR.fullmatch(text)
    if match:
        digits = match.group(1)
        if len(digits) == 3:
            digits = "".join(digit * 2 for digit in digits)
        return int(digits, 16)
    wanted = text.lower()
    for name, hex_code in named.items():
        if name.lower() == wanted:
            return int(hex_code[1:], 16)
    return None


@dataclass(frozen=True)
class RoleOwnership:
    role_id: int
    owner_id: int

    def permits_deletion(self, holder_ids, *, managed=False, default=False):
        """Ownership permits deletion only while the role has no other holders."""
        return (
            not managed
            and not default
            and all(holder_id == self.owner_id for holder_id in holder_ids)
        )
