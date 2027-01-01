"""How many requests a worker may hold, and what happens to one that does not fit.

A replica runs a fixed number of requests at a time (vLLM's --max-num-seqs) and
queues the rest. Above its capacity that queue only grows, until every request
misses its latency target although the GPU is fully busy. A limit on the
requests in flight keeps the queue short, and what does not fit is told so at
once (docs/decisions/0009-admission-control.md).

The gateway has no queue of its own on purpose: whichever worker frees a slot
first would take the next request, wherever its prefix is cached.
"""

from __future__ import annotations

from collections.abc import Sequence


def admit(chosen: int, in_flight: Sequence[int], limit: int) -> int | None:
    """The worker that takes a request, or None if it must be rejected.

    `chosen` is the policy's choice, as a position in `in_flight`, which holds
    every candidate's requests in flight. A chosen worker that is full is
    replaced by the least busy one, but only if that one is under half the
    limit. It would have to compute a prefix that the full one has cached,
    which pays while it is quiet and makes things worse when it is busy too.
    Never moving a request would be wrong as well: with one prefix shared by
    all traffic, one worker would reject while the other is idle."""
    if in_flight[chosen] < limit:
        return chosen
    idlest = min(range(len(in_flight)), key=in_flight.__getitem__)
    return idlest if 2 * in_flight[idlest] < limit else None
