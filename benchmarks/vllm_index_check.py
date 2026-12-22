"""Does the event index know what a real vLLM has cached?

    python -m benchmarks.vllm_index_check --engine http://127.0.0.1:8001 --model tiny \
        --events ipc:///tmp/kv/a.pub --replay ipc:///tmp/kv/a.rep --tokenizer tokenizer.json

Sends one request at a time, waits until the listener has caught up, and
compares what the index says just before each request with the cached_tokens
vLLM reports for it. It uses the gateway's own listener and index. The engine
needs --enable-prompt-tokens-details, and should be idle and not shared.

Exits 1 if an answer was too long by more than one block, or if ordinary text
matched too short. One block too long is the known limit of matching text: a
cached block ends in the middle of what the new prompt has as one token. Text
that Qwen3 rewrites before tokenizing is expected to match too short. The
prompts are cut from this repository. Not part of `make test`: CI has no vLLM.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import random
import sys
import unicodedata

import httpx

from gateway.kvevents import Endpoint, EventFeed
from gateway.kvindex import Prompt
from gateway.observed import ObservedIndex, load_token_bytes

BLOCK_TOKENS = 64


def corpora(rng: random.Random) -> dict[str, str]:
    def read(*patterns: str) -> str:
        paths = sorted(p for pattern in patterns for p in glob.glob(pattern, recursive=True))
        return "\n".join(open(p, encoding="utf-8").read() for p in paths)

    subjects = ["推理网关", "缓存索引", "工作节点", "调度器"]
    verbs, objects = ["负责管理", "需要更新", "可能丢失"], ["显存中的键值缓存", "每个请求的前缀长度", "事件流的序列号"]
    chinese = "".join(
        rng.choice(subjects) + rng.choice(verbs) + rng.choice(objects) + rng.choice("，。；") + str(rng.randrange(99))
        for _ in range(6000)
    )
    return {
        "markdown": read("docs/**/*.md"),
        "python": read("gateway/*.py", "tests/**/*.py"),
        "json": read("experiments/raw/20261218-152043-w3-prefix/routes/*.json"),
        "chinese": chinese,
    }


def shared_prefix_prompts(text: str, n: int, prefixes: int, prefix_chars: int, rng: random.Random) -> list[str]:
    def cut(length: int) -> str:
        start = rng.randrange(len(text) - length)
        return text[start : start + length]

    starts = [cut(rng.randrange(prefix_chars // 3, prefix_chars)) for _ in range(prefixes)]
    return [rng.choice(starts) + cut(rng.randrange(50, 800)) for _ in range(n)]


class Check:
    def __init__(self, client: httpx.AsyncClient, model: str, index: ObservedIndex) -> None:
        self.client, self.model, self.index = client, model, index

    async def ask(self, prompt: str | None = None, chat: str | None = None, report: bool = False) -> tuple[int, int]:
        """The request's prompt tokens and how many of them vLLM had cached.
        With `report`, vLLM announces the blocks it reuses a second time."""
        body: dict = {"model": self.model, "max_tokens": 1}
        if report:
            body["vllm_xargs"] = {"kv_cache_report_mode": "full"}
        if chat is not None:
            r = await self.client.post(
                "/v1/chat/completions", json=body | {"messages": [{"role": "user", "content": chat}]}
            )
        else:
            r = await self.client.post("/v1/completions", json=body | {"prompt": prompt})
        r.raise_for_status()
        usage = r.json()["usage"]
        await asyncio.sleep(0.02)  # the batch of this step is published right after the answer
        return usage["prompt_tokens"], (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0

    async def cancel(self, prompts: list[str]) -> int:
        """Sends them together and hangs up at different moments, during
        prefill and while tokens arrive. Returns how many were cut off."""

        async def hang_up(prompt: str, after: float) -> bool:
            body = {"model": self.model, "prompt": prompt, "max_tokens": 200, "ignore_eos": True, "stream": True}
            try:
                async with asyncio.timeout(after):
                    async with self.client.stream("POST", "/v1/completions", json=body) as r:
                        async for _ in r.aiter_raw():
                            pass
                return False
            except TimeoutError:
                return True

        cut = await asyncio.gather(*(hang_up(p, 0.01 + 0.02 * n) for n, p in enumerate(prompts)))
        await asyncio.sleep(1.5)  # vLLM notices, and the listener asks whether it missed something
        return sum(cut)

    def blocks_known(self, prompt: str) -> int:
        """Whole blocks of the prompt the index says are cached."""
        text = prompt.encode()
        matched = self.index.match("engine", Prompt(len(text), text=text))
        # The index answers in bytes. Every block is a step in the answer for
        # a shorter text, so count the steps.
        ends = {self.index.match("engine", Prompt(n + 1, text=text[:n])) for n in range(matched + 1)}
        return len(ends) - 1

    async def compare(
        self, name: str, prompts: list[str], chat: list[str] | None = None, report: bool = False
    ) -> tuple[int, int]:
        exact = one_over = over = under = cached = total = 0
        for n, prompt in enumerate(prompts):
            if chat and n % 2:
                await self.ask(chat=chat[n % len(chat)])
            known = self.blocks_known(prompt)
            tokens, hit = await self.ask(prompt, report=report and n % 3 == 0)
            exact += known * BLOCK_TOKENS == hit
            one_over += known * BLOCK_TOKENS == hit + BLOCK_TOKENS
            over += known * BLOCK_TOKENS > hit + BLOCK_TOKENS
            under += known * BLOCK_TOKENS < hit
            cached, total = cached + hit, total + tokens
        print(f"{name:32} {len(prompts):4} requests  exact {exact:4}  a block too long {one_over}  more {over}"
              f"  too short {under}"
              f"  (vLLM reused {cached / total:.0%} of the prompt tokens)", flush=True)  # fmt: skip
        return over, under


async def run(args: argparse.Namespace) -> bool:
    rng = random.Random(args.seed)
    index = ObservedIndex(["engine"], load_token_bytes(args.tokenizer))
    feed = EventFeed(index, {"engine": Endpoint(args.events, args.replay)})
    await feed.start()
    try:
        async with httpx.AsyncClient(base_url=args.engine, timeout=httpx.Timeout(60), trust_env=False) as client:
            check = Check(client, args.model, index)
            over = under = 0
            for name, text in corpora(rng).items():
                size = args.prefix_chars // (2 if name == "chinese" else 1)
                text = unicodedata.normalize("NFC", text)
                o, u = await check.compare(name, shared_prefix_prompts(text, args.requests, 6, size, rng))
                over, under = over + o, under + u
            text = corpora(rng)["markdown"]
            chat = [text[i * 3000 : (i + 1) * 3000] for i in range(20)]
            prompts = shared_prefix_prompts(text, args.requests, 5, args.prefix_chars, rng)
            o, u = await check.compare("markdown, chat in between", prompts, chat)
            over, under = over + o, under + u
            prompts = shared_prefix_prompts(text, args.requests, 5, args.prefix_chars, rng)
            o, u = await check.compare("reused blocks announced again", prompts, report=True)
            over, under = over + o, under + u
            cut = await check.cancel(shared_prefix_prompts(text, 20, 20, args.prefix_chars, rng))
            prompts = shared_prefix_prompts(text, 20, 5, args.prefix_chars, rng)
            o, u = await check.compare(f"after {cut} of 20 were cancelled", prompts)
            over, under = over + o, under + u
            if (await client.post("/reset_prefix_cache")).status_code == 200:  # needs VLLM_SERVER_DEV_MODE=1
                await check.ask("The first request after a reset brings the news of it.")
                o, u = await check.compare("after a cache reset", prompts)
                over, under = over + o, under + u
            accents = "Le café à côté de l'école a été rénové après l'été. " * 60
            o, _ = await check.compare(
                "accents as separate characters", [unicodedata.normalize("NFD", accents) + str(n) for n in range(4)]
            )
            over += o
        print("index:", index.snapshot("engine"))
        return over == 0 and under == 0
    finally:
        await feed.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--engine", required=True, help="base URL of one vLLM server")
    p.add_argument("--model", required=True)
    p.add_argument("--events", required=True, help="its event address, ipc://PATH or tcp://HOST:PORT")
    p.add_argument("--replay", required=True, help="its replay address")
    p.add_argument("--tokenizer", required=True, help="the model's tokenizer.json")
    p.add_argument("--requests", type=int, default=60, help="per kind of text")
    p.add_argument("--prefix-chars", type=int, default=5000, help="longest shared prefix")
    p.add_argument("--seed", type=int, default=1)
    sys.exit(0 if asyncio.run(run(p.parse_args())) else 1)


if __name__ == "__main__":
    main()
