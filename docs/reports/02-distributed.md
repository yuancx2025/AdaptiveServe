# Report 02: Two vLLM replicas behind the gateway

**Predictions recorded on December 14, 2026, before any two-GPU run.**
The results were measured the same day. [Predictions vs.
measured](#predictions-vs-measured) compares the two, and [v0.2
acceptance](#v02-acceptance) records the evidence checks.

Two questions:

1. When does a second TP=1 replica double what the gateway serves?
2. Which policy keeps two replicas busier when requests or replicas differ:
   round robin (RR) or least-request (LR)?

## Setup

- One node with two NVIDIA RTX PRO 6000 Blackwell Max-Q GPUs and one replica
  per GPU. `placement.csv` records the GPU each engine ran on, matched by
  process group. `kv-capacity.csv` records that both engines reserved the same
  KV cache.
- Engine settings are the same as in [Report 01](01-baseline.md): Qwen3-8B revision
  `b968826d9c46dd6066d109eabc6255188de91218`, BF16, eager execution, Triton
  attention, a 4,096-token context, at most 16 sequences and memory
  utilization 0.45. Prefix caching is off, so repeated prompts cannot be
  served from cache.
- The gateway is one Python process on one event loop. It is restarted for
  each condition. It probes every worker's `/health` with a 1 s timeout and
  pauses 2 s after each round of probes. A worker leaves after two failed
  probes in a row and returns after one success.
- The load generator is `vllm bench serve`, sending through the gateway in a
  closed loop. Each request has 512 input and 128 output tokens with
  `--ignore-eos`. A run sends 20 × concurrency prompts. Each gateway start
  gets a 10-request warm-up that is not counted.

| Condition | Workers | Policy | Concurrency | Rounds |
| --- | --- | --- | --- | ---: |
| A | replica-a only (replica-b loaded, idle) | RR | 1, 8, 16, 32, 64 | 3 |
| B | both | RR | 1, 8, 16, 32, 64 | 3 |
| C | both | LR | 32 | 3 |
| H1 | both; output length 128 ± 90% | RR and LR | 32 | 2 |
| H2 | both; replica-b limited to 8 sequences | RR and LR | 32 | 2 |

The three round orders are A/B/C, C/B/A, and A/C/B. Runs in the same round
at the same concurrency share a seed. H1 and H2 pair RR and LR the same way.
H1 holds the input at 512 tokens and varies only the requested output length.

For routed measurements, run `benchmarks/summarize.py` with `--routes` and
`--expected-runs`. Every planned cell needs a result and two route snapshots.
The completed request count must match the plan. Fixed-length runs also check
the mean output length against the configured target. No worker may
change health during the run. Nothing may be in flight in the gateway at
either end. The gateway must record no outcome other than `ok`. Rejected runs
will be listed with the reason.

Reproduce:

```bash
BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch w2-bringup
GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch
GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-drills.sbatch
deploy/slurm/submit.sh deploy/slurm/gateway-overhead.sbatch
python benchmarks/summarize.py runs/<replicas-run>/results --expect-output-len 128 \
  --routes runs/<replicas-run>/routes --expected-runs runs/<replicas-run>/expected-results.csv
python benchmarks/summarize.py runs/<drills-run>/results \
  --routes runs/<drills-run>/routes --expected-runs runs/<drills-run>/expected-results.csv
python benchmarks/summarize.py runs/<overhead-run>/results --expect-output-len 128 \
  --expected-runs runs/<overhead-run>/expected-results.csv
```

## Predictions

### One replica vs. two (A vs. B)

These come from Report 01's measured throughput at 512 input and 128 output
tokens. Report 01 sent requests straight to vLLM with the prefix cache on, so
they are rough.

| Total concurrency | A: one replica (tok/s) | B: two replicas (tok/s) | B / A |
| ---: | ---: | ---: | ---: |
| 1 | 63 | 63 | 1.0 |
| 8 | 463 | 479 (4 per replica) | 1.03 |
| 16 | 870 | 926 (8 per replica) | 1.06 |
| 32 | 870 (16 running, 16 queued) | 1,740 (16 per replica) | 2.0 |
| 64 | 870 (16 running, 48 queued) | 1,740 (16 running, 16 queued per replica) | 2.0 |

- One replica runs at most 16 sequences. Below that cap, decoding a small
  batch is bound by memory bandwidth. Splitting the batch across two GPUs
  barely changes the time per token, so B gains little.
- Above the cap, A queues requests inside vLLM, while B still runs every
  request up to 32. So scaling efficiency (B / A, divided by 2) measures
  capacity only at concurrency 32 and 64.
- The queue shows in time to first token (TTFT). At 16 sequences A completes
  about 6.8 requests/s (870 tokens/s ÷ 128), and decoding one request takes
  about 2.2 s (127 tokens at Report 01's 17.5 ms TPOT). In a closed loop,
  Little's law gives the time each request spends in the system as
  concurrency ÷ throughput.

| Total concurrency | A: time in system | A: p50 TTFT | B: p50 TTFT |
| ---: | ---: | ---: | ---: |
| 32 | 32 ÷ 6.8 ≈ 4.7 s | ≈ 2.5 s | ≈ 0.1–0.25 s (no queue) |
| 64 | 64 ÷ 6.8 ≈ 9.4 s | ≈ 7 s | ≈ 2.5 s (each replica as A at 32) |

### Least-request vs. round robin

- **C vs. B** (equal replicas, fixed output length): the same throughput
  within run-to-run spread. Requests take the same time on both replicas, so
  RR's alternation already keeps them even.
- **H1** (output length varies between about 13 and 243 tokens): at
  concurrency 32, LR keeps 16 requests on each replica, so no request
  queues. RR sends every second request to each replica, whichever one just
  freed a slot. The replica with the longer requests goes over 16 and
  queues, while the other has free slots. Prediction: LR has the lower p95
  TTFT, and the throughputs differ by less than 10%. The H1 output-length
  range assumes `--random-range-ratio` samples from length × (1 ± ratio);
  check the pinned version's `vllm bench serve --help`.
- **H2** (replica-a with 16 slots, replica-b with 8): from Report 01, a
  request takes about 2.34 s at 16 sequences and 2.15 s at 8. That gives
  replica-a about 6.8 requests/s and replica-b about 3.7.
  - RR gives each replica half the requests, so replica-b's 3.7 requests/s
    limits the total to about 2 × 3.7 = 7.4 requests/s (950 tokens/s).
    Most of the 32 clients end up waiting in replica-b's queue.
  - LR keeps the in-flight counts equal at 16 and 16. Replica-a runs all of
    its requests, and replica-b runs 8 and queues 8. That gives about
    6.8 + 3.7 = 10.5 requests/s (1,350 tokens/s).
  - Prediction: LR about 1.4× RR. Neither policy is optimal. A policy that
    accounted for capacity would send replica-a more than half.

### Failure drills

- **Client cancellation at idle.**
  - The gateway logs `client_cancelled`.
  - That replica's running gauge falls from 1 to 0 within one or two 1 s
    route samples.
  - vLLM counts one aborted request, if 0.34.0 exports
    `vllm:request_success_total{finished_reason="abort"}`.
  - The gateway's in-flight count returns to 0.
- **Kill replica-b under LR at 4 requests/s.**
  - A killed replica refuses connections at once, so every probe fails
    immediately. The first failing probe comes 0–2 s after the kill and the
    second 2 s later, so the gateway takes replica-b out 2–4 s after the kill.
  - The streams on replica-b at the kill end truncated. About 4 are expected:
    4 requests/s × about 2.15 s each is about 8.6 in flight, split between
    the two replicas.
  - Until the gateway takes replica-b out, LR sends almost every new request
    to it. A connection that is refused fails at once, so replica-b's
    in-flight count stays at 0, the lowest. Expect about 8–16 responses with
    status 502: 4 requests/s over the 2–4 s window. Passive mark-down (taking
    a worker out on its first refused connection), deferred from this week,
    would close this window.
  - Afterwards all new traffic goes to replica-a, and replica-b's in-flight
    count returns to 0. About 80 s after the restart, one successful probe
    brings replica-b back within 2 s.

### Gateway CPU

Condition B at concurrency 64 is the gateway's heaviest load. If its CPU use
goes above about 70% of one core (`gateway-cpu-*.csv`), the gateway may be
what limits B. In that case, the next run is a control that sends load to the
two replicas directly, without the gateway.

## What the jobs record

| File | Contents |
| --- | --- |
| `expected-results.csv` | Planned benchmark cells and prompt counts, used to detect missing results |
| `results/*.json` | `vllm bench serve` results, one per run |
| `routes/<run>-before.json`, `-after.json` | `/debug/workers` snapshots around each run; `summarize.py --routes` checks them |
| `route-samples.csv` | 1 Hz: each worker's health and gateway in-flight count, next to vLLM's running and waiting requests and KV usage |
| `events.csv` | Timeline: replica and gateway starts, run starts and ends, kills, GPU memory freed |
| `placement.csv`, `kv-capacity.csv`, `gpu-topology.txt` | Which GPU each engine ran on, its KV-cache size, what the job saw |
| `gpu.csv` | 1 Hz GPU telemetry, with SM clock and clock-event reasons |
| `gateway-cpu-*.csv` | 1 Hz gateway CPU and memory, one file per gateway start |
| `vllm-metrics-*.txt` | Each replica's `/metrics` at the start, at the end and around the cancellation drill |

## Results

### Bring-up, December 14

Two TP=1 Qwen3-8B replicas on separate RTX PRO 6000 GPUs passed direct
generation checks. The placement evidence recorded one engine on each GPU,
with 43,464 MiB used by each engine and 192,000 KV-cache tokens per replica.
Four serial streams per policy ended with `[DONE]`. Both policies produced
the sequence A, B, A, B, the expected tie-break when each request finishes
before the next one starts. A subsequent concurrent check held A open and
advanced the policy cursor with a short request to B. Least-request sent the
next request to B again, yielding A, B, B across the three requests.

### Fixed-length replica sweep

All 33 cells passed the expected-result and route-snapshot checks. The table
shows medians across the three runs at each concurrency. Speedup divides
the two-replica median by the one-replica median.

| Concurrency | One replica, output tok/s | Two RR replicas, output tok/s | Speedup | One / two p95 TTFT |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 62.00 | 61.92 | 1.00× | 46 / 48 ms |
| 8 | 437.34 | 463.95 | 1.06× | 259 / 139 ms |
| 16 | 788.95 | 880.73 | 1.12× | 510 / 264 ms |
| 32 | 793.20 | 1,577.21 | 1.99× | 3,072 / 482 ms |
| 64 | 791.43 | 1,575.74 | 1.99× | 8,305 / 3,189 ms |

At 32 concurrent requests the single engine had 16 running and up to 16
waiting. Round robin split the work evenly and both engines recorded zero
waiting at p95 across all three rounds. At 64 clients the single engine's
p95 queue was 48 requests. Each of the two engines had a p95 queue of 16
to 24 requests. Median absolute disagreement between gateway reservations
and the sum of engine running and waiting counts was zero in the recorded
windows. The workload summary reports that median. The individual samples
are in the committed `route-samples.csv`.

At concurrency 32 on identical replicas, least-request delivered 1,520.56
output tokens/s against round robin's 1,577.21. Least-request was lower by
2.9–3.7% in each of the three paired rounds, while round robin's three
rounds were within 0.4% of each other, so the gap is larger than the
run-to-run spread. Median p95 TTFT was 491 ms with least-request and 482 ms
with round robin. The prediction was no difference, and the cause is not
established.

The committed samples show that least-request let the engines' queues
drift apart. Under least-request, each engine's p95 waiting count was 1–3
requests (peak 3–5); under round robin it was 0. Least-request split the 640
requests 319/321, 319/321 and 324/316, where round robin split them exactly
320/320. So at times one engine held a 17th request in its queue while the
other had a free slot.

One untested hypothesis: the gateway releases a reservation only after it
has relayed `[DONE]` and read the end of the upstream response, but
`vllm bench serve` sends its next request as soon as it reads `[DONE]`. If
the gateway routes that request before the release, least-request sees both
workers at 16, breaks the tie by rotation, and may pick the engine with no
free slot. Round robin ignores the counts, so it is unaffected. To test it,
rebuild each request's start time from a C run's gateway log (log time minus
`duration_ms`) and count the requests in flight at each start. A start that
finds 32 already in flight means a reservation outlived its request. Weeks 3
and 4 route on these same counts, so the answer matters beyond this table.

At concurrency 64, the gateway used 29–30% of one core at p95 and peaked
at 33%, below the CPU threshold in the predictions.

[Sanitized replica metrics, manifest, and physical placement](../../experiments/raw/week2-replicas/)

### GPU clocks and power

The clock analysis matches each GPU to its replica using `placement.csv`
and joins the 1 Hz samples to each recorded benchmark window in
`events.csv`. The 33 replica sweep cells had 5,828 GPU samples. The drill
job had 1,428 samples across the eight policy comparisons and the two
failure drills. The hottest recorded samples were 73 °C and 67 °C,
respectively. No sample in either set had a thermal slowdown flag.
The software power cap was active in 746 sweep samples (12.8%, including
idle-GPU samples) and 360 drill samples (25.2%).
[NVIDIA clock-event definitions](https://docs.nvidia.com/deploy/nvidia-smi/index.html#clocks-event-reasons)

At concurrency 32, both policies had a median SM clock of 2,242 MHz on
replica A and 2,220 MHz on replica B in every round. The two GPUs reported
the software power cap in 17.7% of the pooled samples under round robin
and 22.8% under least-request. Across the six GPU×round observations per
policy, the 10th-percentile clocks overlapped (1,560–1,657 MHz for round
robin and 1,575–1,732 MHz for least-request). The samples show power
limiting in both policies and similar sustained clocks. They do not resolve
the 2.9–3.7% throughput gap. The queue imbalance above remains observable
in the same runs.

[Replica sweep clock summary](../../experiments/analysis/week2-replicas-gpu-clocks.csv) ·
[Drill clock summary](../../experiments/analysis/week2-drills-gpu-clocks.csv) ·
[Clock summary generator](../../benchmarks/gpu_clocks.py)

```bash
python benchmarks/gpu_clocks.py experiments/raw/week2-replicas --timezone America/New_York
python benchmarks/gpu_clocks.py experiments/raw/week2-drills --timezone America/New_York
```

### Direct versus gateway

All six runs completed 200 requests at the offered rate of 4 requests/s.
Median output throughput across three runs was 491.46 tokens/s direct and
491.33 through the gateway. The median paired gateway-minus-direct change
was −0.26 ms for p95 TTFT (range −0.39 to +10.47 ms) and +0.30 ms for p95
time per output token (range −0.09 to +0.55 ms). The three pairs support
similar throughput at this offered load. Tail-latency differences varied
between pairs.

[Sanitized manifest and per-run overhead metrics](../../experiments/raw/week2-overhead/)

### Client cancellation

The client interrupted a decoding stream on replica A. The gateway logged
`client_cancelled` with a truncated 200 response. The gateway reservation
and the engine's running gauge both fell from one to zero by the first
sample after disconnect, 0.242 s later. Engine waiting stayed at zero. The
request asked for 2,000 tokens at about 62 tokens/s, so it had about 30 s
of decoding left when the client left. The running gauge therefore shows
the engine dropped it.

The predicted abort record did not appear. The abort counter the job read
stayed at zero, and the vLLM log had no abort line for that request. The saved replica-a metrics show that `vllm:generation_tokens_total` rose
from 78 to 200 across the two-second stream and the five-second wait.
That delta of 122 tokens matches generation during the stream at about
62 tokens/s and corroborates the running gauge.

[Sanitized cancellation evidence](../../experiments/raw/week2-drills/cancellation-gauges.csv)

### Replica kill and restart

The job killed replica B during load. Its GPU was free in 0.440 s, and
the gateway excluded B after 3.287 s. Before exclusion, 12 requests got
HTTP 502 on refused connections, and three previously started streams
on B were truncated. While B was marked down, replica A completed 155
requests and B finished none. Both gateway reservation counts were zero
after the kill workload.

After restart, B passed the gateway probe after 39.858 s. The recovery
streams went B, A, B, A and all reached `[DONE]`.

[Sanitized failure timeline and outcome counts](../../experiments/raw/week2-drills/kill-timeline.csv)

### Variable output and unequal capacity

Both H1 and H2 completed all four paired policy cells. Values below are
medians of the two run summaries at concurrency 32. TTFT is time to first
token. TPOT is time per output token.

| Condition | RR output tok/s | LR output tok/s | RR p95 TTFT | LR p95 TTFT | RR p95 TPOT | LR p95 TPOT |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| H1, variable output | 1,607 | 1,650 | 583 ms | 322 ms | 18.67 ms | 19.13 ms |
| H2, B limited to 8 running sequences | 858 | 1,152 | 5,115 ms | 2,692 ms | 18.47 ms | 19.47 ms |

For H1, least-request raised output throughput about 2.7% and reduced
p95 TTFT about 45%. The p95 end-to-end latency remained near 4.26 s for both
policies. Across the two runs, per-engine p95 waiting reached four requests
under round robin and was zero under least-request.

For H2, least-request raised throughput 34% and reduced p95 TTFT 47%.
It sent 407 and 408 of 640 requests to replica A in the two rounds.
Round robin sent 320. On the eight-slot replica B, p95 waiting fell from
16–18 requests to nine. The queueing gain came with a slightly higher
p95 TPOT. In both H1 and H2, median absolute disagreement between gateway
reservations and running plus waiting requests was zero in the one-second
samples for each worker and run. Within a sample the sampler reads the
gateway first and then each engine, so brief differences are expected.

[Sanitized policy measurements and workload samples](../../experiments/raw/week2-drills/)

### Predictions vs. measured

Measured values are medians across rounds. The TTFT predictions use p50
and are compared with p50 from the full benchmark summaries.

| Prediction | Predicted | Measured | Held |
| --- | --- | --- | --- |
| B / A below the cap (c = 1, 8, 16) | 1.0, 1.03, 1.06 | 1.00, 1.06, 1.12 | Yes; gain slightly larger |
| B / A above the cap (c = 32, 64) | 2.0, 2.0 | 1.99, 1.99 | Yes |
| One replica at c ≥ 16 | about 870 tok/s | 789–793 tok/s | No, about 9% lower |
| A TTFT at c = 32, 64 | p50 ≈ 2.5 s, ≈ 7 s | p50 3.04 s, 8.21 s | Higher than predicted |
| B TTFT at c = 32, 64 | p50 ≈ 0.1–0.25 s, ≈ 2.5 s | p50 0.27 s, 3.03 s | Higher than predicted |
| C vs. B at c = 32 | Equal within run-to-run spread | LR 2.9–3.7% lower in every round | No |
| H1 | LR has lower p95 TTFT; throughput within 10% | 322 vs. 583 ms; LR +2.7% | Yes |
| H2 throughput | RR ≈ 950, LR ≈ 1,350 tok/s; LR ≈ 1.4× | RR 858, LR 1,152 tok/s; 1.34× | Ratio roughly; levels 10–15% lower |
| H2 share sent to replica-a by LR | 65% (implied by 6.8 of 10.5 requests/s) | 64% (407 and 408 of 640) | Yes |
| Cancellation | `client_cancelled`; running gauge 1 → 0 within 1–2 samples; one abort counted; in-flight 0 | All except the abort count, which stayed 0 | Partly |
| Kill: time until replica-b is excluded | 2–4 s | 3.29 s | Yes |
| Kill: 502 responses before exclusion | 8–16 | 12 | Yes |
| Kill: truncated streams | about 4 | 3 | Yes |
| Restart until healthy | about 80 s | 39.9 s | Faster than predicted |
| Gateway CPU, B at c = 64 | below 70% of one core | p95 29–30%, peak 33% | Yes |

One replica was slower than in Report 01 by 2.2% at concurrency 1, 5.5%
at 8, and 9.3% at 16. Report 01 measured 63.37, 462.79, and 869.98 output
tokens/s and recorded a 48% prefix-cache hit rate across its entire job.
More concurrent requests mean more prefills per second, and prefill
competes with decoding for GPU time. The difference in cache settings
motivated the paired run below. The same mechanism could help explain two
other results. Below the concurrency cap, two replicas split the prefills,
which could make scaling larger than predicted. H2 used the cached
Report 01 rates in its predictions, so a cache-off workload could explain
part of the lower measured throughput.

### Week 3 baseline control, December 15

One Slurm allocation ran two arms in sequence on the same GPU. Each arm
started a fresh engine and gateway, warmed up, and then sent the same
320 requests at concurrency 16 through one round-robin worker. Each prompt
had a 256-token shared prefix and 256 random tokens, with 128 generated
tokens. Both arms completed all 320 requests with zero failures, stable
worker health, and drained route snapshots.

| Prefix cache | Output tok/s | p95 TTFT | p95 TPOT | Measured cached prompt tokens |
| --- | ---: | ---: | ---: | ---: |
| Off | 783.38 | 493.24 ms | 19.97 ms | Cache disabled |
| On | 851.27 | 269.19 ms | 18.69 ms | 81,344 / 163,840 (49.65%) |

The hit rate uses the difference between the pre- and post-run vLLM
counters, excluding warm-up. Cache-on increased output throughput by
8.7% and reduced p95 TTFT by 45.4%. The cache-off result is within 0.8%
of the Week 2 one-replica median at concurrency 16 (788.95 output
tokens/s). The cache-on result is within 2.2% of Report 01's 869.98 output
tokens/s. This supports prefix reuse as a contributor to the historical gap.
This single off-then-on pair used an explicit shared prefix. Report 01
ran directly against vLLM and reported cache hits across different
benchmark cells, so the pair cannot assign the entire historical gap to
prefix caching.

[Sanitized control results, placement, metrics and launch script](../../experiments/raw/week3-prefix-cache-control/)

To rerun on Slurm with the same site configuration:

```bash
deploy/slurm/submit.sh experiments/raw/week3-prefix-cache-control/job.sbatch week3-prefix-cache-control
```

### v0.2 acceptance

Passed. The Week 2 runs completed on December 14.

- Placement and direct completions proved two separate TP=1 GPUs.
- Round robin alternated, and least-request chose the idle engine under
  load.
- Real-engine workload samples matched the gateway's reservations.
- The deployment showed client cancellation, worker exclusion, service from
  the surviving engine, and traffic returning after restart.
- All 47 planned performance cells passed strict validation across the
  replica, policy-stress, and overhead jobs.

The [Week 1 baseline](../../experiments/raw/week1-baseline/) and all three
sanitized Week 2 runs are committed. The route snapshots and benchmark JSON
support rerunning the validity checks from the repository. Reproduce the
seven derived summaries with:

```bash
python benchmarks/week2_evidence.py experiments/raw
```

Early drill launchers stopped at the help-text preflight before measuring
workloads. The successful retry pinned the corrected script, which leaves
argument validation to the installed parser. The reported kill run
intentionally includes its 15 client-visible failures and is excluded from
steady-state performance comparisons.

## Limitations

- **Evidence in the repository.** The run folders include result JSON,
  route snapshots, 1 Hz samples, events, GPU telemetry and metrics scrapes.
  The [summary generator](../../benchmarks/week2_evidence.py) recreates both
  engine-workload CSVs, the gateway CPU summary, and the four cancellation
  and kill/restart files. Gateway drill events are an allowlisted export.
  Raw server and Slurm logs remain private on the cluster.
- **GPU telemetry.** The 1 Hz samples report clock frequency and clock-event
  state at the sampling instant. They cannot show how long brief events
  lasted or how they lined up with prefill and decode. The Week 1 trace has
  power and temperature but no SM-clock columns, so there is no direct
  clock comparison for the 9.3% historical throughput gap.
- **Statistics.** A, B and C ran three rounds, H1 and H2 two, and each drill
  once. Each p95 comes from 20 × concurrency requests, so only 20 at
  concurrency 1. The committed summaries include p50 and p95 latencies.
- **Gateway overhead.** The direct-versus-gateway pairs ran at 4 requests/s,
  far below capacity. Near saturation, the only evidence is the gateway's
  CPU use at concurrency 64.
- **Workload and hardware.** One model, one node with two PCIe GPUs, eager
  execution, prefix caching off and synthetic random prompts. H2 is a
  deliberately unequal fleet, not a scaling result.
- **Overhead manifest.** `sanitize.py` removed the `prompts` parameter from
  the overhead manifest because the name matches a prompt-text key. Each run
  sent 200 prompts (`summary.csv`). The job now records it as `num_prompts`.

## Open questions for Weeks 3 and 4

- Does least-request act on reservations that outlive their requests (C vs.
  B above)? Week 3's prefix-aware routing falls back to load, so stale
  counts would affect it too.
- In H2, least-request sent 64% of requests to the 16-slot replica because
  it equalizes in-flight counts, not utilization. Week 4's cost-aware
  routing should account for each replica's capacity and might send more.
