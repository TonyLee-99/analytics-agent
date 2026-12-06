"""Deleting a document purges the persistent model-cache copies of prompts that contained it, also after a
restart (reviewed gap, round 3): the doc -> cache-key map was memory-only while the responses persist on
disk, so a restarted process could not find them."""

from analytics_agent.copilot.copilot import Copilot
from analytics_agent.llm.cache import DiskCache

from .helpers import mock_llm, small_copilot


def _llm(root):
    llm = mock_llm(route="docs", answer="DWM tracks water quality [S1].")
    llm.cache = DiskCache(root)
    return llm


def _cache_files(root):
    return sorted(p for p in root.rglob("*.json"))


def test_cache_purge_survives_a_restart(tmp_path):
    root = tmp_path / "llm"
    cp = small_copilot(tmp_path, llm=_llm(root), purge_llm_on_delete=True, use_cache=False, lag_s=0)
    cp.ask("priya", "What does DWM say about water quality?")
    keys = cp.llm_deps.get("dwm-1")
    assert keys, "the answer prompt contained dwm-1"
    for k in keys:  # the responses as the caching client would have stored them
        cp.llm.cache.put(k, {"text": "cached"})
    assert _cache_files(root)

    # restart: a new process with no memory of what it answered before
    dep = cp.dep
    dep.index.on_purge.remove(cp._purge_llm_for_doc)
    fresh = Copilot(dep, llm=_llm(root), purge_llm_on_delete=True, use_cache=False, trace_path=None)
    assert fresh.llm_deps.get("dwm-1") == keys  # loaded from the durable index
    dep.clock.t += 1
    dep.source.delete("dwm-1")
    dep.index.sync()
    assert _cache_files(root) == [], "a cached response containing the deleted document survived the restart"
    assert sorted(keys) == sorted(fresh.purged_llm_keys)

    # a third process does not resurrect the purged dependencies
    dep.index.on_purge.remove(fresh._purge_llm_for_doc)
    again = Copilot(dep, llm=_llm(root), purge_llm_on_delete=True, use_cache=False, trace_path=None)
    assert "dwm-1" not in again.llm_deps


def test_cache_purge_sees_dependencies_written_by_another_worker(tmp_path):
    root = tmp_path / "llm"
    worker_a = small_copilot(tmp_path, llm=_llm(root), purge_llm_on_delete=True, use_cache=False, lag_s=0)
    worker_b = Copilot(worker_a.dep, llm=_llm(root), purge_llm_on_delete=True, use_cache=False, trace_path=None)
    worker_a.dep.index.on_purge.remove(worker_a._purge_llm_for_doc)  # only worker B handles the deletion
    worker_a.ask("priya", "What does DWM say about water quality?")
    for k in worker_a.llm_deps["dwm-1"]:
        worker_a.llm.cache.put(k, {"text": "cached"})
    worker_b.dep.clock.t += 1
    worker_b.dep.source.delete("dwm-1")
    worker_b.dep.index.sync()
    assert _cache_files(root) == []


def test_cache_index_is_off_without_purging(tmp_path):
    root = tmp_path / "llm"
    cp = small_copilot(tmp_path, llm=_llm(root), use_cache=False)
    cp.ask("priya", "What does DWM say about water quality?")
    assert not (root / "doc_deps.jsonl").exists()  # eval and replay runs never write next to the cache
