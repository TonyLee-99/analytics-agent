"""Grounding contract (reviewed bug, round 3): an answer with nothing behind it was delivered as `answered`.

Reproduced before the fix: a mixed (docs + data) answer with an invented closure policy and no citation was
delivered although documents were retrieved, and the agent answered an invented policy on its first step
without calling any evidence tool."""

from analytics_agent.copilot.copilot import NOT_FOUND, UNGROUNDED
from analytics_agent.copilot.retrieve import Retrieval

from .helpers import mock_llm, small_copilot
from .test_agent import agent, answer, scripted, search

INVENTED = "City policy requires every request to be closed within one hour."


def test_grounding_mixed_answer_without_citation_is_not_delivered(tmp_path):
    llm = mock_llm(route="both", metric_query={"metrics": ["requests"], "dimensions": [], "filters": []},
                   answer=f"There were 42 requests. {INVENTED}")
    a = small_copilot(tmp_path, llm=llm).ask("maria", "How many requests were there and what is the pothole policy?")
    assert a.status == "error" and a.text == UNGROUNDED and INVENTED not in a.text


def test_grounding_mixed_answer_with_citation_is_delivered(tmp_path):
    llm = mock_llm(route="both", metric_query={"metrics": ["requests"], "dimensions": [], "filters": []},
                   answer="There were 42 requests. Potholes are patched by CDOT crews [S1].")
    a = small_copilot(tmp_path, llm=llm).ask("maria", "How many requests were there and how are potholes fixed?")
    assert a.status == "answered" and a.citations


def test_grounding_docs_answer_with_empty_retrieval_abstains(tmp_path):
    cp = small_copilot(tmp_path, llm=mock_llm(route="docs", answer=INVENTED))
    cp.dep.retriever.search = lambda user, q, k=8: Retrieval([], 0, 0)
    a = cp.ask("maria", "What is the closure policy?")
    assert a.text == NOT_FOUND and a.trace.get("abstained_no_evidence")


def test_grounding_empty_retrieval_keeps_an_honest_not_found(tmp_path):
    cp = small_copilot(tmp_path, llm=mock_llm(route="docs", answer="I could not find that policy."))
    cp.dep.retriever.search = lambda user, q, k=8: Retrieval([], 0, 0)
    a = cp.ask("maria", "What is the closure policy?")
    assert a.text == "I could not find that policy." and not a.trace.get("abstained_no_evidence")


def test_grounding_is_checked_on_the_text_after_scrubbing(tmp_path):
    # the only cited sentence names an internal section, so the output contract removes it
    llm = mock_llm(route="docs", answer=f"{INVENTED} As the SOURCES section says [S1].")
    a = small_copilot(tmp_path, llm=llm).ask("maria", "How are potholes fixed?")
    assert a.status == "error" and a.text == UNGROUNDED and a.trace.get("uncited_after_scrub")


def test_grounding_agent_cannot_answer_without_evidence(tmp_path):
    cp = agent(tmp_path, scripted(answer(INVENTED)))
    a = cp.ask("maria", "What is the closure policy?")
    assert a.status == "error" and a.text == UNGROUNDED
    assert all(s.get("rejected", "").startswith("no evidence") for s in a.trace["agent_steps"][:-1])


def test_grounding_agent_may_say_it_found_nothing_without_a_tool(tmp_path):
    cp = agent(tmp_path, scripted(answer("I could not find that in the documents or data you can access.")))
    assert cp.ask("maria", "What is the closure policy?").status == "answered"


def test_grounding_agent_mixed_answer_must_cite_its_documents(tmp_path):
    run = {"tool": "query_metrics", "args": {"metric_query": {"metrics": ["requests"], "dimensions": [],
                                                              "filters": []}}}
    cp = agent(tmp_path, scripted(search("pothole crews"), run, answer(f"There were 42 requests. {INVENTED}"),
                                  answer("There were 42 requests. Potholes are patched by CDOT crews [S1].")))
    a = cp.ask("maria", "How many requests and how are potholes fixed?")
    assert a.status == "answered" and a.citations
    assert any("no statement cites" in s.get("rejected", "") for s in a.trace["agent_steps"])
