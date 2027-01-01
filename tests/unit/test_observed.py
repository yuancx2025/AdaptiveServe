from __future__ import annotations

import hashlib
import json
import random
from collections import Counter

import httpx
import pytest

from gateway import observed, router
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
    if trusted:
        for worker in "ab":
            ix.trust(worker, True)
    return ix


def matched(ix: ObservedIndex, text: bytes, worker: str = "a") -> int:
    """For a prompt that goes on after `text`."""
    return ix.match(worker, Prompt(len(text) + 1, text=text))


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


def test_the_last_token_is_never_reused() -> None:
    """vLLM computes it to get the first output token, so a prompt that ends
    with a cached block reuses one block less than the cache holds."""
    ix = index()
    store(ix, [A, B, C, C])
    assert ix.match("a", Prompt(4, text=b"abcc")) == 2
    assert ix.match("a", Prompt(5, text=b"abccx")) == 4
    assert ix.match("a", Prompt(9999, text=b"abcc")) == 4, "the text can be cut short"
    assert ix.match("a", Prompt()) == 0


def test_a_block_cached_twice_stays_until_both_copies_are_evicted() -> None:
    ix = index()
    hashes = store(ix, [A, B, C, C])
    store(ix, [A, B, C, C], known=1)  # two requests computed the second block at once
    ix.remove("a", hashes[1:])
    assert matched(ix, b"abcc") == 4
    ix.remove("a", hashes[1:])
    assert matched(ix, b"abcc") == 2


def test_blocks_announced_again_from_the_start_are_no_second_copy() -> None:
    """What vLLM does for a request with kv_cache_report_mode "full": it
    reports the blocks the request reuses, and creates none."""
    ix = index()
    hashes = store(ix, [A, B, C, C])
    for _ in range(3):
        store(ix, [A, B, C, C])
    ix.remove("a", hashes)
    assert (matched(ix, b"abcc"), ix.snapshot("a")["blocks"]) == (0, 0)
    store(ix, [A, B, C, C])
    assert matched(ix, b"abcc") == 4, "but they are news to an index that did not have them"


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
    assert ix.snapshot("a") == {"blocks": 1, "generation": 0, "trusted": False}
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
    chain; the index must give the same answer and end up empty. As in vLLM, a
    first block that is cached is not computed again."""
    rng, ix = random.Random(seed), index()
    live: Counter[bytes] = Counter()  # copies by engine hash; the hash is the tokens so far
    checks = 0
    for step in range(3000):
        tokens = [rng.randrange(len(TOKENS)) for _ in range(2 * rng.randrange(1, 5))]
        if live and rng.random() < 0.5:  # continue something that was cached
            tokens = (list(rng.choice(list(live))) + tokens)[: 2 * rng.randrange(1, 7)]
        hashes = engine_hashes(tokens)
        if rng.random() < 0.55:
            known = min(live[hashes[0]], 1)
            while known and known < len(hashes) and live[hashes[known]] and rng.random() < 0.8:
                known += 1
            if not known:  # see the next test for blocks that are announced again from the start
                again = [h for h in hashes for _ in range(live[h])]
                ix.remove("a", again)
                live.subtract(again)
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


def test_a_copy_that_is_forgotten_is_a_miss_and_not_a_false_match() -> None:
    """The first block was evicted, and computing the whole prompt again makes
    a second copy of the block after it. It is announced from the start, so it
    is not counted. The index then loses that block one eviction too early."""
    ix = index()
    hashes = store(ix, [A, B, C, C])
    ix.remove("a", hashes[:1])
    store(ix, [A, B, C, C])
    assert matched(ix, b"abcc") == 4
    ix.remove("a", hashes[1:])
    assert matched(ix, b"abcc") == 2, "the engine still has the other copy"
    ix.remove("a", hashes)
    assert ix.snapshot("a")["blocks"] == 0


def test_a_match_has_bounded_work() -> None:
    """One text in 4,000 tokenizations, each continued by the next: every step
    leads to more. An ordinary prompt of the longest indexed size is far from
    the limits."""
    many = ObservedIndex(["a"], {n: b" " * (n % 97 + 1) for n in range(4000)})
    many.trust("a", True)
    chain: list[int] = []
    for n in range(4000):
        many.store("a", [n], chain[-1] if chain and n % 40 else None, [n], 1)
        chain.append(n)
    spaces = Prompt(MAX_INDEXED_BYTES + 1, text=b" " * MAX_INDEXED_BYTES)
    hashed, blake2b = 0, hashlib.blake2b

    class Counting:
        def __init__(self, digest_size: int) -> None:
            self.h = blake2b(digest_size=digest_size)

        def update(self, data: bytes) -> None:
            nonlocal hashed
            hashed += len(data)
            self.h.update(data)

        def digest(self) -> bytes:
            return self.h.digest()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(observed, "MAX_MATCH_HASHED_BYTES", 10_000)
        patch.setattr(observed.hashlib, "blake2b", Counting)
        assert many.match("a", spaces) > 0, "it settles for what it has found"
        assert hashed < 10_000 + 97 * 100, "one node past the limit at most"
        hashed = 0
        patch.setattr(observed, "MAX_MATCH_HASHED_BYTES", 1 << 30)
        patch.setattr(observed, "MAX_MATCH_STEPS", 50)
        many.match("a", spaces)
        assert hashed < 97 * 200

    one = ObservedIndex(["a"], {0: b"0123456789abcdef"})
    one.trust("a", True)
    blocks = MAX_INDEXED_BYTES // 64
    one.store("a", list(range(blocks)), None, [0] * 4 * blocks, 4)
    assert one.match("a", Prompt(MAX_INDEXED_BYTES + 1, text=b"0123456789abcdef" * 4 * blocks)) == MAX_INDEXED_BYTES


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
    cache(ix, "abcd")
    assert v.match("a", 0, prompt("abcde")) == 4 * BLOCK_BYTES, "told more than assumed"
    ix.clear("a")
    cache(ix, "ab")
    v.release("a", prompt("abc"), v.generation("a"))
    assert v.match("a", 0, p) == 2 * BLOCK_BYTES
    ix.trust("a", False)
    assert v.match("a", 0, p) == 0


def test_a_feed_refuses_an_assumption_that_outlives_its_request() -> None:
    with pytest.raises(ValueError, match="lru cannot be combined with a feed"):
        CacheView(["a"], "lru", 100 * BLOCK_BYTES, feed=letters_index())


def test_an_unknown_speculation_is_refused() -> None:
    for feed in (None, letters_index()):
        with pytest.raises(ValueError, match="unknown speculation 'inflight'"):
            CacheView(["a"], "inflight", 100 * BLOCK_BYTES, feed=feed)


def test_a_restart_voids_assumptions_at_once() -> None:
    ix = letters_index()
    v = CacheView(["a", "b"], "in-flight", feed=ix)
    v.record("a", prompt("abc"), 0)
    ix.restarted("a")
    assert v.match("a", 0, prompt("abcd")) == 0


@pytest.mark.parametrize(
    "option",
    [
        {"cache_salt": "tenant"},
        {"prompt_logprobs": 1},
        {"truncate_prompt_tokens": 100},
        {"echo": True, "logprobs": 0},
    ],
    ids=["salt", "prompt-logprobs", "truncated", "echo-logprobs"],
)
def test_a_prompt_its_text_does_not_identify_matches_nothing(option: dict) -> None:
    ix = letters_index()
    v = CacheView(["a", "b"], "in-flight", feed=ix)
    cache(ix, "ab")
    body = json.dumps({"prompt": "".join(x * BLOCK_BYTES for x in "abcd")} | option).encode()
    odd, plain = read_prompt("/v1/completions", body, text=True), prompt("abcd")
    assert (v.match("a", 0, odd), v.match("a", 0, plain)) == (0, 2 * BLOCK_BYTES)
    v.record("a", odd, 0)
    assert v.match("a", 0, plain) == 2 * BLOCK_BYTES, "and says nothing about others with its text"
    v.record("a", plain, 0)
    v.release("a", odd, 0)
    assert v.match("a", 0, prompt("abcde")) == 4 * BLOCK_BYTES, "its release takes nothing from them"
    lru = CacheView(["a"], "lru", 100 * BLOCK_BYTES)
    lru.record("a", odd, 0)
    assert lru.match("a", 0, plain) == 4 * BLOCK_BYTES, "without a feed nothing changes (ADR 0006)"


def test_options_that_change_nothing_are_ignored() -> None:
    for option in ({"echo": True}, {"logprobs": 3}, {"cache_salt": None}, {"echo": False, "logprobs": 1}):
        body = json.dumps({"prompt": "x"} | option).encode()
        assert read_prompt("/v1/completions", body).by_text, option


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


def test_a_release_uses_the_generation_of_the_worker_it_was_sent_to() -> None:
    ix = letters_index()
    r = fleet(ix)
    ix.restarted("b")
    r.registry.reserve(r.registry.states[0])  # a is busier, so this goes to b
    s = pick(r, "pppp")
    assert (s.worker.id, s.generation) == ("b", 1)
    finish(r, s)
    assert r.index is not None and r.index.snapshot("b")["indexed_blocks"] == 0


def test_the_prompts_text_is_read_only_for_a_feed_and_never_kept(monkeypatch) -> None:
    s = pick(fleet(letters_index()), "pppp")
    assert s.prompt is not None and s.prompt.text == b"" and len(s.prompt.blocks) == 4
    asked = []
    monkeypatch.setattr(router, "read_prompt", lambda *a, **kw: asked.append(kw["text"]) or read_prompt(*a, **kw))
    reg = Registry([Worker("a", httpx.URL("http://a"))])
    reg.record_probe("a", True, "test")
    pick(Router(reg, "prefix-aware", CacheView(["a"], "in-flight")), "pppp")
    pick(fleet(letters_index()), "pppp")
    assert asked == [False, True]
    long = json.dumps({"prompt": "x" * (MAX_INDEXED_BYTES + 10)}).encode()
    assert len(read_prompt("/v1/completions", long, text=True).text) == MAX_INDEXED_BYTES
    assert read_prompt("/v1/completions", long).text == b""
    assert "ppp" not in repr(prompt("pppp"))


# --- Shadow views


def shadowed(ix: ObservedIndex, policy: str = "prefix-aware") -> Router:
    """Routes with lru; the event views only watch."""
    reg = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in "ab"])
    for i in "ab":
        reg.record_probe(i, True, "test")
    shadows = [CacheView("ab", "in-flight", feed=ix), CacheView("ab", "none", feed=ix), CacheView("ab", "in-flight")]
    return Router(reg, policy, CacheView("ab", "lru", 1000 * BLOCK_BYTES), shadows=shadows)


def test_shadow_views_say_what_they_would_have_done() -> None:
    ix = letters_index()
    r = shadowed(ix)
    cache(ix, "pppp", worker="b")  # b has it, but this gateway never sent it there
    first = pick(r, "ppppq")
    assert (first.worker.id, first.prefix_matched_bytes) == ("a", 0), "the routing view decides"
    assert first.shadow == {
        "events/in-flight": {"matched_bytes": 0, "worker": "b"},
        "events/none": {"matched_bytes": 0, "worker": "b"},
        "none/in-flight": {"matched_bytes": 0, "worker": "a"},
    }
    second = pick(r, "ppppq")
    assert second.worker.id == "a" and second.shadow is not None
    assert second.shadow["events/in-flight"]["matched_bytes"] == 5 * BLOCK_BYTES, "recorded where it really went"
    assert second.shadow["events/none"]["matched_bytes"] == 0
    snapshot = r.snapshot()
    assert snapshot["shadows"] == ["events/in-flight", "events/none", "none/in-flight"]
    a = snapshot["workers"][0]
    assert a["shadow"]["events/in-flight"]["indexed_blocks"] == a["shadow"]["none/in-flight"]["indexed_blocks"] == 5
    assert a["feed"] == {"blocks": 0, "generation": 0, "trusted": True}
    for s in (first, second):
        finish(r, s)
    after = r.snapshot()["workers"][0]["shadow"]
    assert [v["indexed_blocks"] for v in after.values()] == [0, 0, 0]


def test_shadow_views_obey_the_limit() -> None:
    """Without it they would all name b, which is full, and a diversion by the
    limit would look like a disagreement between the views."""
    ix = letters_index()
    r = shadowed(ix)
    r.max_in_flight = 4
    a, b = r.registry.states
    cache(ix, "pppp", worker="b")
    b.in_flight = 4
    s = pick(r, "ppppq")
    assert (s.worker.id, s.route_reason) == ("a", "no_match")
    assert s.shadow is not None and s.shadow["events/none"] == {"matched_bytes": 0, "worker": "a"}, "it would spill"
    a.in_flight = 2
    s = pick(r, "ppppr")
    assert s.worker.id == "a"
    assert s.shadow is not None and s.shadow["events/none"]["worker"] is None, "a is too busy for a spill: rejected"


def test_a_retried_prompt_moves_in_every_view() -> None:
    ix = letters_index()
    r = shadowed(ix)

    def assumed() -> list[dict[str, int]]:
        return [{name: v["indexed_blocks"] for name, v in w["shadow"].items()} for w in r.snapshot()["workers"]]

    here = {"events/in-flight": 4, "events/none": 0, "none/in-flight": 4}
    gone = dict.fromkeys(here, 0)
    first = pick(r, "pppp")
    assert (first.worker.id, assumed()) == ("a", [here, gone])
    ix.restarted("a")  # the reason why it failed
    second = r.pick({"path": "/v1/completions"}, json.dumps({"prompt": "p" * 4 * BLOCK_BYTES}).encode(), ("a",))
    assert isinstance(second, Selection) and (second.worker.id, second.route_reason) == ("b", "retry")
    assert second.shadow is not None and {v["worker"] for v in second.shadow.values()} == {"b"}
    finish(r, first)
    assert assumed() == [gone, here]
    finish(r, second)
    assert assumed() == [gone, gone]


def test_each_view_releases_by_its_own_idea_of_the_process() -> None:
    """Only a view with a feed hears about a restart. The other one must still
    let go of prompts recorded before and after it."""
    ix = letters_index()
    r = shadowed(ix)
    old = pick(r, "pppp")
    ix.restarted("a")
    new = pick(r, "pppp")
    assert (old.worker.id, new.worker.id, old.generation, new.generation) == ("a", "a", 0, 1)
    for s in (old, new):
        finish(r, s)
    assert [v["indexed_blocks"] for v in r.snapshot()["workers"][0]["shadow"].values()] == [0, 0, 0]


@pytest.mark.parametrize("broken", ["match", "record", "release"])
def test_a_shadow_view_that_fails_is_switched_off_and_costs_nothing(caplog, broken: str) -> None:
    r = shadowed(letters_index())

    def fail(*args: object) -> None:
        raise RuntimeError("secret prompt")

    setattr(r.shadows[1], broken, fail)
    s = pick(r, "pppp")
    assert s.shadow is not None and {"events/in-flight", "none/in-flight"} <= s.shadow.keys(), "the others go on"
    finish(r, s)
    assert r.snapshot()["workers"][0]["shadow"]["none/in-flight"]["indexed_blocks"] == 0
    assert s.worker.id == "a" and r.registry.states[0].in_flight == 0
    assert r.snapshot()["shadows"] == ["events/in-flight", "none/in-flight"]
    [record] = [x for x in caplog.records if x.name == "gateway.router"]
    assert record.fields == {"view": "events/none", "error": "RuntimeError"}  # type: ignore[attr-defined]


def test_shadow_views_work_without_a_routing_view() -> None:
    ix = letters_index()
    reg = Registry([Worker("a", httpx.URL("http://a"))])
    reg.record_probe("a", True, "test")
    r = Router(reg, "least-request", shadows=[CacheView(["a"], "in-flight", feed=ix)])
    s = pick(r, "pppp")
    assert s.prompt_bytes is None and s.shadow == {"events/in-flight": {"matched_bytes": 0, "worker": "a"}}
    again = pick(r, "pppp")
    assert again.shadow == {"events/in-flight": {"matched_bytes": 4 * BLOCK_BYTES, "worker": "a"}}
    finish(r, again)
    finish(r, s)
    assert r.snapshot()["workers"][0]["shadow"]["events/in-flight"]["indexed_blocks"] == 0


def test_an_lru_shadow_forgets_a_worker_that_went_down() -> None:
    """As the routing view does (docs/decisions/0006)."""
    reg = Registry([Worker("a", httpx.URL("http://a"))])
    reg.record_probe("a", True, "test")
    r = Router(reg, "least-request", shadows=[CacheView(["a"], "lru", 100 * BLOCK_BYTES)])
    finish(r, pick(r, "pppp"))
    for ok in (False, False, False, True):
        reg.record_probe("a", ok, "test")
    assert pick(r, "pppp").shadow == {"none/lru": {"matched_bytes": 0, "worker": "a"}}


def test_the_snapshot_shows_each_workers_own_feed() -> None:
    ix = letters_index()
    r = shadowed(ix)
    cache(ix, "pppp", worker="b")
    assert [w["feed"]["blocks"] for w in r.snapshot()["workers"]] == [0, 4]
    ix.note("b", last_seq=7)
    ix.restarted("b")
    assert "last_seq" not in r.snapshot()["workers"][1]["feed"], "that was the old process"


def test_views_must_share_one_feed() -> None:
    reg = Registry([Worker("a", httpx.URL("http://a"))])
    views = [CacheView(["a"], "none", feed=ObservedIndex(["a"], {})) for _ in range(2)]
    with pytest.raises(ValueError, match="share one feed"):
        Router(reg, "least-request", shadows=views)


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
        ({"decoder": {"type": "Sequence", "decoders": [{"type": "Fuse"}]}}, "do not stand for bytes"),
    ],
)
def test_a_tokenizer_that_could_never_match_is_refused(tmp_path, changes, problem) -> None:
    with pytest.raises(ValueError, match=problem):
        load_token_bytes(tokenizer(tmp_path, **changes))


END = {"type": "TemplateProcessing", "single": [{"Sequence": {"id": "A"}}, {"SpecialToken": {"id": "</s>"}}]}


@pytest.mark.parametrize(
    "changes",
    [
        {"post_processor": END},
        {"added_tokens": None},
        {"decoder": {"type": "Sequence", "decoders": [{"type": "Fuse"}, {"type": "ByteLevel"}]}},
    ],
    ids=["end-token", "no-added-tokens", "nested-decoder"],
)
def test_other_byte_level_tokenizers_are_accepted(tmp_path, changes) -> None:
    assert load_token_bytes(tokenizer(tmp_path, **changes))[1] == b" b"


def test_an_unreadable_tokenizer_is_refused(tmp_path) -> None:
    (tmp_path / "bad.json").write_text("{")
    for name in ("bad.json", "missing.json"):
        with pytest.raises(ValueError, match="cannot read the tokenizer"):
            load_token_bytes(tmp_path / name)
