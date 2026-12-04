# Week 1 gateway notes (Dec 1, 2026)

## Week 1 coding scope
- P0 1–2h: environment check (allocation, driver/CUDA, PyTorch CUDA kernel, pins, storage/quota/cache, download path)
- P0 1h: repo, CI stub, mock SSE worker, basic config, sbatch scripts (gateway + workers on one node)
- P0 2–3h: minimal Go streaming proxy: flush chunks, propagate cancellation, deadlines. Fallback: Python FastAPI + HTTPX after two blocked sessions
- P0 2–3h: stock vLLM baseline: TTFT vs prompt length, memory, small concurrency sweep; save commands + raw data
- Gate: mock stream end-to-end + one real single-GPU baseline + explanation of decode bandwidth

## Decisions
See `docs/decisions/0001`–`0003`.

## Ecosystem facts (checked Dec 1, 2026)
- Go 1.27 is current (released Aug 19, 2026); this repo targets `go 1.24` as the minimum.
- llm-d inference scheduler (EPP, extends Gateway API Inference Extension) is Go; SGLang Model Gateway and vLLM Router are Rust; vLLM production-stack router is Python.
- `vllm bench serve` measures TTFT/TPOT/ITL at the client; repeated identical prompts can hit the prefix cache, so vary `--seed`.
