# Cancel a stream

Cancel a stream lets a client close the connection after a few tokens and have the worker stop generating. The mock counts that request as cancelled and not completed.

## Sub-features

- `cancel-close` reads three SSE events from a long stream and then closes.
- `cancel-counted` increases `mock_requests_total{outcome="cancelled"}` by 1.
- `cancel-not-completed` leaves the `completed` counter unchanged for that request.

## How to get to it (user POV)

- `POST /v1/completions` with `"stream": true` and `"max_tokens": 1000`, then close the connection.

## Driving it with adaptiveserve-verify

Preconditions:

- `doctor` exits 0 for this pair.
- Read `GET /metrics` on the mock before the close. Counters accumulate for the life of the process.

- **Close early.** Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify cancel`. The response status is 200 and the client keeps three `data:` events, then closes.
- **Worker stops.** The same command polls mock `/metrics`. `cancelled` is one higher than the snapshot taken before the request. `completed` is unchanged.
- **Proof.** `evidence/cancel/verdict.txt` starts with `pass`. `before.json` and `after.json` are the two counter snapshots.

## Gotchas

- A client that stays connected and stops reading does not cancel the worker immediately. The gateway's write deadline is 10 seconds. This proof closes the socket.
- Do not assert that `cancelled` equals 1. Earlier commands in the same process may already have completed streams.
- The gateway log may say `client_cancelled`. The pass condition is the mock counter plus the three events the client kept, because that is what the caller and the worker observe.
