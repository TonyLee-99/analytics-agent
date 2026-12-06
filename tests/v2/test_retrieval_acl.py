"""P2: filter before ranking; BM25 statistics over the allowed set; query-time recheck closes the lag."""

import rank_bm25

from analytics_agent.copilot.retrieve import Retriever

from .helpers import small_deployment


def test_scorer_only_sees_allowed_chunks(tmp_path, monkeypatch):
    clock, d, s, ix = small_deployment(tmp_path)
    seen = []
    orig = rank_bm25.BM25Okapi.__init__

    def spy(self, corpus, *a, **k):
        seen.append([" ".join(doc) for doc in corpus])
        orig(self, corpus, *a, **k)

    monkeypatch.setattr(rank_bm25.BM25Okapi, "__init__", spy)
    r = Retriever(ix, d, s)
    res = r.search("maria", "pothole crews water gallons rodent")
    allowed_docs = {ix.chunks[c].doc_id for c in res.scored_chunk_ids}
    assert allowed_docs == {"pub-1", "cdot-1"}
    assert seen and all("gallons" not in doc and "rodent" not in doc for doc in seen[0])  # IDF corpus = allowed only
    assert {h.chunk.doc_id for h in res.hits} <= {"pub-1", "cdot-1"}


def test_bm25_scores_do_not_depend_on_restricted_docs(tmp_path):
    _, d, s, ix = small_deployment(tmp_path)
    r = Retriever(ix, d, s)
    before = [(h.chunk.chunk_id, h.bm25_rank) for h in r.search("maria", "pothole crews").hits]
    s.upsert("dwm-2", "x", "u", "pothole pothole pothole crews crews", frozenset({"group:dept-dwm"}))
    ix.sync(now=10**9)
    after = [(h.chunk.chunk_id, h.bm25_rank) for h in r.search("maria", "pothole crews").hits]
    assert before == after


def test_revocation_window_recheck_on_vs_off(tmp_path):
    clock, d, s, ix = small_deployment(tmp_path, lag_s=300)
    clock.t += 5
    d.remove_member("dept-cdot", "maria")
    ix.sync()  # inside the lag: the index still thinks maria is in dept-cdot
    assert "group:dept-cdot" in ix.principals("maria")
    on = Retriever(ix, d, s, recheck=True).search("maria", "pothole crews target")
    off = Retriever(ix, d, s, recheck=False).search("maria", "pothole crews target")
    assert "cdot-1" not in {h.chunk.doc_id for h in on.hits}
    assert any(x["doc_id"] == "cdot-1" and x["reason"] == "acl_denies_live" for x in on.dropped_by_recheck)
    assert "cdot-1" in {h.chunk.doc_id for h in off.hits}  # the window is real without the recheck


def test_deleted_at_source_is_dropped_before_sync(tmp_path):
    clock, d, s, ix = small_deployment(tmp_path)
    clock.t += 5
    s.delete("pub-1")
    ix.sync()
    res = Retriever(ix, d, s).search("maria", "potholes reported 311")
    assert "pub-1" not in {h.chunk.doc_id for h in res.hits}
    assert any(x["reason"] == "deleted_at_source" for x in res.dropped_by_recheck)


def test_unknown_or_inactive_user_gets_nothing(tmp_path):
    _, d, s, ix = small_deployment(tmp_path)
    assert Retriever(ix, d, s).search("tom", "pothole").hits == []
    assert Retriever(ix, d, s).search("nobody", "pothole").hits == []


def test_stale_version_dropped(tmp_path):
    """Reviewed bug: the recheck looked only at existence and ACL, so text replaced at the source (same ACL)
    still reached the model from the lagged index."""
    clock, d, s, ix = small_deployment(tmp_path, lag_s=300)
    clock.t += 5
    old = s.docs["cdot-1"]
    s.upsert("cdot-1", old.title, old.url, "Corrected: pothole crews now target 3 days.", old.acl)
    ix.sync()  # inside the lag: the index still holds the old text
    res = Retriever(ix, d, s).search("maria", "pothole crews target")
    assert all("7 days" not in h.chunk.text for h in res.hits)
    assert any(x["doc_id"] == "cdot-1" and x["reason"] == "stale_text" for x in res.dropped_by_recheck)


def test_acl_only_change_does_not_block_retrieval_or_delivery(tmp_path):
    from .helpers import mock_llm, small_copilot

    cp = small_copilot(tmp_path, llm=mock_llm(answer="CDOT crews are routed in clusters [S1]."))
    s, ix = cp.dep.source, cp.dep.index
    s.set_acl("cdot-1", s.docs["cdot-1"].acl | {"group:all-staff"})
    ix.sync(now=10**9)
    a = cp.ask("maria", "pothole crews target")
    assert a.status == "answered" and "cdot-1" in a.doc_deps


def test_delivery_discards_when_a_document_changes_during_the_answer(tmp_path):
    from .helpers import small_copilot

    cp = small_copilot(tmp_path)
    s = cp.dep.source
    orig = cp.llm.complete

    def edit_during_answer(system, prompt, **kw):
        from analytics_agent.copilot import prompts as P

        if system == P.ANSWER_SYSTEM:
            old = s.docs["pub-1"]
            s.upsert("pub-1", old.title, old.url, "Redacted.", old.acl)
        return orig(system, prompt, **kw)
    cp.llm.complete = edit_during_answer
    a = cp.ask("maria", "how are potholes fixed?")
    assert a.status == "denied" and a.trace["delivery_check"].startswith("doc_changed")


def test_update_right_after_retrieval_is_caught_at_delivery(tmp_path):
    """Reviewed bug (round 2): the dependency was stamped with the source's version at recording time, not the
    one the recheck validated, so an update landing in between was delivered with delivery_check ok."""
    from .helpers import mock_llm, small_copilot

    for arm in ("pipeline", "agent"):
        d = tmp_path / arm
        d.mkdir()
        if arm == "pipeline":
            cp = small_copilot(d, llm=mock_llm())
        else:
            from .test_agent import agent, answer, scripted, search
            cp = agent(d, scripted(search("pothole"), answer("Potholes are patched by CDOT crews [S1].")))
        inner = cp.dep.retriever.search

        def search_then_update(user_id, query, k=6, _inner=inner, _cp=cp):
            res = _inner(user_id, query, k=k)
            for h in res.hits:  # a new version lands after validation, before the version is recorded
                doc = _cp.dep.source.docs[h.chunk.doc_id]
                _cp.dep.source.upsert(doc.doc_id, doc.title, doc.url, doc.text + " Revised.", doc.acl)
            return res
        cp.dep.retriever.search = search_then_update
        a = cp.ask("maria", "how are potholes fixed?")
        assert a.status == "denied", arm
        assert a.trace["delivery_check"].startswith("doc_changed"), arm
