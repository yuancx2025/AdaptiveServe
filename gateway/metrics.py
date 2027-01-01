"""What the gateway tells Prometheus: GET /metrics
(docs/decisions/0010-metrics.md).

The registry and the router already know the state of every worker, so that
part is read when Prometheus asks, from the same snapshot /debug/workers shows.
Only what neither of them knows is kept here: how each request ended, how long
its first byte took, and which requests are still open.

The hooks run on the event loop inside every request, stream_end in the proxy's
finally block, where an exception would lose the request's log line. They only
count: they never await and never raise. render() changes nothing, so any
number of scrapers see the same values.

No label holds anything a client chose, such as a path or a request ID, because
every new value would be a new time series.
"""

from __future__ import annotations

import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from gateway.proxy import Hooks, Outcome, RequestState, StaticPicker
from gateway.registry import Health
from gateway.router import NEEDS_INDEX, Reason, Router

# A first byte later than this misses the objective. It must be a bucket bound,
# so that the share within it is counted and not interpolated.
TTFB_SLO = 1.0
TTFB_BUCKETS = (
    0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, TTFB_SLO, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0, 20.0, 60.0,
)  # fmt: skip

_ENDPOINTS = {"/v1/completions": "completions", "/v1/chat/completions": "chat"}
OTHER = "other"  # every other path, so that a client cannot invent label values
NO_REASON = "none"  # the policy does not say why it chose a worker

Sample = tuple[str, float]  # what follows the metric's name on the line, and the value
Family = tuple[str, str, str, Iterable[Sample]]  # name, type, help, samples


class Histogram:
    """Counts per bucket, not yet cumulative; the last one is everything above the largest bound."""

    __slots__ = ("counts", "sum")

    def __init__(self) -> None:
        self.counts = [0] * (len(TTFB_BUCKETS) + 1)
        self.sum = 0.0

    def observe(self, seconds: float) -> None:
        self.counts[bisect_left(TTFB_BUCKETS, seconds)] += 1
        self.sum += seconds

    def samples(self, labels: str) -> Iterator[Sample]:
        total = 0
        for bound, n in zip((*TTFB_BUCKETS, "+Inf"), self.counts, strict=True):
            total += n
            yield f'_bucket{{{labels},le="{bound}"}}', total
        yield f"_sum{{{labels}}}", self.sum
        yield f"_count{{{labels}}}", total


class Metrics:
    """Every series exists from the start, at 0: rate() cannot see the first
    event of a series that was not there before it."""

    def __init__(self, picker: Router | StaticPicker) -> None:
        if isinstance(picker, Router):
            self._router, self._policy, self._limit = picker, picker.name, picker.max_in_flight
            self._worker_ids = [s.worker.id for s in picker.registry.states]
        else:
            self._router, self._policy, self._limit = None, "static", 0
            self._worker_ids = [picker.worker.id]
        # The policies that read the prefix index always give a reason, the
        # others never do. A spill or a retry can happen under every policy.
        if self._router is None:
            self._reasons, first_byte_reasons = [], [NO_REASON]
        elif self._policy in NEEDS_INDEX:
            self._reasons = first_byte_reasons = [str(r) for r in Reason]
        else:
            self._reasons = [str(Reason.SPILL), str(Reason.RETRY)]
            first_byte_reasons = [NO_REASON, *self._reasons]
        self._requests = Counter({(e, str(o)): 0 for e in (*_ENDPOINTS.values(), OTHER) for o in Outcome})
        self._streams_cut = Counter({str(o): 0 for o in Outcome})
        self._ttfb = defaultdict(Histogram, {(w, r): Histogram() for w in self._worker_ids for r in first_byte_reasons})
        self._unreadable_prompts = 0
        self._retries = Counter(dict.fromkeys(self._worker_ids, 0))  # by the worker that failed
        # Requests that have a worker and have not ended. By identity: a client
        # may send the same request ID twice.
        self._open: dict[int, RequestState] = {}
        self._started_at = time.time()

    def hooks(self) -> Hooks:
        return Hooks(worker_picked=self._picked, stream_end=self._ended)

    def _picked(self, rs: RequestState) -> None:
        self._open[id(rs)] = rs
        if rs.first_worker is not None:
            self._retries[rs.first_worker.id] += 1
            return  # its prompt was counted at the first attempt
        if rs.selection is not None and rs.selection.prompt_bytes == 0 and rs.path in _ENDPOINTS:
            self._unreadable_prompts += 1

    def _ended(self, rs: RequestState) -> None:
        self._open.pop(id(rs), None)
        endpoint = _ENDPOINTS.get(rs.path, OTHER)
        outcome = str(rs.outcome or "unset")
        self._requests[endpoint, outcome] += 1
        if rs.truncated:
            self._streams_cut[outcome] += 1
        # Only complete answers: then the histogram's count equals the number of
        # ok requests, and "in time", "late" and the other outcomes add up.
        if rs.outcome is Outcome.OK and endpoint != OTHER and rs.selection is not None:
            first_byte = rs.first_byte_at if rs.first_byte_at is not None else time.monotonic()
            reason = str(rs.selection.route_reason or NO_REASON)
            self._ttfb[rs.selection.worker.id, reason].observe(first_byte - rs.start)

    def render(self) -> bytes:
        """The Prometheus text format, version 0.0.4."""
        out: list[str] = []
        for name, kind, about, samples in self._families():
            out += (f"# HELP {name} {about}", f"# TYPE {name} {kind}")
            out += [f"{name}{labels} {value}" for labels, value in samples]
        return ("\n".join(out) + "\n").encode()

    def _families(self) -> Iterator[Family]:
        yield (
            "adaptiveserve_requests_total",
            "counter",
            "Client requests that ended, by how. A request counts once, however many workers it tried.",
            [(_braces(endpoint=e, outcome=o), n) for (e, o), n in self._requests.items()],
        )
        yield (
            "adaptiveserve_streams_cut_total",
            "counter",
            "Responses that stopped after the status line was sent, by outcome.",
            [(_braces(outcome=o), n) for o, n in self._streams_cut.items()],
        )
        yield (
            "adaptiveserve_ttfb_seconds",
            "histogram",
            "Arrival to first body byte of completions and chat requests that ended ok, observed when they end."
            " Without stream=true that is the whole answer.",
            [s for (w, r), h in self._ttfb.items() for s in h.samples(_labels(worker=w, reason=r))],
        )
        yield (
            "adaptiveserve_worker_overdue_requests",
            "gauge",
            f"Requests at the worker now that arrived over {TTFB_SLO:g} s ago and have no first byte yet.",
            [(_braces(worker=w), n) for w, n in self._overdue().items()],
        )
        if self._router is not None:
            yield from self._routed_families(self._router)
        yield (
            "adaptiveserve_info",
            "gauge",
            "Always 1. The labels are the routing policy and the limit per worker (--max-in-flight).",
            [(_braces(policy=self._policy, max_in_flight=str(self._limit or "none")), 1)],
        )
        yield (
            "process_cpu_seconds_total",
            "counter",
            "User and system CPU time of the gateway process.",
            [("", time.process_time())],
        )
        yield (
            "process_start_time_seconds",
            "gauge",
            "When the gateway started, in Unix seconds.",
            [("", self._started_at)],
        )

    def _overdue(self) -> dict[str, int]:
        now = time.monotonic()
        overdue = dict.fromkeys(self._worker_ids, 0)
        for rs in self._open.values():
            # slot_held: the worker is not done with it, so this is never more than in_flight.
            if rs.worker is not None and rs.slot_held and rs.first_byte_at is None and now - rs.start > TTFB_SLO:
                overdue[rs.worker.id] += 1
        return overdue

    def _routed_families(self, router: Router) -> Iterator[Family]:
        """What the router and the registry know, read from what /debug/workers shows."""
        workers = router.snapshot()["workers"]

        def each(value: Callable[[dict[str, Any]], float]) -> list[Sample]:
            return [(_braces(worker=w["id"]), value(w)) for w in workers]

        no_outcomes = {str(o): 0 for o in Outcome}
        yield (
            "adaptiveserve_attempts_total",
            "counter",
            "Requests sent to a worker that ended, by how.",
            [
                (_braces(worker=w["id"], outcome=o), n)
                for w in workers
                for o, n in {**no_outcomes, **w["outcomes"]}.items()
            ],
        )
        yield (
            "adaptiveserve_worker_up",
            "gauge",
            "1 if the worker passes its health checks and gets requests.",
            each(lambda w: int(w["health"] == Health.UP)),
        )
        yield (
            "adaptiveserve_worker_transitions_total",
            "counter",
            "Health changes, the first one at startup included.",
            each(lambda w: w["transitions"]),
        )
        yield (
            "adaptiveserve_worker_in_flight",
            "gauge",
            "Requests sent to the worker and not finished. Some may be waiting in its queue.",
            each(lambda w: w["in_flight"]),
        )
        yield (
            "adaptiveserve_worker_limit",
            "gauge",
            "Most requests the worker may hold (--max-in-flight). 0: no limit.",
            each(lambda w: self._limit),
        )
        yield (
            "adaptiveserve_retries_total",
            "counter",
            "Requests sent to a second worker, by the first one, which failed.",
            [(_braces(first_worker=w), n) for w, n in self._retries.items()],
        )
        yield (
            "adaptiveserve_worker_reserved_tokens",
            "gauge",
            "Estimated work of the requests in flight.",
            [
                (_braces(worker=w["id"], kind=kind), w[f"reserved_{kind}_tokens"])
                for w in workers
                for kind in ("prefill", "decode")
            ],
        )
        yield (
            "adaptiveserve_ledger_corrections_total",
            "counter",
            "Reservations released wrongly and repaired. Anything but 0 is a bug.",
            [("", router.registry.ledger_corrections)],
        )
        yield (
            "adaptiveserve_unreadable_prompts_total",
            "counter",
            "Completions and chat requests whose prompt the prefix index cannot read. Stays 0 without an index.",
            [("", self._unreadable_prompts)],
        )
        if router.index is None:
            return
        yield (
            "adaptiveserve_prompt_bytes_total",
            "counter",
            "Prompt bytes sent to the worker, as far as the prefix index can read them.",
            each(lambda w: w["prefix"]["prompt_bytes"]),
        )
        yield (
            "adaptiveserve_matched_bytes_total",
            "counter",
            "The part of adaptiveserve_prompt_bytes_total that the prefix index expected to be cached there.",
            each(lambda w: w["prefix"]["matched_bytes"]),
        )
        no_reasons = dict.fromkeys(self._reasons, 0)
        reasons = [
            (_braces(worker=w["id"], reason=r), n)
            for w in workers
            for r, n in {**no_reasons, **w["prefix"]["reasons"]}.items()
        ]
        if reasons:
            yield (
                "adaptiveserve_route_reasons_total",
                "counter",
                "Requests sent to the worker, by why the policy chose it.",
                reasons,
            )


def _labels(**labels: str) -> str:
    """Label pairs without the braces. Values are escaped: a worker ID may hold quotes and backslashes."""
    pairs = []
    for name, value in labels.items():
        value = value.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")
        pairs.append(f'{name}="{value}"')
    return ",".join(pairs)


def _braces(**labels: str) -> str:
    return f"{{{_labels(**labels)}}}"
