# 0009: A limit on the requests in flight

Status: accepted (Dec 29, 2026), and measured on two GPUs the same day
([Report 05](../reports/05-admission-control.md)). (0008 is used by the open PR 19.)

## Context

A replica serves requests at a fixed rate. When they arrive faster, vLLM queues them
without bound. In Week 4's pilot on P2, 20 requests/s offered gave 15 served and a
goodput of 0: the GPUs were fully busy, and every request waited over a second for its
first token. No routing policy can help, because both replicas are full. P4 was in that
state for about two thirds of Week 4's main runs, under every policy.

## Decision

**A limit per worker.** With `--max-in-flight N`, no worker ever holds more than N of the
gateway's requests. It is off by default, so earlier results stay reproducible. The policy
chooses among all workers that are up, as before, and then (`gateway/admission.py`):

```text
the chosen worker is under the limit             →  it takes the request
else the least busy one is under half the limit  →  that one takes it, reason "spill"
else                                             →  429, nothing is reserved
```

The check and the reservation are one step without an `await`, inside `pick()`. If every
worker is full, `pick()` says so before it reads the prompt.

**`429` with `Retry-After: 1`.** "Slow down" is something else than `503`, "nothing is up".
A slot frees every 0.1–0.4 s per replica, so a second is enough unless the overload lasts.
The outcome is `rejected`, logged at INFO because it is expected under load. `/readyz`
stays `200`: a gateway that is busy must not be taken away.

**A retry obeys the limit.** If the only other worker is full, the client gets the `429`.

**18 for our replicas.** vLLM runs 16 at a time, so 18 leaves two waiting. On P4 a slot
frees about every 410 ms and an average prompt takes 149 ms to compute, so a third one
waiting would miss a first token within 1 s. P2's slots free faster and would allow about
23. One number has to follow the slower workload.

## Alternatives

Goodput in requests/s (share rejected), SIMULATED, cost-aware with α = 0.1, five seeds:

| When the chosen worker is full | P2 at 20/s | P4 at 6/s | One shared prefix at 20/s |
| --- | ---: | ---: | ---: |
| No limit | 12.70 (0%) | 0.31 (0%) | 19.84 (0%) |
| Wait in a queue in the gateway, up to 1 s | 3.24 (37%) | 3.33 (20%) | 19.84 (0%) |
| Always use the other worker if it has room | 14.60 (20%) | 3.71 (21%) | 19.51 (2%) |
| Always reject | 17.35 (10%) | 3.93 (21%) | 11.88 (40%) |
| **Use the other one if it is under half the limit** | 17.39 (10%) | 3.93 (21%) | 19.51 (2%) |

- **A queue in the gateway** loses the cache. Whichever worker frees a slot first takes the
  next request, wherever its prefix is. P2's cache hits fell from 91% to 62%.
- **A limit in tokens** (the work ledger). No single value suited both P2 and P4, and none
  beat the count.
- **vLLM's own `--max-num-queued-reqs`.** It sees one replica, so it cannot spill, and it
  answers `503`. If it is set, it should be higher than ours. The gateway then retries its
  `503` on the other worker (0003).

## Consequences

- Measured with a limit of 18: under overload 90% of the requests sent after the warm-up
  were in time on P2 at 24/s, and 72% on P4 at 6/s, against 0% and 1% without it. P4's
  p95 to the first token was 1.2 s, over the 1 s target. 16 would be the next to try there.
- The limit protects latency, not capacity. When one of two replicas died, the survivor
  rejected half of the requests, because half of the prefix cache was gone as well.
- The spill rule moved only 17 requests in those runs. No GPU run has tested it with
  traffic that shares one prefix, which it is there for.
- Below capacity the limit does almost nothing. In simulation it rejects 2–3% on P2 at
  13/s, during the cold start.
- Rejecting work always makes the rest look faster. A rejection counts as a miss in
  goodput, and no latency is reported without the share rejected beside it.
- Half the limit is meant for policies that follow the cache. Round robin does not care
  where a request goes, and still rejects one whose turn is on a full worker while the
  other is more than half full.
- The rule does not ask whether the other worker has the prefix as well. If it does, and is
  over half full, the request is rejected although it would have been cheap there.
- All workers share one limit. Unequal replicas (Week 2's H2) would need one each.
- Clients that retry a `429` at once keep the load up. Our benchmark client never retries.
