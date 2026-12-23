# KV index accuracy on real vLLM (CPU-1 and IX-1)

December 22, 2026. Real vLLM 0.34.0 cache, **CPU timing**: two engines with a
one-layer random-weight Qwen3 and Qwen3-8B's tokenizer, 3,000 blocks of 64 tokens
each. Nothing here is a speed result. The results are discussed in
[kv-indexer.md](../../../docs/plans/kv-indexer.md).

| File | What |
| --- | --- |
| `scores.csv` | `benchmarks/index_replay.py score`: every index version asked again offline, for each run and slice |
| `live.md` | `benchmarks/live_index.py`: what the running gateway itself logged, in tokens at its own 7.25 bytes per token |
| `manifests.json` | How each run was made: workload, seed, rate, commit |

`U30-engine-crash` was made after the scoring, with the final listener, and is only
in `live.md`.

The recordings contain prompts and stay in `runs/`. `scripts/cpu-record.sh` makes
them again from the manifests. The run with the small event buffer is not in
`scores.csv`: the replay assumes that a restarted gateway gets every event back,
and there it did not.
