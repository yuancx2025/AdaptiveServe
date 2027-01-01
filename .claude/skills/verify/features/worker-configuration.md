# Worker configuration

Both static and routed gateway startup validate the worker ID and upstream URL. IDs use visible ASCII without whitespace. HTTP(S) URLs may include a base path. Credentials, queries and fragments make startup fail. So do prefix-routing or cost-model settings that cannot work.

## Sub-features

- `static` checks `--worker-id` and `--upstream`.
- `routed` checks every `--worker ID=URL`.
- `prefix-settings` requires routed workers and, for `prefix-aware`, `prefix-hash`, and `cost-aware`, an index: `--prefix-index-bytes` (at least 256), `--index-speculation` or `--index-feed`. The `--affinity-*` values must be positive in routed mode. The load gap controls prefix-aware routing. `--index-speculation lru` needs the index bytes, and `in-flight` and `none` refuse them. `--index-feed events` and `--index-shadow events/...` need one `--worker-events` for each worker and an `--index-tokenizer` that works on bytes, and refuse `lru`.
- `cost-settings` rejects nonfinite or nonpositive cost coefficients and token estimates; the queue weight may be zero but must be finite and nonnegative.
- `base-path` preserves the path prefix for forwarded requests and health probes.

## How to get to it (user POV)

Run `python -m gateway` with `--upstream` and `--worker-id`, or with repeatable `--worker` flags.


- Benchmark diagnostics require exactly two configured workers and an index (`--prefix-index-bytes` or `--index-speculation`); the default is disabled. Verify invalid one-worker or unindexed two-worker invocations exit with argparse status 2.

## Driving it with verify.sh + curl

Preconditions: Use the same Python as the harness. Invalid arguments should exit before a server binds, so a mockworker is only needed for the valid cases.

- Run `python -m gateway --worker-id 'two words'` and `python -m gateway --worker 'two words=http://127.0.0.1:8000'`. Both exit 2 with a worker ID error.
- Run `python -m gateway --upstream 'http://127.0.0.1:8000/?debug=1'` and `python -m gateway --worker 'replica-a=http://127.0.0.1:8000/#fragment'`. Both exit 2 with a base URL error. Repeat with dummy URL credentials and check stderr omits them.
- Run `python -m gateway --worker a=http://127.0.0.1:1 --policy prefix-aware`, then repeat with `--policy prefix-hash` and `--policy cost-aware`. All exit 2 and name the missing `--prefix-index-bytes`. Run `python -m gateway --prefix-index-bytes 4096` and `python -m gateway --worker a=http://127.0.0.1:1 --affinity-load-gap 0` to check the invalid settings. Do the same with `python -m gateway --worker a=http://127.0.0.1:1 --index-speculation lru` and `python -m gateway --worker a=http://127.0.0.1:1 --index-speculation in-flight --prefix-index-bytes 4096`: both exit 2 and name the flags in conflict. With `--index-feed events` alone it asks for `--worker-events`, and with `--worker-events a=tcp://*:5557,tcp://*:5558` it says that these are not addresses to connect to.
- Run `python -m gateway --worker a=http://127.0.0.1:1 --cost-queue-weight -1` and `python -m gateway --worker a=http://127.0.0.1:1 --cost-prefill-ms-per-token nan`. Both exit 2 before listening, naming the invalid queue weight or nonfinite coefficient.
- To check a base path over HTTP, point the gateway at a test upstream serving health and completions under a prefix such as `/engine`. The client still sends `/v1/completions`. Confirm the upstream saw `/engine/health` and `/engine/v1/completions`.

## Gotchas

- The stock mockworker serves at the root. Use a prefixed fixture for the base-path drive.
- The existing duplicate-ID and duplicate-URL checks also apply when several workers are configured.
