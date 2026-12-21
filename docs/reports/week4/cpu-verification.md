# Week 4 CPU verification

Verified December 20, 2026 on the frozen benchmark checkout
`527f7dd786b548c14699196ab756d91796cf74c0`. No GPU allocations were started
for these checks. The local sandbox did not permit loopback sockets; the
full test and live mock checks ran on a Duke CPU allocation using the
installed gateway interpreter (pytest 9.2.0 in a dedicated target directory).
No gateway, router or worker implementation was changed for publication.

- `make test` (asyncio debug): **311 passed in 62.93 s**.
- `make smoke`: **passed**, eight tokens streamed through the gateway and
  terminated with `[DONE]`.
- `make lint`: **passed** locally after formatting-only changes to report
  generator strings; regenerated report bundle matched the collector's
  outputs byte for byte.
- Live verification: the initial feature audit stopped because curl did not
  create a response-body file on an intentionally truncated response. The
  capture step was corrected, and the CPU-only live audit was repeated.
  Both before/after harness doctor checks passed; cleanup stopped all seven
  recorded processes.

The corrected live audit exercised the following representative features
against real HTTP services backed by disposable caching mocks:

| Feature | Result |
|---|---|
| Worker configuration (invalid worker ID, missing cost index, invalid cost settings) | PASS |
| Streaming | PASS |
| Client cancellation | PASS |
| Idle timeout | PASS |
| Upstream failures | PASS |
| Request IDs | PASS |
| Least-request routing and reserved-work release | PASS |
| Prefix routing affinity | PASS |
| Cost-aware affinity, diversion and reserved-work release | PASS |
| Worker health, removal and recovery | PASS |

For 100 sequential 32 KiB prompts through the cost-aware gateway, the
logged `routing_duration_ms` p99 was 0.683769 ms and max was 0.713085 ms
(target p99 < 1 ms). This is a mock-backed CPU check, not a GPU latency result
or a high-concurrency overhead benchmark. The complete regression suite
also tested cases beyond these representative live drives. The original
stubbed-GPU job dry run was not independently repeated: the actual
two-GPU pilot and benchmark ran end to end and passed the measurement audit.

Feature-map maintenance: documented cost-aware index and coefficient
validation, clarified the prefix counter comparison and fresh-prefix
fixture, and corrected the harness cleanup process count. Private raw
HTTP/log evidence remains on the cluster, not in source control.
