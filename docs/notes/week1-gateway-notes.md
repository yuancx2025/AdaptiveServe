# Week 1 gateway notes (Dec 1, 2026)

## Week 1 coding scope
- P0 1–2h: environment check (allocation, driver/CUDA, PyTorch CUDA kernel, pins, storage/quota/cache, download path)
- P0 1h: repo, CI stub, mock SSE worker, basic config, sbatch scripts (gateway + workers on one node)
- P0 2–3h: minimal Go streaming proxy: flush chunks, propagate cancellation, deadlines. Fallback: Python FastAPI + HTTPX after two blocked sessions
- P0 2–3h: stock vLLM baseline: TTFT vs prompt length, memory, small concurrency sweep; save commands + raw data
- Gate: mock stream end-to-end + one real single-GPU baseline + explanation of decode bandwidth

## Decisions
See `docs/decisions/0001`–`0004`.

## Dec 6 update: gateway moved to Python
- Took the Python fallback by choice (one language, no Go toolchain), not because Go was blocked.
  Stack: plain ASGI + uvicorn + httpx (no FastAPI). The Go version is tagged `go-gateway-v0.1`.
- All 13 Go tests ported (16 pytest cases incl. a status-line and a no-extra-headers test).
- Python traps found while porting: httpx's 5 s default timeout, its default `Accept-Encoding: gzip`,
  `HTTP_PROXY` from the environment, and uvicorn's silent `send()` after a client disconnect.
- To measure: gateway overhead and CPU % on the cluster (`gateway-overhead.sbatch`), optionally
  against the Go tag.

## Ecosystem facts (checked Dec 1, 2026)
- Go 1.27 is current (released Aug 19, 2026); the Go version targeted `go 1.24` (historical since Dec 6).
- llm-d inference scheduler (EPP, extends Gateway API Inference Extension) is Go; SGLang Model Gateway and vLLM Router are Rust; vLLM production-stack router is Python.
- `vllm bench serve` measures TTFT/TPOT/ITL at the client; repeated identical prompts can hit the prefix cache, so vary `--seed`.
