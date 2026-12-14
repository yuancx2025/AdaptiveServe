# Truncate on worker crash

Truncate on worker crash is what the client sees when the worker dies after the status line. The status stays 200, the body stops, and there is no `data: [DONE]`.

## Sub-features

- `crash-status` still returns HTTP 200, because headers were already sent.
- `crash-cut` delivers three token events and no `[DONE]`.
- `crash-error` makes the HTTP client report a broken body.
- `crash-counted` increases `mock_requests_total{outcome="failed"}` by 1.
- `crash-logged` records `truncated: true` and `outcome: upstream_error` on the gateway.

## How to get to it (user POV)

- `POST /v1/completions` with `"stream": true` while the worker drops the connection mid-stream.

On `mockworker` the drop is requested with `X-Mock-Fail-After: 3`. A real vLLM process produces the same client-side cut by exiting or resetting the socket. vLLM does not read that header.

## Driving it with adaptiveserve-verify

Preconditions:

- `doctor` exits 0 for this pair.
- This command is valid only against `mockworker`. Against vLLM, report the header as an unmet precondition instead of treating a clean `[DONE]` as a pass.

- **Cut the stream.** Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify crash`. Status is 200. The body has three token events. None of them is `[DONE]`.
- **Client sees the break.** The read ends with an `httpx` error, not a clean EOF.
- **Worker count.** Mock `/metrics` shows `failed` one higher than before the request.
- **Gateway record.** The `request finished` line for `verify-crash-1` has `"truncated": true` and `"outcome": "upstream_error"`.
- **Proof.** `evidence/crash/verdict.txt` starts with `pass`. `response.sse` has no `[DONE]`. `error.txt` names the client error.

## Gotchas

- Do not retry this request. Bytes already reached the client. A new POST is a different request.
- Status 200 plus a short body is the failure. A 502 would mean the gateway failed before sending headers, which is a different case.
- `X-Mock-Fail-After: 3` sends tokens 0, 1, and 2, then stops before token 3.
