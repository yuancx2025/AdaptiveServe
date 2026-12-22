from __future__ import annotations

import json
import random
from collections import Counter

import httpx
import pytest

from gateway.cacheview import CacheView
from gateway.kvindex import BLOCK_BYTES, MAX_INDEXED_BYTES, Prompt, read_prompt
from gateway.observed import ObservedIndex, load_token_bytes
from gateway.proxy import Outcome, RequestState, Selection, Worker
from gateway.registry import Registry
from gateway.router import Router

# Token n is the n-th of these. "ab" is one token or two, so the same text can
# be cut into blocks in several ways. Blocks are 2 tokens.
TOKENS = [b"a", b"b", b"ab", b"ba", b"c", b"abc"]
A, B, AB, BA, C, ABC = range(6)


def index(trusted: bool = True) -> ObservedIndex:
    ix = ObservedIndex(["a", "b"], dict(enumerate(TOKENS)))
    for worker in "ab":
        ix.trust(worker, trusted)
    return ix


def matched(ix: ObservedIndex, text: bytes, worker: str = "a") -> int:
    return ix.match(worker, Prompt(len(text), text=text))


def engine_hashes(tokens: list[int], size: int = 2) -> list[bytes]:
    """As an engine does it: each covers its block and everything before."""
    return [bytes(tokens[:end]) for end in range(size, len(tokens) + 1, size)]


def store(ix: ObservedIndex, tokens: list[int], known: int = 0, worker: str = "a") -> list[bytes]:
    """Stores the blocks of `tokens` after the first `known` ones, which the
    engine has already announced."""
    hashes = engine_hashes(tokens)
    ix.store(worker, hashes[known:], hashes[known - 1] if known else None, tokens[known * 2 :], 2)
    return hashes


def test_match_is_the_text_of_the_leading_blocks() -> None:
    ix = index()
    store(ix, [A, B, C, C])  # "ab" then "cc"
    assert matched(ix, b"abcc and more") == 4
    assert matched(ix, b"abcc") == 4
    assert matched(ix, b"abc") == 2, "a block matches whole or not at all"
    assert matched(ix, b"xbcc") == 0
    assert matched(ix, b"") == 0
    assert matched(ix, b"abcc", worker="b") == 0, "each worker has its own tree"


def test_blocks_of_different_lengths_continue_one_prefix() -> None:
    ix = index()
    for end in ([A, A], [A, B], [ABC, ABC], [C, ABC]):
        store(ix, [A, B, *end], known=0 if end == [A, A] else 1)
    assert [matched(ix, b"ab" + rest) for rest in (b"aax", b"abx", b"abcabc", b"cabc", b"bbbb")] == [4, 4, 8, 6, 2]


def test_a_block_cached_twice_stays_until_both_copies_are_evicted() -> None:
    ix = index()
    hashes = store(ix, [A, B])
    store(ix, [A, B])
    ix.remove("a", hashes)
    assert matched(ix, b"ab") == 2
    ix.remove("a", hashes)
    assert matched(ix, b"ab") == 0


def test_two_tokenizations_of_one_text_are_two_blocks() -> None:
    """Both chains spell "abab" + "ab". With the first block of one and the
    second block of the other left, the engine has only the first 4 bytes
    cached. An index keyed by text would join them and claim 6."""
    ix = index()
    one = store(ix, [AB, AB, A, B])
    ix.store("a", [b"1", b"2"], None, [A, BA, A, B], 2)  # "aba" + "ab": another text
    two = [b"3", b"4"]
    ix.store("a", two, None, [AB, AB, A, B], 2)  # the same text under other hashes
    ix.remove("a", [one[1], two[0]])
    assert matched(ix, b"ababab") == 4


def test_blocks_after_an_evicted_one_return_with_it() -> None:
    ix = index()
    hashes = store(ix, [A, B, C, C, B, B])
    ix.remove("a", hashes[:1])
    assert matched(ix, b"abccbb") == 0
    store(ix, [A, B])
    assert matched(ix, b"abccbb") == 6


def test_a_block_that_arrives_before_its_parent_waits_for_it() -> None:
    ix = index()
    store(ix, [A, B, C, C], known=1)
    assert matched(ix, b"abcc") == 0
    store(ix, [A, B])
    assert matched(ix, b"abcc") == 4


def test_a_token_without_bytes_ends_the_match_there() -> None:
    ix = index()
    hashes = [b"1", b"2", b"3"]
    ix.store("a", hashes, None, [A, B, 99, C, B, B], 2)
    assert matched(ix, b"abcbb") == 2
    ix.remove("a", hashes)  # including the one that was left out
    assert ix.snapshot("a")["blocks"] == 0


def test_unknown_removals_are_ignored() -> None:
    ix = index()
    store(ix, [A, B])
    ix.remove("a", [b"never seen"])
    assert matched(ix, b"ab") == 2


def test_an_untrusted_worker_has_nothing_but_keeps_its_tree() -> None:
    ix = index(trusted=False)
    store(ix, [A, B])
    assert matched(ix, b"ab") == 0, "not trusted until someone says so"
    ix.trust("a", True)
    assert matched(ix, b"ab") == 2
    ix.trust("a", False)
    assert (matched(ix, b"ab"), ix.snapshot("a")["blocks"]) == (0, 1)


def test_clear_and_restart_empty_one_worker() -> None:
    ix = index()
    for worker in "ab":
        store(ix, [A, B], worker=worker)
    ix.clear("a")
    assert (matched(ix, b"ab"), ix.generation("a")) == (0, 0)
    store(ix, [A, B])
    ix.restarted("a")
    assert (matched(ix, b"ab"), ix.generation("a")) == (0, 1)
    assert (matched(ix, b"ab", worker="b"), ix.generation("b")) == (2, 0)


@pytest.mark.parametrize("seed", range(6))
def test_agrees_with_a_model_of_the_engine(seed: int) -> None:
    """Random stores and evictions, with second copies, evicted parents and
    texts that can be tokenized in several ways. The model walks every cached
    chain; the index must give the same answer and end up empty."""
    rng, ix = random.Random(seed), index()
    live: Counter[bytes] = Counter()  # copies by engine hash; the hash is the tokens so far
    checks = 0
    for step in range(3000):
        tokens = [rng.randrange(len(TOKENS)) for _ in range(2 * rng.randrange(1, 5))]
        if live and rng.random() < 0.5:  # continue something that was cached
            tokens = (list(rng.choice(list(live))) + tokens)[: 2 * rng.randrange(1, 7)]
        hashes = engine_hashes(tokens)
        if rng.random() < 0.55:
            known = 0
            while known < len(hashes) and live[hashes[known]] and rng.random() < 0.8:
                known += 1
            store(ix, tokens, known)
            live.update(hashes[known:])
        else:
            gone = [h for h in rng.sample(list(live), min(len(live), 3)) if live[h]]
            ix.remove("a", gone)
            live.subtract(gone)
        live += Counter()  # drop the zeros
        if step % 3 == 0:
            text = b"".join(TOKENS[t] for t in tokens) + b"x" * rng.randrange(2)
            chains = [h for h in live if all(live[p] for p in engine_hashes(list(h)))]
            texts = [b"".join(TOKENS[t] for t in h) for h in chains]
            assert matched(ix, text) == max([len(t) for t in texts if text.startswith(t)], default=0)
            checks += 1
    assert checks == 1000 and ix.snapshot("a")["blocks"] == len(live)
    ix.remove("a", list(live.elements()))
    worker = ix._workers["a"]
    assert (worker.blocks, worker.children) == ({}, {}), "nothing may be left behind"


# --- With what the gateway assumes


def prompt(letters: str) -> Prompt:
    body = json.dumps({"prompt": "".join(x * BLOCK_BYTES for x in letters)}).encode()
    return read_prompt("/v1/completions", body, text=True)


def letters_index() -> ObservedIndex:
    """One token per letter, 256 bytes long, and blocks of one token."""
    ix = ObservedIndex(["a", "b"], {ord(x): x.encode() * BLOCK_BYTES for x in "abcdefpq"})
    for worker in "ab":
        ix.trust(worker, True)
    return ix


def cache(ix: ObservedIndex, letters: str, worker: str = "a") -> None:
    ix.store(worker, [letters[: n + 1].encode() for n in range(len(letters))], None, [ord(x) for x in letters], 1)


def test_a_view_answers_with_the_longer_of_told_and_assumed() -> None:
    ix = letters_index()
    v = CacheView(["a", "b"], "in-flight", feed=ix)
    p = prompt("abcd")
    assert v.match("a", 0, p) == 0
    cache(ix, "ab")
    assert v.match("a", 0, p) == 2 * BLOCK_BYTES, "told"
    v.record("a", prompt("abc"), 0)
    assert v.match("a", 0, p) == 3 * BLOCK_BYTES, "assumed, until its request ends"
    v.release("a", prompt("abc"), v.generation("a"))
    assert v.match("a", 0, p) == 2 * BLOCK_BYTES
    ix.trust("a", False)
    assert v.match("a", 0, p) == 0


def test_a_feed_refuses_an_assumption_that_outlives_its_request() -> None:
    with pytest.raises(ValueError, match="lru cannot be combined with a feed"):
        CacheView(["a"], "lru", 100 * BLOCK_BYTES, feed=letters_index())


def fleet(ix: ObservedIndex, speculation: str = "in-flight") -> Router:
    reg = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in "ab"])
    for i in "ab":
        reg.record_probe(i, True, "test")
    return Router(reg, "prefix-aware", CacheView(["a", "b"], speculation, feed=ix))


def pick(r: Router, letters: str) -> Selection:
    body = json.dumps({"prompt": "".join(x * BLOCK_BYTES for x in letters)}).encode()
    selection = r.pick({"path": "/v1/completions"}, body)
    assert selection is not None
    return selection


def finish(r: Router, s: Selection) -> None:
    r.release(RequestState("r", "POST", "", 0, worker=s.worker, outcome=Outcome.OK, selection=s))


def test_routing_follows_what_the_engine_reports() -> None:
    ix = letters_index()
    r = fleet(ix, "none")
    cache(ix, "pppp", worker="b")
    s = pick(r, "ppppq")
    assert (s.worker.id, s.route_reason, s.prefix_matched_bytes) == ("b", "affinity", 4 * BLOCK_BYTES)
    ix.remove("b", [b"p"])
    assert pick(r, "ppppq").route_reason == "no_match", "the start is gone, so the rest is useless"


def test_a_burst_stays_together_only_with_assumptions() -> None:
    for speculation, workers in (("none", {"a", "b"}), ("in-flight", {"a"})):
        r = fleet(letters_index(), speculation)
        assert {pick(r, "pppp").worker.id for _ in range(4)} == workers


def test_a_late_release_leaves_the_new_engine_process_alone() -> None:
    """A request can hang on while its worker is replaced. When it ends, it
    must not take away what is assumed about the new process."""
    ix = letters_index()
    r = fleet(ix)
    old = pick(r, "pppp")
    assert old.worker.id == "a"
    ix.restarted("a")
    assert r.index is not None and r.index.snapshot("a")["indexed_blocks"] == 0, "the new process has none of it"
    for _ in range(2):  # b is busier now, so the next goes to a
        r.registry.reserve(r.registry.states[1])
    new = pick(r, "pppp")
    assert (new.worker.id, new.route_reason) == ("a", "no_match")
    finish(r, old)
    assert r.index.snapshot("a")["indexed_blocks"] == 4
    finish(r, new)
    assert r.index.snapshot("a")["indexed_blocks"] == 0
    assert r.registry.states[0].in_flight == 0, "slots are freed whatever the generation"


def test_the_prompts_text_is_read_only_for_a_feed_and_never_kept() -> None:
    s = pick(fleet(letters_index()), "pppp")
    assert s.prompt is not None and s.prompt.text == b"" and len(s.prompt.blocks) == 4
    long = json.dumps({"prompt": "x" * (MAX_INDEXED_BYTES + 10)}).encode()
    assert len(read_prompt("/v1/completions", long, text=True).text) == MAX_INDEXED_BYTES
    assert read_prompt("/v1/completions", long).text == b""
    assert "ppp" not in repr(prompt("pppp"))


# --- tokenizer.json


def tokenizer(tmp_path, **changes) -> str:
    spec = {
        "added_tokens": [{"id": 5, "content": "<|end|>"}],
        "pre_tokenizer": {"type": "Sequence", "pretokenizers": [{"type": "ByteLevel", "add_prefix_space": False}]},
        "post_processor": {"type": "ByteLevel"},
        "decoder": {"type": "ByteLevel"},
        # Ġ is a space and Ċ a newline in byte-level vocabularies; é's two bytes are Ã and ©.
        "model": {"type": "BPE", "vocab": {"a": 0, "Ġb": 1, "Ċ": 2, "Ã©": 3, "Ã": 4, "☃": 6}},
    } | changes
    path = tmp_path / "tokenizer.json"
    path.write_text(json.dumps(spec))
    return str(path)


def test_token_bytes_come_from_the_byte_level_vocabulary(tmp_path) -> None:
    table = load_token_bytes(tokenizer(tmp_path))
    assert table == {0: b"a", 1: b" b", 2: b"\n", 3: "é".encode(), 4: b"\xc3", 5: b"<|end|>"}, "and 6 stands for none"


START = {"type": "TemplateProcessing", "single": [{"SpecialToken": {"id": "<s>"}}, {"Sequence": {"id": "A"}}]}


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"decoder": {"type": "Metaspace"}}, "do not stand for bytes"),
        ({"decoder": None}, "do not stand for bytes"),
        ({"model": {"type": "Unigram", "vocab": [["a", 0.0]]}}, "do not stand for bytes"),
        ({"pre_tokenizer": {"type": "ByteLevel", "add_prefix_space": True}}, "adds a space"),
        ({"post_processor": {"type": "Sequence", "processors": [{"type": "ByteLevel"}, START]}}, "adds a start token"),
        ({"model": {}}, "cannot read the tokenizer"),
    ],
)
def test_a_tokenizer_that_could_never_match_is_refused(tmp_path, changes, problem) -> None:
    with pytest.raises(ValueError, match=problem):
        load_token_bytes(tokenizer(tmp_path, **changes))


def test_an_unreadable_tokenizer_is_refused(tmp_path) -> None:
    (tmp_path / "bad.json").write_text("{")
    for name in ("bad.json", "missing.json"):
        with pytest.raises(ValueError, match="cannot read the tokenizer"):
            load_token_bytes(tmp_path / name)
