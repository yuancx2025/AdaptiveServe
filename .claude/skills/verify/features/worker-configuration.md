# Worker configuration

Both static and routed gateway startup validate the worker ID and upstream URL. IDs use visible ASCII without whitespace. HTTP(S) URLs may include a base path. Credentials, queries and fragments make startup fail. So do prefix-routing settings that cannot work.

## Sub-features

- `static` checks `--worker-id` and `--upstream`.
- `routed` checks every `--worker ID=URL`.
- `prefix-settings` checks `--prefix-index-bytes` and the `--affinity-*` flags against the policy and the workers.
- `base-path` preserves the path prefix for forwarded requests and health probes.

## How to get to it (user POV)

Run `python -m gateway` with `--upstream` and `--worker-id`, or with repeatable `--worker` flags.

## Driving it with verify.sh + curl

Preconditions: Use the same Python as the harness. Invalid arguments should exit before a server binds, so a mockworker is only needed for the valid cases.

- Run `python -m gateway --worker-id 'two words'` and `python -m gateway --worker 'two words=http://127.0.0.1:8000'`. Both exit 2 with a worker ID error.
- Run `python -m gateway --upstream 'http://127.0.0.1:8000/?debug=1'` and `python -m gateway --worker 'replica-a=http://127.0.0.1:8000/#fragment'`. Both exit 2 with a base URL error. Repeat with dummy URL credentials and check stderr omits them.
- Run `python -m gateway --worker a=http://127.0.0.1:1 --policy prefix-aware`, `python -m gateway --prefix-index-bytes 4096` and `python -m gateway --worker a=http://127.0.0.1:1 --affinity-load-gap 0`. Each exits 2 and names the missing or invalid setting.
- To check a base path over HTTP, point the gateway at a test upstream serving health and completions under a prefix such as `/engine`. The client still sends `/v1/completions`. Confirm the upstream saw `/engine/health` and `/engine/v1/completions`.

## Gotchas

- The stock mockworker serves at the root. Use a prefixed fixture for the base-path drive.
- The existing duplicate-ID and duplicate-URL checks also apply when several workers are configured.
