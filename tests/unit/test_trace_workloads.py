from __future__ import annotations

import os
import random
import subprocess
from collections import Counter, defaultdict

import pytest

from benchmarks.cache_sim import arrival_times
from benchmarks.prefix_workload import prompts, sequence
from benchmarks.trace_client import read_workload
from benchmarks.trace_workloads import MAX_FILE_BYTES, PREFIXES, build, main
from tests.unit.test_prefix_workload import FakeTokenizer

NAMES = ["P2", "B8", "U30", "X"]


class Characters:
    """A tokenizer with one token per character. X takes text that the word
    tokenizer cannot read."""

    def encode(self, text: str, add_special_tokens: bool) -> list[int]:
        return [ord(c) for c in text]

    def decode(self, tokens: list[int]) -> str:
        return "".join(map(chr, tokens))


@pytest.fixture(autouse=True)
def repository(tmp_path, monkeypatch) -> None:
    """X takes its text from a repository. This one stays as it is when ours
    changes, and has files that must not be used."""
    rng = random.Random(0)
    root = tmp_path / "repository"
    root.mkdir()
    for name in ("a.md", "b.md", "a.py", "b.py", "a.json", "b.json"):
        (root / name).write_text("".join(rng.choices("abcdefgh \n", k=20_000)))
    (root / "large.json").write_text("L" * (MAX_FILE_BYTES + 1))
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "-C", root, "add", "."], check=True)
    for name in ("private.md", "private.py", "private.json"):
        (root / name).write_text("P" * 20_000)
    monkeypatch.setattr("benchmarks.trace_workloads.REPOSITORY", root)


def workload(name: str, requests: int = 160, rate: float = 10, seed: int = 1, **options) -> list[dict]:
    tokenizer = Characters() if name == "X" else FakeTokenizer()
    options = {"prefixes": PREFIXES.get(name, 0), "prefix_len": 48, "suffix_len": 16, "max_tokens": 4} | options
    return build(name, tokenizer, requests=requests, rate=rate, seed=seed, **options)


def content(request: dict) -> str:
    return request["prompt"] if request["kind"] == "text" else request["messages"][0]["content"]


def tokens(name: str, text: str) -> list[int]:
    return (Characters() if name == "X" else FakeTokenizer()).encode(text, add_special_tokens=False)


def written(name: str, options: str, tmp_path, monkeypatch) -> list[dict]:
    """What the command writes, as the client reads it. Reading checks the
    order, the kinds and the IDs."""
    transformers = type("transformers", (), {})
    tokenizer = Characters() if name == "X" else FakeTokenizer()
    transformers.AutoTokenizer = type("Auto", (), {"from_pretrained": staticmethod(lambda model, revision: tokenizer)})
    monkeypatch.setitem(__import__("sys").modules, "transformers", transformers)
    out = tmp_path / "workload.jsonl"
    monkeypatch.setattr("sys.argv", ["trace_workloads", name, "--tokenizer", "t", *options.split(), "--out", str(out)])
    main()
    return read_workload(out)


@pytest.mark.parametrize("name", NAMES)
def test_every_workload_has_the_format_the_client_reads(name: str, tmp_path, monkeypatch) -> None:
    options = "--requests 50 --rate 10 --seed 3 --prefix-len 40 --suffix-len 8 --max-tokens 7"
    rows = written(name, options, tmp_path, monkeypatch)
    assert len(rows) == 50 and rows[0]["at"] == 0
    for row in rows:
        fields = {"id", "at", "kind", "group", "max_tokens", "prompt" if row["kind"] == "text" else "messages"}
        assert set(row) == fields and row["max_tokens"] == 7
        assert len(tokens(name, content(row))) == 48


@pytest.mark.parametrize("name", NAMES)
def test_requests_share_a_prefix_with_their_group_and_nothing_with_others(name: str) -> None:
    groups = defaultdict(list)
    for row in workload(name):
        groups[row["group"]].append(tokens(name, content(row)))
    for members in groups.values():
        assert all(p[:48] == members[0][:48] for p in members)
        assert len({tuple(p[48:]) for p in members}) == len(members), "each has an end of its own"
    firsts = [members[0] for members in groups.values()]
    assert len(os.path.commonprefix(firsts)) == 0 and len({tuple(p[:16]) for p in firsts}) == len(groups)


@pytest.mark.parametrize("name", NAMES)
def test_the_seed_decides_everything(name: str) -> None:
    assert workload(name, seed=1) == workload(name, seed=1)
    first, second = workload(name, seed=1), workload(name, seed=2)
    assert [r["at"] for r in first] != [r["at"] for r in second]
    assert not {content(r) for r in first} & {content(r) for r in second}
    assert not {r["id"] for r in first} & {r["id"] for r in second}


def test_p2_is_the_workload_of_week_3() -> None:
    """Same prompts in the same order as prefix_workload.py, and the arrivals
    the simulator predicts with."""
    rows = workload("P2", requests=400)
    order = sequence(80, 0, 400, seed=1)
    assert [r["prompt"] for r in rows] == prompts(FakeTokenizer(), order, 48, 16, seed=1)
    assert [r["at"] * 1000 for r in rows] == pytest.approx(arrival_times(400, 10, seed=1))
    assert set(Counter(r["group"] for r in rows).values()) == {5}


def test_the_default_sizes_are_those_of_week_3(tmp_path, monkeypatch) -> None:
    """3,072 shared and 192 unique tokens, 64 output tokens, 80 prefixes."""
    rows = written("P2", "--requests 160 --rate 10 --seed 1", tmp_path, monkeypatch)
    assert rows == build("P2", FakeTokenizer(), requests=160, rate=10, seed=1, prefixes=80), "build() has the same"
    pairs = defaultdict(list)
    for row in rows:
        assert row["max_tokens"] == 64
        pairs[row["group"]].append(tokens("P2", row["prompt"]))
    assert len(pairs) == 80
    for first, second in pairs.values():
        assert len(first) == len(second) == 3264
        assert len(os.path.commonprefix([first, second])) == 3072


def test_b8_sends_eight_requests_5_ms_apart_on_each_new_prefix() -> None:
    rows = workload("B8", requests=804, rate=10)
    bursts = defaultdict(list)
    for row in rows:
        bursts[row["group"]].append(row["at"])
    assert sorted(map(len, bursts.values())) == [4] + [8] * 100
    for times in bursts.values():
        assert [t - times[0] for t in times] == pytest.approx([n * 0.005 for n in range(len(times))])
    starts = sorted(times[0] for times in bursts.values())
    assert 100 / starts[-1] == pytest.approx(10 / 8, rel=0.3), "bursts come at an eighth of the rate"
    assert [r["at"] for r in rows] == sorted(r["at"] for r in rows), "also where two bursts overlap"


def test_u30_mixes_in_unique_chat_requests_of_the_same_size() -> None:
    rows = workload("U30", requests=500)
    chat = [r for r in rows if r["kind"] == "chat"]
    assert len(chat) == 150
    assert max(Counter(r["group"] for r in chat).values()) == 1
    assert len({r["group"] for r in rows if r["kind"] == "text"}) == 50
    assert {len(tokens("U30", content(r))) for r in rows} == {64}
    first_half = sum(r["kind"] == "chat" for r in rows[:250])
    assert 50 < first_half < 100, "spread over the run"


def test_x_has_every_kind_of_text_equally_often() -> None:
    rows = workload("X", requests=160)
    assert Counter(r["group"].split("-")[0] for r in rows) == dict.fromkeys(
        ["markdown", "python", "json", "chinese"], 40
    )
    assert not {"P", "L"} & set("".join(r["prompt"] for r in rows)), "only from committed files of a normal size"
    chinese = [r["prompt"] for r in rows if r["group"].startswith("chinese")]
    assert all(sum("\u4e00" <= c <= "\u9fff" for c in p) > len(p) / 2 for p in chinese)


def test_lengths_and_prefixes_can_be_made_smaller() -> None:
    rows = workload("P2", requests=40, prefixes=4, prefix_len=10, suffix_len=5)
    assert len({r["group"] for r in rows}) == 4
    assert {len(tokens("P2", r["prompt"])) for r in rows} == {15}
