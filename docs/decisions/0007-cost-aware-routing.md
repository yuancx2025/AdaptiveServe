# 0007: Work ledger and cost-aware routing

Status: accepted (Dec 20, 2026). The coefficients are provisional until the
Week 4 simulator sweep and GPU pilot (docs/plans/week4-cost-routing.md).

## Context

Prefix-aware routing (0006) follows the cache unless the cached worker has 8
more requests in flight than the least busy one. A request count says nothing
about size: one stream that may run 2,000 tokens counts the same as one that
stops at 10, and a 500-token prompt counts the same as a 3,000-token prompt
whose cache would save 220 ms of prefill. The gap of 8 was tuned for Week 3's
uniform workloads.

## Decision

**Work estimate.** `gateway/cost.py` estimates each request's work on the
worker it is sent to: prefill tokens (prompt bytes ÷ `--cost-bytes-per-token`,
rounded up, minus the tokens the index says are cached there) and decode tokens
(`max_tokens`, read in the prompt's existing JSON parse, else
`--cost-default-output-tokens`, 256). Requests the index cannot read reserve
no prefill and their output. `max_tokens` is clamped to 2²⁰.

**Ledger.** The registry keeps reserved prefill and decode tokens per worker.
`pick()` puts the estimate in the request's `Selection` and reserves it with
the slot. `release()` frees `rs.selection.work`, so it frees exactly what was
reserved and no second copy can drift. Every policy keeps the ledger, so the
overhead is the same under each, and `/debug/workers` shows it in every run.
Release never raises: each counter clamps at zero on its own, and work left
when the in-flight count reaches zero is logged and cleared.

**Policy.** `cost-aware` picks the lowest score, in ms-equivalent:

```text
queue_i = α × (β_p × reserved_prefill_i + β_d × reserved_decode_i)
score_i = queue_i + β_p × (input − cached_i)
```

Ties go to the next worker in turn. There is no minimum match and no load gap:
a short match saves little prefill, so it barely moves the score. The new
request's own decode is left out, because it is the same on every worker. The
reasons are Week 3's (`affinity`, `load`, `no_match`), so the summaries keep
working. Defaults: β_p = 0.07256 ms/token and β_d = 1.27 ms/token (Report 03),
α = 0.3, which leaves a cached worker at a gap of 8 on Week 3's P2 request
shape, as prefix-aware does.

## Alternatives

- **Free the prefill at the first byte.** Closer to what the GPU does, but a
  second release path to keep exactly-once. Deferred until runs show the
  ledger overstating prefill matters.
- **Ledger only under cost-aware.** Cheaper for the others, but then the
  policies would not pay the same overhead, and Report 04 could not plot
  reserved work under least-request.
- **α = 1.** Treats a replica as a FIFO server. With continuous batching up to
  16 requests decode together, so queued decode delays a new request far less
  than its sum: α = 1 leaves the cache at a gap of 2 on P2. α is fitted in the
  simulator and frozen before the GPU matrix.

## Consequences

- The score is a ranking, not a latency forecast. It overstates queued work
  (prefill stays reserved until the request ends, and `max_tokens` is an upper
  bound) and knows nothing about vLLM's own queue.
- Bytes per token depends on the text: 7.25 for Week 3's synthetic prompts,
  about 4 for English prose. Benchmarks must pass the measured value.
- On workloads where every request has the same input and output length,
  cost-aware is close to prefix-aware with a gap of about 2/α. Only mixed
  lengths (P4) test what work-awareness adds.
- Measured in Week 4 at α = 0.1
  ([Report 04](../reports/04-cost-routing.md#post-hoc-analyses), post-hoc): on
  the uniform-length cache workloads (P1 to P3) the policy almost never leaves a
  cached replica. It diverted 2 of 16,000 requests, because it needs a gap of
  about 23 requests and the two replicas together held about 15. Those runs do
  not show whether weighing work against a cached prefix helps.
- P4 is a measured case where the ledger may overstate load. Cost-aware had a
  worse p95 TTFT and goodput than least-request in all three rounds. One
  possible cause is the overstatement in the first point above: prefill and
  `max_tokens` stay reserved while a request is mostly done. This is a
  hypothesis. It gives the deferred alternative, freeing the prefill at the
  first byte, a case to be tested on.
- `n > 1` is counted as one output. No benchmark sends it.
- Routing took 0.21 ms at p50 and 0.31 ms at p99 for cost-aware with 32 KB
  prompts and two workers (0.14 and 0.22 ms for prefix-aware), measured on a
  cloud container, one pick at a time.

### Post-hoc follow-up (Dec 21, 2026)

See the [Week 4 follow-up](../reports/week4-followup/README.md). The original measured P2/P3 advantage is small relative to prefix-aware routing, P2 recorded zero cost-aware load diversions, and the saturated P4 control is negative. The exploratory simulator replay did not justify changing the production cost formula. Keep its frozen coefficients, add opt-in bounded route diagnostics for P5, and compare with affinity-only under churn before deciding on a slot-pressure term or reservation-lifetime changes. This is a hypothesis and feasibility protocol, not a new measured efficacy claim.

### P5 feasibility decision (Dec 29, 2026)

The bounded two-GPU P5 pilot was valid but failed its preregistered reference-pressure gate. All four policies attained identical SLO goodput; cost-aware made four strict diversions (1.00%) but did not demonstrate a performance benefit over affinity-only. See the [measured addendum](../reports/week4-followup/README.md#measured-p5-feasibility-result-dec-21-audited-dec-29-2026). Keep the frozen coefficients and ledger lifetime unchanged; no confirmatory GPU run is warranted under this protocol. Any slot-pressure-aware or residual-work-aware alternative requires a separate hypothesis and new verification.
