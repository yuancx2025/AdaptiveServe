# Week 5: preregistered design and predictions (Dec 29, 2026)

**Status: SIMULATED predictions, committed before any Week 5 GPU run.** Nothing here is
a measurement. The [plan](../plans/week5-admission-control.md) has the reasons for the
design, and [0009](../decisions/0009-admission-control.md) the rule for the limit.

## Fixed choices

| Setting | Value |
|---|---|
| Hardware, model, engine | As in [Report 04](04-cost-routing.md): two RTX PRO 6000 Blackwell Max-Q, Qwen3-8B, vLLM 0.34.0, 16 sequences and 192,000 cache tokens per replica |
| Routing | `cost-aware`, α = 0.1, βp = 0.07256 and βd = 1.27 ms/token, frozen in Week 4 |
| Limit | 18 requests in flight per replica, or none |
| Retries | 1 in both arms. None is expected in the matrix |
| SLOs | First token within 1,000 ms, 40 ms per output token |
| Arrivals | Poisson, no cap on concurrency. Both arms of a round get the same prompts at the same times, and the arm that goes first alternates |
| Caches | Reset before every run |

| Load | Requests per run | Rounds | Runs |
|---|---:|---:|---:|
| P2 at 24 req/s | 2,880 (120 s) | 3 | 6 |
| P4 at 6 req/s | 900 (150 s) | 3 | 6 |
| P2 at 13 req/s | 1,560 (120 s) | 1 | 2 |

**Why 24 and not 20.** Two replicas serve about 20 requests/s of P2. At exactly that rate
the arm without a limit does well or badly by luck: over six simulated seeds its goodput
was between 15.4 and 19.4, and in one of them it beat the arm with the limit. The rate was
changed before any run.

## Primary result, fixed now

**Goodput after the warm-up:** of all requests sent 30 s or more after the first, the share
that met both SLOs, times the offered rate.

- A rejected request is a miss. Turning requests away cannot improve this number by itself.
- It is a share of what was sent and not a count per second of the run, because a backlog
  also makes the run longer, and would be punished twice.
- The full run is reported beside it, and so is the share rejected.
- The unit of replication is the round. Three rounds are few: a difference counts as
  consistent if all three agree, and nothing more is claimed.

## Predictions

Mean of five seeds, [full precision](../../experiments/predictions/week5/cells.csv). In
brackets: the lowest and highest seed.

| Load | Limit | Goodput after 30 s | Rejected | p95 TTFT after 30 s, accepted | Goodput, full run | Cache hits |
|---|---|---:|---:|---:|---:|---:|
| P2 at 24 | off | 0.00 (0.00–0.00) | – | 9,511 ms | 0.00 | 91.2% |
| P2 at 24 | 18 | 21.34 (21.01–21.60) | 16.7% | 244 ms | 19.36 | 90.7% |
| P4 at 6 | off | 0.00 (0.00–0.00) | – | 36,479 ms | 0.40 | 0% |
| P4 at 6 | 18 | 4.08 (3.87–4.29) | 21.3% | 1,278 ms | 4.15 | 0% |
| P2 at 13 | off | 13.00 (13.00–13.00) | – | 63 ms | 11.68 | 89.3% |
| P2 at 13 | 18 | 12.99 (12.94–13.00) | 2.5% | 64 ms | 12.22 | 89.0% |

```bash
uv run python -m benchmarks.week5_predict --csv experiments/predictions/week5/cells.csv
```

## Hypotheses

1. **P2 at 24:** without a limit almost no request sent after 30 s meets the SLOs. With it
   most do. Total throughput is lower with the limit.
2. **P4 at 6:** the same direction. The size is the least certain number on this page. In
   Week 4 the simulator put P4's p95 at 16.9 s without a limit, and it was 4.2 s. If P4's
   real capacity is above what the simulator assumes, the arm without a limit does better
   than 0 and the gain shrinks.
3. **P2 at 13:** no difference after the warm-up.
4. **Cache hits:** within 1 point of the arm without a limit. A larger drop would mean that
   requests spill too often.
5. The predicted p95 on P4 with the limit is **over** 1,000 ms. The arithmetic behind 18
   uses the average prompt, and long ones take longer. If the measured share in time is
   poor, 16 would be the next limit to try, in a run of its own.

## Kill drills

Not simulated. The first is Week 2's drill once more, with the same seed.

| Drill | Expected |
|---|---|
| Least-request, 4 req/s, no limit, replica-b killed after 20 s | No `502` (Week 2: 12). About 3 streams cut, as in Week 2. replica-b `down` with reason `refused` within about a second |
| P2 at 13 req/s, limit 18, replica-b killed after 50 s | Streams that had started on replica-b are cut. No `502`. The survivor serves about 10 req/s, so roughly a quarter of the later requests get a `429`. Those it accepts get their first token within 1 s once its cache has filled |

## A run is valid if

All requests are answered or rejected, the client and the gateway counted the same number
of rejections, no one-second sample shows more than 18 requests on a replica, no worker
changed health (outside the drills), nothing is reserved before and after, both caches were
reset, predicted and counted cache share are within 5 points per replica, and gateway CPU
stays below 70% of one core. `summarize.py` checks all but the last two, which it reports.
