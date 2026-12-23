"""Request types shared by the Block 9 routes."""

from typing import Annotated

from pydantic import AfterValidator, StringConstraints

REASON_MAX_LENGTH = 1000


def _without_control_bytes(value: str) -> str:
    """A NUL byte cannot be stored in PostgreSQL text: refuse it as a 422, never a 500."""
    if "\x00" in value:
        raise ValueError("Control bytes are not allowed")
    return value


# A reason or note: trimmed, 1 to 1000 characters, no NUL byte.
Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=REASON_MAX_LENGTH),
    AfterValidator(_without_control_bytes),
]

# Names and descriptions typed by administrators: trimmed, bounded, no NUL byte.
ShortText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
    AfterValidator(_without_control_bytes),
]
