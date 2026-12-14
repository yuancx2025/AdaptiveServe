# Read a full completion

Read a full completion lets a client ask for a finished answer in one JSON body, either as a text completion or as a chat completion.

## Sub-features

- `full-completions` returns `choices[0].text` and `usage.completion_tokens`.
- `full-chat` returns `choices[0].message.content` for the same tokens.
- `full-identity` echoes the request id and sends `X-Worker-ID: worker-0`.

## How to get to it (user POV)

- `POST /v1/completions` with `"stream": false`.
- `POST /v1/chat/completions` with `"stream": false`.

## Driving it with adaptiveserve-verify

Preconditions:

- `doctor` exits 0 for this pair.
- `max_tokens` is set in the proof body. Omitting it makes the mock emit its default of 16 tokens.

- **Text completion.** Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify full`. `POST /v1/completions` returns 200. `choices[0].text` is ` tok0 tok1 tok2 tok3` and `usage.completion_tokens` is 4.
- **Chat completion.** The same command posts to `/v1/chat/completions`. Status is 200 and `choices[0].message.content` is the same string.
- **Identity.** The completion response has `x-request-id: verify-full-1` and `x-worker-id: worker-0`. The chat response has `x-request-id: verify-full-chat-1` and `x-worker-id: worker-0`.
- **Proof.** `evidence/full/verdict.txt` starts with `pass`. `completion.json` and `chat.json` are the response bodies.

## Gotchas

- Each token is a space plus `tokN`. The joined text starts with a space.
- `"stream": false` is one JSON object. It is not SSE and it has no `data: [DONE]`.
- The prompt must not appear in `gateway.log` or `mock.log`.
