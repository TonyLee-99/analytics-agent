"""Agent arm: the model chooses tools step by step instead of the fixed plan -> retrieve/SQL -> answer pipeline.

Same permission machinery as the pipeline, all in code the model cannot skip:
- search_documents goes through the same Retriever (ACL filter before ranking, live recheck);
- query_metrics / run_sql go through the same `_sql_path` (department scope from the compiled query, metric
  conflict check, SQL guard, Postgres role of the asker under RLS);
- `answer` goes through the same `_deliver` (output contract, citations, delivery-time re-authorisation).
The loop is bounded (MAX_STEPS model calls) and a malformed call or a tool error is shown to the model once per
step so it can repair the call. Running out of steps is an error answer, never an unchecked one.
"""

from __future__ import annotations

import json
from typing import Any

from analytics_agent.copilot import prompts as P
from analytics_agent.copilot.copilot import (
    DATA_END,
    REFUSAL_RE,
    TAG_RE,
    UNGROUNDED,
    Answer,
    Copilot,
    fence,
    parse_json,
)
from analytics_agent.copilot.settings import WINDOW_START
from analytics_agent.tracing import Trace

MAX_STEPS = 6
TOOLS = ("search_documents", "query_metrics", "run_sql", "answer")
OBS_LIMIT = 6000  # characters of one tool result shown back to the model


class AgentCopilot(Copilot):
    max_steps = MAX_STEPS

    def _answer(self, trace: Trace, t0: float, user_id: str, user: dict, question: str,
                live_depts: frozenset[str]) -> Answer:
        trace.attrs["route"] = "agent"
        ans = Answer("answered", "", route="agent")
        tag_map: dict[str, dict[str, Any]] = {}
        notices: list[str] = []
        transcript: list[str] = []
        steps: list[dict[str, Any]] = []
        system = P.AGENT_SYSTEM.replace("{max_steps}", str(self.max_steps))
        for step in range(1, self.max_steps + 1):
            prompt = P.AGENT_PROMPT.format(
                window_start=WINDOW_START, window_end=DATA_END, catalog=self._catalog(), user_name=user["name"],
                user_title=user["title"], user_depts=", ".join(sorted(live_depts)) or "none",
                question=fence(question), transcript="\n\n".join(transcript), step=step, max_steps=self.max_steps)
            r = self._llm(trace, f"agent_step_{step}", system, prompt)
            self._track_llm_deps(ans.doc_deps, system, prompt)
            call = parse_json(r.text) or {}
            tool = call.get("tool")
            raw_args = call.get("args")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            steps.append({"step": step, "tool": tool if tool in TOOLS else "invalid"})
            if tool == "answer":
                text = str(args.get("text") or "").strip()
                bad = {m for m in TAG_RE.findall(text) if m not in tag_map}
                evidence = bool(tag_map or ans.rows or ans.sql)
                problem = ("cited tags that were not given: " + ", ".join(f"[S{b}]" for b in sorted(bad))) if bad \
                    else ("the answer is empty" if not text else
                          "no evidence was gathered: search the documents or query the data first, or say that "
                          "you could not find it" if not evidence and not REFUSAL_RE.search(text) else
                          "documents were used but no statement cites a tag" if tag_map
                          and self._uncited(text, tag_map) else "")
                if problem and step < self.max_steps:
                    steps[-1]["rejected"] = problem
                    transcript.append(self._turn(step, call, f"ERROR: answer not accepted: {problem}. "
                                                            "Call answer again."))
                    continue
                if problem:
                    text, ans.status = UNGROUNDED, "error"
                trace.attrs["agent_steps"] = steps
                return self._deliver(trace, t0, user_id, ans, text, tag_map, notices, "agent")
            obs = self._run_tool(trace, user_id, question, tool, args, live_depts, ans, tag_map, notices)
            if ans.status == "clarify":
                trace.attrs["agent_steps"] = steps
                return self._finish(ans, trace, t0)
            transcript.append(self._turn(step, call, obs))
        trace.attrs["agent_steps"] = steps
        trace.attrs["error_type"] = "AgentStepLimit"
        return self._finish(Answer("error", f"I could not finish this answer within {self.max_steps} steps, so "
                                            f"nothing was shared. Reference: {trace.trace_id}", route="agent"),
                            trace, t0, store=False)

    @staticmethod
    def _turn(step: int, call: dict, obs: str) -> str:
        return (f"Step {step} call: {json.dumps(call, ensure_ascii=False)[:1500]}\n"
                f"<tool_result>\n{obs[:OBS_LIMIT]}\n</tool_result>")

    def _run_tool(self, trace: Trace, user_id: str, question: str, tool: Any, args: dict, live_depts: frozenset[str],
                  ans: Answer, tag_map: dict[str, dict[str, Any]], notices: list[str]) -> str:
        if tool == "search_documents":
            query = str(args.get("query") or question)
            with trace.span("retrieve") as s:
                res = self.dep.retriever.search(user_id, query, k=self.k)
                s.attrs.update({"n_allowed_chunks": res.n_allowed_chunks, "n_total_chunks": res.n_total_chunks,
                                "dropped_by_recheck": res.dropped_by_recheck,
                                "hits": [{"chunk_id": h.chunk.chunk_id, "doc_id": h.chunk.doc_id,
                                          "score": round(h.score, 5)} for h in res.hits]})
            parts = []
            known = {v["chunk_id"]: k for k, v in tag_map.items()}
            for h in res.hits:
                c = h.chunk
                n = known.get(c.chunk_id)
                if n is None:
                    n = str(len(tag_map) + 1)
                    tag_map[n] = {"tag": f"S{n}", "doc_id": c.doc_id, "chunk_id": c.chunk_id, "title": c.title,
                                  "url": c.url, "start": c.start, "end": c.end, "doc_version": c.doc_version}
                    ans.doc_deps[c.doc_id] = h.validated_version or c.doc_version
                parts.append(f"[S{n}] {fence(c.title)} ({c.url})\n{fence(c.text)}")
            return "\n\n".join(parts) if parts else "No documents this user can read match that query."
        if tool in ("query_metrics", "run_sql"):
            plan = ({"metric_query": args.get("metric_query") if isinstance(args.get("metric_query"), dict) else args,
                     "raw_sql": None} if tool == "query_metrics" else {"metric_query": None, "raw_sql": args.get("sql")})
            plan["departments_requested"] = []
            before = len(notices)
            data = self._sql_path(trace, user_id, question, plan, live_depts, notices, ans)
            new = notices[before:]
            if data is None:
                return "ERROR: " + (" ".join(new) or "no result")
            return data + ("\nTell the user: " + " ".join(new) if new else "")
        return f"ERROR: unknown or malformed tool call; reply with one JSON object using one of {', '.join(TOOLS)}."
