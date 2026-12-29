from __future__ import annotations

import pytest

from gateway.admission import admit


@pytest.mark.parametrize(
    ("chosen", "in_flight", "limit", "want"),
    [
        # The policy's choice has room, however busy the others are.
        (0, [0, 0], 18, 0),
        (0, [17, 0], 18, 0),
        (1, [18, 17], 18, 1),
        # It is full: only a worker under half the limit takes over.
        (0, [18, 8], 18, 1),
        (0, [18, 9], 18, None),
        (0, [18, 17], 18, None),
        (0, [18, 18], 18, None),
        (0, [19, 0], 18, 1),  # over the limit, which cannot happen but must not matter
        # An odd limit: half of 5 is 2.5.
        (0, [5, 2], 5, 1),
        (0, [5, 3], 5, None),
        # A limit of 1: only an idle worker is under half of it.
        (0, [1, 0], 1, 1),
        (0, [1, 1], 1, None),
        # The least busy of several, and the first of equals (the candidates are rotated).
        (0, [4, 3, 1], 4, 2),
        (2, [1, 1, 4], 4, 0),
        # Nobody else to ask.
        (0, [4], 4, None),
    ],
)
def test_admit(chosen: int, in_flight: list[int], limit: int, want: int | None) -> None:
    assert admit(chosen, in_flight, limit) == want
