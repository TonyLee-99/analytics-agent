"""Reviewed bug: shared state written from many Slack/API threads without locks (directory event log, document
source, BM25 LRU) and an answer cache with no size bound."""

import sys
import threading

from analytics_agent.copilot.caches import AnswerCache, CacheEntry
from analytics_agent.copilot.docsource import DocSource
from analytics_agent.copilot.identity import Directory
from analytics_agent.copilot.retrieve import _BM25Cache

from .helpers import small_deployment


def hammer(fn, n_threads=8, n_each=200):
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible so unlocked read-modify-write races show
    try:
        return _hammer(fn, n_threads, n_each)
    finally:
        sys.setswitchinterval(old)


def _hammer(fn, n_threads, n_each):
    errors = []
    start = threading.Barrier(n_threads)

    def run(t):
        start.wait()
        try:
            for i in range(n_each):
                fn(t, i)
        except Exception as e:  # noqa: BLE001 - collected and asserted on below
            errors.append(e)
    ts = [threading.Thread(target=run, args=(t,)) for t in range(n_threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return errors


def test_directory_versions_stay_unique_and_contiguous():
    d = Directory.from_config()
    base = len(d.events)
    errs = hammer(lambda t, i: d.add_member("dept-cdot", "maria") if i % 2 else d.remove_member("dept-cdot", "maria"))
    assert not errs
    versions = [e["version"] for e in d.events]
    assert versions == list(range(1, base + 8 * 200 + 1))
    assert d.state.version == versions[-1]


def test_doc_source_versions_stay_unique():
    s = DocSource()
    s.upsert("x", "t", "u", "text", frozenset({"group:all-staff"}))
    errs = hammer(lambda t, i: s.set_acl("x", frozenset({f"group:g{t}"})))
    assert not errs and s.docs["x"].version == 1 + 8 * 200
    assert [e["seq"] for e in s.events] == list(range(1, 2 + 8 * 200))


def test_bm25_cache_under_concurrent_readers(tmp_path):
    _, _, _, ix = small_deployment(tmp_path)
    ids = sorted(ix.chunks)
    c = _BM25Cache(size=3)
    errs = hammer(lambda t, i: c.get(ids[: 1 + (t + i) % len(ids)], ix.chunks), n_each=50)
    assert not errs and len(c.data) <= 3


def test_answer_cache_is_bounded(tmp_path):
    _, d, s, _ = small_deployment(tmp_path)
    cache = AnswerCache(d, s, "p", max_entries=100)
    fp = d.state.fingerprint("maria")
    errs = hammer(lambda t, i: cache.put(CacheEntry("maria", f"question {t} {i}", {}, fp, {}, frozenset(), "p")),
                  n_each=100)
    assert not errs and len(cache.entries) == 100
    cache.put(CacheEntry("maria", "latest", {}, fp, {}, frozenset(), "p"))
    first = next(iter(cache.entries))
    assert cache.get("maria", "latest") is not None and len(cache.entries) == 100
    cache.get(*first)  # a hit refreshes recency, so the entry survives the next insert
    cache.put(CacheEntry("maria", "one more", {}, fp, {}, frozenset(), "p"))
    assert first in cache.entries


def test_disk_cache_concurrent_writes_of_one_key(tmp_path):
    """Reviewed bug (round 2): every writer of a key used the same <key>.tmp, so two analysts asking the same
    question at once got FileNotFoundError after the model call had succeeded."""
    from analytics_agent.llm.cache import DiskCache

    c = DiskCache(tmp_path / "c")
    errs = hammer(lambda t, i: c.put("ab" * 32, {"text": f"{t}-{i}", "pad": "x" * 2000}), n_each=100)
    assert not errs and c.get("ab" * 32)["text"]
    assert not list((tmp_path / "c").rglob("*.tmp"))


def test_directory_readers_during_writes():
    """Reviewed bug (round 2): readers iterated the group and member sets that emit() was mutating
    ('dictionary changed size during iteration')."""
    d = Directory.from_config()

    def step(t, i):
        if t == 0:
            d.add_member("dept-cdot", f"u{i}") if i % 2 else d.remove_member("dept-cdot", f"u{i - 1}")
        else:
            st = d.state
            st.data_departments("maria"), st.principals("maria"), st.fingerprint("maria")
    assert not hammer(step, n_threads=5, n_each=400)
