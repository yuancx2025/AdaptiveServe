# Streaming completions

A client posts an OpenAI-style completion or chat request through the gateway. With `"stream": true` the gateway relays the worker's `text/event-stream` response as it arrives. The default mock sends `200`, one `data:` event per token and a final `data: [DONE]`. A non-streaming request to the mock returns a single JSON body.

## Sub-features

- `stream-text` streams `/v1/completions` token by token and ends with `[DONE]`.
- `stream-chat` streams `/v1/chat/completions` with `chat.completion.chunk` events and ends with `[DONE]`.
- `non-stream` returns one `text_completion` JSON body with status 200.
- `stream-unpaced` relays a worker that sends tokens with no delay between them, without losing, reordering or changing a byte.
- `health` answers `GET /healthz` with 200.

## How to get to it (user POV)

- `POST $GW/v1/completions` with `{"prompt": ..., "max_tokens": N, "stream": true}`.
- `POST $GW/v1/chat/completions` with `{"messages": [...], "max_tokens": N, "stream": true}`.
- The same requests without `"stream"` for a single JSON response.
- `GET $GW/healthz`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index.

- **Text stream.** Run `curl -sSN -D - "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-stream-1' -d '{"model":"mock","prompt":"hello","max_tokens":4,"stream":true}'`. Status `200`, `content-type: text/event-stream`, exactly 4 `data: {...}` events with `"object":"text_completion"`, and a last event of `data: [DONE]`. The log line for `verify-stream-1` has `"outcome": "ok"` and `"truncated": false`.
- **Usage event.** Repeat the text request with `"stream_options":{"include_usage":true}` and a fresh request ID. After the four token events, the mock sends a usage event with `completion_tokens` equal to 4, then `[DONE]`.
- **Chat stream.** Run `curl -sSN "$GW/v1/chat/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-stream-2' -d '{"model":"mock","messages":[{"role":"user","content":"hi"}],"max_tokens":2,"stream":true}'`. Two `"object":"chat.completion.chunk"` events, then `data: [DONE]`.
- **Non-streaming.** Run `curl -sS -w ' [%{http_code}]\n' "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-stream-3' -d '{"model":"mock","prompt":"hi","max_tokens":3}'`. One JSON object whose `choices[0].text` is ` tok0 tok1 tok2`, followed by `[200]`.
- **Incremental delivery.** Run `curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-stream-4' -H 'X-Mock-ITL-Ms: 300' -d '{"prompt":"x","max_tokens":4,"stream":true}'` and watch the output. Events appear about 300 ms apart, not all at once at the end. In the log, `ttfb_ms` is far below `duration_ms`.
- **Unpaced stream.** Run `curl -sSN "$MOCK/v1/completions" -H 'Content-Type: application/json' -H 'X-Mock-ITL-Ms: 0' -d '{"prompt":"x","max_tokens":4000,"stream":true}' -o direct.sse`, then the same request through `$GW` with `-H 'X-Request-ID: verify-stream-5'` and `-o gw.sse`. Replace `"id":"mock-N"` and `"created":T` in both files (the mock varies them per request); the two are then identical: 4000 events ` tok0` to ` tok3999` in order, then `data: [DONE]`. The log line's `bytes` equals the size of `gw.sse`. Repeat with three such streams at once: each still matches.
- **Health.** Run `curl -sS -o /dev/null -w '%{http_code}\n' "$GW/healthz"`. Prints `200`.
- **Proof.** Save each command, its output and the `request finished` lines for `verify-stream-*` under `"$RUN_DIR/streaming/"`.

## Gotchas

- Without `-N`, curl buffers the output and incremental delivery looks like a single burst.
- Responses currently carry duplicate `date:` and `server:` headers (upstream's plus uvicorn's). That is a known quirk, not a verification failure.
- Mock tokens are always ` tok0`, ` tok1`, …. Don't assert on realistic text. The mock has no tokenizer: `prompt_tokens` counts one token per 4 bytes of prompt, rounded up (`hello` is 2; for chat, the bytes of the `messages` JSON). `prompt_tokens_details.cached_tokens` says how many of them its prefix cache had, in blocks of 64, so it is 0 for the short prompts here.
- The mock's response `id` grows a digit at `mock-10`, so raw sizes of otherwise identical streams can differ by one byte per event. Compare after normalizing `id` and `created`.
