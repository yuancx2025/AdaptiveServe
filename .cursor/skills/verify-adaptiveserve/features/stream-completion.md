# Stream a completion

Stream a completion lets a client read tokens as the worker produces them, on `/v1/completions` or `/v1/chat/completions`, and see the stream end with `data: [DONE]`.

## Sub-features

- `stream-completions` returns five SSE token events and then `[DONE]`.
- `stream-flush` delivers those tokens with a gap, instead of one buffered body.
- `stream-identity` echoes `X-Request-ID` and sends `X-Worker-ID: worker-0`.
- `stream-chat` returns the same five tokens in chat chunk shape.
- `stream-privacy` keeps the prompt out of the gateway log.

## How to get to it (user POV)

- `POST /v1/completions` with `"stream": true`.
- `POST /v1/chat/completions` with `"stream": true`.

## Driving it with adaptiveserve-verify

Preconditions:

- `doctor` exits 0 for this pair.
- The prompt string `verify-prompt-9f3a` is not already in `gateway.log`.

- **Completions stream.** Send five tokens with a 50 ms gap. Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify stream`. Status is 200, `content-type` starts with `text/event-stream`, and the body is five `data:` events whose text is ` tok0` through ` tok4`, then `data: [DONE]`.
- **Flush.** The same command records the gap between the first and fifth token. The gap is at least 120 ms. The mock was asked for 50 ms between tokens, so four gaps are 200 ms of sleep when each chunk is forwarded.
- **Identity.** The same response has `x-request-id: verify-stream-1` and `x-worker-id: worker-0`. The gateway log line for that id has `"outcome": "ok"` and `"truncated": false`.
- **Chat stream.** Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify stream --chat`. The same shape comes back on `/v1/chat/completions`, with `content` instead of `text`, and `x-request-id: verify-stream-chat-1`.
- **Privacy.** After both commands, `gateway.log` does not contain `verify-prompt-9f3a`.
- **Proof.** `evidence/stream/verdict.txt` and `evidence/stream-chat/verdict.txt` both start with `pass`. `timing.json` records `spread_s` and `min_s`.

## Gotchas

- `curl` without `-N` can buffer the body and fail the gap check even when the gateway is fine. The script reads the stream incrementally. Use the script for this feature.
- The gap is one run against `X-Mock-ITL-Ms: 50`. It detects a buffered body. It is not a GPU latency result.
- An `X-Request-ID` longer than 128 characters, or one with spaces, is replaced. The proof ids are short ASCII.
- `created` changes every request. Assert token text and `[DONE]`, not `created`.
