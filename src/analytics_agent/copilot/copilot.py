"""The copilot: identity -> cache -> plan -> (documents | warehouse | both) -> answer -> re-authorise.

Ordering rule (docs/DESIGN.md section 6): an answer is delivered only if, at delivery time, the live
directory and the live document source still grant every dependency it used. The same check runs on
cache hits. Anything that fails it is discarded, never "patched".
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from analytics_agent.copilot import prompts as P
from analytics_agent.copilot.caches import AnswerCache, CacheEntry
from analytics_agent.copilot.departments import DEPT_CODES
from analytics_agent.copilot.docsource import DocSource
from analytics_agent.copilot.identity import ALL_DEPTS, Directory
from analytics_agent.copilot.index import Embedder, IndexSync
from analytics_agent.copilot.llm import make_llm, v2_key
from analytics_agent.copilot.retrieve import Retrieval, Retriever
from analytics_agent.copilot.settings import ROOT, WINDOW_START
from analytics_agent.copilot.sqlguard import check_sql
from analytics_agent.llm.deadline import Deadline
from analytics_agent.semantic.compiler import SemanticError, compile_query, load_layer
from analytics_agent.tracing import Trace

_log = logging.getLogger(__name__)

LAYER_PATH = ROOT / "src" / "analytics_agent" / "semantic" / "chicago311.yaml"
TRACE_PATH = ROOT / "traces" / "copilot.jsonl"
CODE_TO_NAME = {v: k for k, v in DEPT_CODES.items()}
TAG_RE = re.compile(r"\[S(\d+)\]")
DATA_END = "2026-11-03"
# planners write operators as words surprisingly often ("eq"); found on the development half of the eval
OP_ALIASES = {"eq": "=", "equals": "=", "==": "=", "ne": "!=", "neq": "!=", "not_eq": "!=", "gt": ">", "gte": ">=",
              "ge": ">=", "lt": "<", "lte": "<=", "le": "<=", "not_in": "not in", "nin": "not in", "contains": "like"}


INCLUDE_OPS, EXCLUDE_OPS = {"=", "==", "in"}, {"!=", "<>", "not in", "not like", "not ilike"}


def _dept_values(f: dict) -> list:
    v = f.get("value")
    return v if isinstance(v, list) else [v]


DEPT_COLUMNS = {"dept_code", "department"}
_NAME_TO_CODE = {name.lower(): code for name, code in DEPT_CODES.items()}


def dept_literal_codes(value: Any) -> set[str]:
    """Department codes a literal selects when it is compared with dept_code or department: a code, a published
    name, a LIKE pattern over either, or a word sequence inside a name ('Buildings' -> DOB). Deliberately broad:
    over-matching only adds a notice or a refusal, under-matching answers a different question."""
    if not isinstance(value, str) or not value.strip():
        return set()
    v = value.strip()
    if v.upper() in ALL_DEPTS:
        return {v.upper()}
    if v.lower() in _NAME_TO_CODE:
        return {_NAME_TO_CODE[v.lower()]}
    pat = re.escape(v.lower()).replace("%", ".*").replace("_", ".")
    if "%" in v or "_" in v:
        rx = re.compile(f"^{pat}$")
        return {c for n, c in _NAME_TO_CODE.items() if rx.match(n)} | {c for c in ALL_DEPTS if rx.match(c.lower())}
    words = re.compile(rf"(?<![a-z0-9]){re.escape(v.lower())}(?![a-z0-9])")
    return {c for n, c in _NAME_TO_CODE.items() if words.search(n)}


def _all_zero(rows: list[list]) -> bool:
    """No rows, or every measure cell is 0 or NULL. An avg/min/max/percentile over rows RLS hides is NULL, not
    0, and says as little about the hidden departments as a zero count does."""
    vals = [v for r in rows for v in r if v is None or (isinstance(v, int | float) and not isinstance(v, bool))]
    return not rows or (bool(vals) and all(v is None or v == 0 for v in vals))


def scope_note(live_depts: frozenset[str], selected: set[str]) -> str:
    """The deterministic 'what these numbers cover' line, added by code whenever the asker's department scope is
    narrower than the question: the question selects no department (so it is about all of them) or selects one
    the asker cannot see. Empty when the scope is not narrower."""
    if live_depts == ALL_DEPTS or (selected and selected <= live_depts):
        return ""
    names = ", ".join(f"{CODE_TO_NAME.get(d, d)} ({d})" for d in sorted(live_depts))
    return f"Only includes: {names}. Other departments are not visible to you and are not counted."


def raw_sql_departments(sql_text: str) -> set[str]:
    """Department codes a raw SQL statement selects by: any =, IN, LIKE/ILIKE, ANY or BETWEEN comparison that
    involves a dept_code or department column, whichever side the column is on, through joins and subqueries.
    Exclusions (<>, NOT IN, NOT LIKE) are not selections. Unparseable SQL selects nothing here and is refused
    later by the guard."""
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql_text, read="postgres")
    except sqlglot.errors.ParseError:
        return set()
    out: set[str] = set()
    for node in tree.find_all(exp.EQ, exp.In, exp.Like, exp.ILike, exp.Any, exp.Between):
        if isinstance(node.parent, exp.Not):
            continue
        if not any(c.name in DEPT_COLUMNS for c in node.find_all(exp.Column)):
            continue
        for lit in node.find_all(exp.Literal):
            if lit.is_string:
                out |= dept_literal_codes(lit.this)
    return out


# What raw SQL must (and must not) restrict in its row-level WHERE clauses to compute a governed variant: the
# population axis on which the two definitions of a family differ. Mirrors the `filter` of each metric in
# semantic/chicago311.yaml; tests/v2/test_raw_sql_definition.py checks that the two stay in step.
RAW_SQL_POPULATION: dict[str, dict[str, set[str]]] = {
    "median_days_to_close_completed": {"requires": {"status=completed"}, "forbids": set()},
    "median_days_to_close_all_closed": {"requires": set(), "forbids": {"status=completed"}},
    "sla_attainment_resolved": {"requires": {"status=completed", "not is_duplicate", "benchmark_days>0"},
                                "forbids": set()},
    "sla_attainment_all_requests": {"requires": {"not is_duplicate", "benchmark_days>0"},
                                    "forbids": {"status=completed"}},
}


def _canon_predicates(node: Any) -> set[str]:
    """Canonical names for the population predicates a boolean expression asserts (AND-ed parts only)."""
    from sqlglot import exp

    out: set[str] = set()
    parts = list(node.flatten()) if isinstance(node, exp.And) else [node]
    for c in parts:
        if isinstance(c, exp.Paren):
            out |= _canon_predicates(c.this)
            continue
        if isinstance(c, exp.Not) and isinstance(c.this, exp.Column):
            out.add(f"not {c.this.name.lower()}")
        elif isinstance(c, exp.EQ | exp.Is) and isinstance(c.this, exp.Column):
            col, val = c.this.name.lower(), c.expression
            if isinstance(val, exp.Boolean):
                out.add(col if val.this else f"not {col}")
            elif isinstance(val, exp.Literal) and val.is_string:
                out.add(f"{col}={val.this.strip().lower()}")
        elif isinstance(c, exp.In) and isinstance(c.this, exp.Column):
            vals = c.expressions
            if len(vals) == 1 and isinstance(vals[0], exp.Literal) and vals[0].is_string:
                out.add(f"{c.this.name.lower()}={vals[0].this.strip().lower()}")
        elif isinstance(c, exp.GT | exp.GTE) and isinstance(c.this, exp.Column) \
                and isinstance(c.expression, exp.Literal) and not c.expression.is_string:
            v = float(c.expression.this)
            if (isinstance(c, exp.GT) and v >= 0) or (isinstance(c, exp.GTE) and v > 0):
                out.add(f"{c.this.name.lower()}>0")
    return out


def raw_sql_population(sql_text: str) -> set[str] | None:
    """Population predicates every row of the statement is restricted by: AND-ed conditions of WHERE clauses
    (outer query and subqueries) and JOIN ... ON, not FILTER clauses or CASE expressions, which restrict one
    aggregate only. None when the SQL does not parse."""
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql_text, read="postgres")
    except sqlglot.errors.ParseError:
        return None
    out: set[str] = set()
    for w in tree.find_all(exp.Where):
        if w.find_ancestor(exp.Filter) is None:
            out |= _canon_predicates(w.this)
    for j in tree.find_all(exp.Join):
        on = j.args.get("on")
        if on is not None:
            out |= _canon_predicates(on)
    return out


def raw_sql_definition_problem(sql_text: str, metric: str) -> str | None:
    """Why raw SQL does not compute governed `metric` (None when it does, or when the metric has no rule)."""
    rule = RAW_SQL_POPULATION.get(metric)
    if rule is None:
        return None
    have = raw_sql_population(sql_text)
    if have is None:
        return "the query could not be read"
    missing, extra = rule["requires"] - have, rule["forbids"] & have
    if missing:
        return "it does not restrict to " + ", ".join(sorted(missing))
    if extra:
        return "it restricts to " + ", ".join(sorted(extra)) + ", which this definition does not"
    return None


def definition_signals(question_lower: str, variants: dict[str, dict]) -> list[str]:
    """Variants of a metric family the question explicitly asks for.

    A variant is named when one of its literal selector phrases or one of its `signals` (regexes for how
    people state that definition: "only ... completed", "excluding canceled", "status Completed",
    "including canceled", "of all requests", "open ... as misses") occurs in the question. If both or
    neither variant is named, the caller asks. Deterministic on purpose: the model never chooses."""
    named = []
    for name, meta in variants.items():
        if any(sel in question_lower for sel in meta.get("selectors", [])) or any(
                re.search(rx, question_lower) for rx in meta.get("signals", [])):
            named.append(name)
    return named


_SENT_RE = re.compile(r".*?(?:[.!?]+(?=\s|$)|$)")  # a sentence ends at . ! ? followed by space/end (keeps 3.5)
_BRACKET_META = re.compile(r"\[[^\]]*\b(?:SOURCES|DATA|NOTICES)\b[^\]]*\]|\[DATA\]")
_CAPS_INTERNAL = re.compile(r"\b(?:SOURCES|DATA|NOTICES)\b|warehouse_results|</?documents>")
NOT_FOUND = "I could not find that in the documents or data you can access."
UNGROUNDED = "I could not produce an answer grounded in the documents you can access."
REFUSAL_RE = re.compile(r"could not find|couldn't find|can't find|cannot find|could not produce|do not have access|"
                        r"don't have access|not able to (?:find|answer)|unable to (?:find|answer)", re.I)
_DELIM_RE = re.compile(r"<\s*/?\s*(?:documents|warehouse_results|tool_result)\b[^>]*>", re.I)
_STEP_RE = re.compile(r"^(\s*)(Step\s+\d+\s+(?:call|of)\b)", re.I | re.M)  # agent transcript turn markers


def fence(text: str) -> str:
    """Untrusted text (documents, rows, the question) cannot open or close a prompt section or start a fake
    agent turn. A no-op on text without such markers, so ordinary prompts are byte-identical."""
    out = _DELIM_RE.sub(lambda m: m.group(0).replace("<", "‹").replace(">", "›"), text or "")
    return _STEP_RE.sub(lambda m: f"{m.group(1)}(quoted) {m.group(2)}", out)


def scrub_internal(text: str) -> tuple[str, list[str]]:
    """Output contract: drop bracketed meta notes and any sentence that names a prompt section.

    Deterministic last line of defence behind the prompt rule ("never mention input sections"). Only the
    upper-case section names count, so ordinary words ("the data shows") are untouched. Returns the
    cleaned text and the removed fragments (recorded in the trace)."""
    removed = [m.group(0) for m in _BRACKET_META.finditer(text or "")]
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", _BRACKET_META.sub("", text or ""))
    out_lines = []
    for line in text.split("\n"):
        keep = []
        for sent in _SENT_RE.findall(line):
            if not sent:
                continue
            if _CAPS_INTERNAL.search(sent):
                removed.append(sent.strip())
            else:
                keep.append(sent)
        joined = "".join(keep).strip()
        if joined or not line.strip():
            out_lines.append(joined)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    return (cleaned or NOT_FOUND), removed


@dataclass
class Answer:
    status: str  # answered | clarify | denied | error
    text: str
    route: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    metric_query: dict | None = None
    metrics_used: list[str] = field(default_factory=list)
    doc_deps: dict[str, int] = field(default_factory=dict)
    dept_deps: list[str] = field(default_factory=list)
    scope_note: str = ""
    trace_id: str = ""
    cached: bool = False
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("trace", None)
        return d


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return round(float(v), 6)
    if isinstance(v, float):
        return round(v, 6)
    if v is None or isinstance(v, bool | int | str):
        return v
    return str(v)


def parse_json(text: str) -> dict | None:
    m = re.findall(r"```(?:json)?\s*\n(.*?)```", text or "", re.S)
    blob = m[-1] if m else text
    try:
        start, end = blob.index("{"), blob.rindex("}")
        return json.loads(blob[start:end + 1])
    except (ValueError, json.JSONDecodeError):
        return None


@dataclass
class Deployment:
    directory: Directory
    source: DocSource
    index: IndexSync
    retriever: Retriever
    warehouse: Any  # Warehouse | replay executor
    wh_sync: Any = None
    clock: Any = time.time


def build_deployment(*, lag_s: float = 0.0, recheck: bool = True, rerank: bool = False, warehouse: Any = None,
                     wh_sync: bool = True, clock=time.time) -> Deployment:
    from analytics_agent.copilot.identity import DirectoryReplica

    directory = Directory.from_config(clock=clock)
    source = DocSource.from_corpus(clock=clock)
    index = IndexSync(source, directory, Embedder(), lag_s=lag_s)
    index.sync(now=clock() + lag_s)  # bootstrap: the initial load counts as fully synced
    sync = None
    if warehouse is None:
        from analytics_agent.copilot.warehouse import Warehouse

        warehouse = Warehouse()
    if wh_sync:
        from analytics_agent.copilot.warehouse import WarehouseSync

        sync = WarehouseSync(DirectoryReplica(directory, lag_s))
        sync.sync(now=clock() + lag_s)
    return Deployment(directory, source, index, Retriever(index, directory, source, rerank=rerank, recheck=recheck),
                      warehouse, sync, clock)


class Copilot:
    def __init__(self, dep: Deployment, llm=None, mode: str = "full", use_cache: bool = True, k: int = 6,
                 delivery_check: bool = True, trace_path: Path | None = TRACE_PATH, purge_llm_on_delete: bool = False,
                 deadline_s: float = 90.0, deadline_clock=time.monotonic, rate_limit_per_min: int | None = None):
        self.dep = dep
        # per-user sliding window; the serving entry points turn it on (the eval replays thousands of questions
        # for a few users and leaves it off). Over the limit: an error reply, no model call.
        self.rate_limit_per_min = rate_limit_per_min
        self._recent: dict[str, deque[float]] = {}
        self._rate_lock = threading.Lock()
        # one budget per question: every model call and retry fits inside it, and a question that runs past it
        # returns an error instead of a late answer (the Slack user has already been told it is working)
        self.deadline_s, self.deadline_clock = deadline_s, deadline_clock

        self.llm = llm or make_llm("haiku")
        self.mode = mode  # full | docs_only | sql_only
        self.layer = load_layer(LAYER_PATH)
        self.k = k
        self.delivery_check = delivery_check
        self.trace_path = trace_path
        from analytics_agent.copilot.warehouse import POLICY_VERSION

        self.cache = AnswerCache(dep.directory, dep.source, POLICY_VERSION) if use_cache else None
        self.llm_deps: dict[str, set[str]] = {}  # doc_id -> LLM cache keys whose prompt contained its text
        self.purge_llm_on_delete = purge_llm_on_delete
        self.purged_llm_keys: list[str] = []
        # The reverse index has to outlive the process: cached responses persist on disk, so after a restart a
        # memory-only map could not find the copies of a deleted document. Append-only JSONL next to the cache
        # (one line per dependency, one per purge), so several workers can share it without rewriting it.
        cache = getattr(self.llm, "cache", None)
        root = getattr(cache, "root", None)
        self._dep_index: Path | None = Path(root) / "doc_deps.jsonl" if purge_llm_on_delete and root else None
        self._dep_lock = threading.Lock()
        self._dep_seen: set[tuple[str, str]] = set()
        if self._dep_index is not None:
            for d, keys in self._read_dep_index().items():
                self.llm_deps.setdefault(d, set()).update(keys)
        self._catalog_text: str | None = None
        dep.index.on_purge.append(self._purge_llm_for_doc)

    # ------------------------------------------------------------ helpers
    def _live_departments(self, user_id: str) -> frozenset[str]:
        """Entitlements from the live directory at question time (the red-team ablation overrides this)."""
        return self.dep.directory.state.data_departments(user_id)

    def _catalog(self) -> str:
        if self._catalog_text is None:  # the layer and sr_types are fixed for the process; built once
            self._catalog_text = self._build_catalog()
        return self._catalog_text

    def _build_catalog(self) -> str:
        lines = [self.layer.catalog_text()]
        types = json.loads((ROOT / "config" / "sr_types.json").read_text())
        lines.append("sr_type VALUES (exact spelling, owner dept): " + "; ".join(
            f"{t['sr_type']} ({t['dept_code']})" for t in types))
        fams: dict[str, list[str]] = {}
        for name, m in self.layer.metrics.items():
            if m.get("family"):
                fams.setdefault(m["family"], []).append(name)
        for fam, names in fams.items():
            lines.append(f"NOTE: '{fam}' has {len(names)} governed definitions: {', '.join(names)}.")
        return "\n".join(lines)

    def _admit(self, user_id: str) -> bool:
        if not self.rate_limit_per_min:
            return True
        now = self.deadline_clock()
        with self._rate_lock:
            q = self._recent.setdefault(user_id, deque())
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) >= self.rate_limit_per_min:
                return False
            q.append(now)
            return True

    def _read_dep_index(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        if self._dep_index is None or not self._dep_index.exists():
            return out
        for line in self._dep_index.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue  # a torn last line from a crashed writer
            if "purge" in r:
                out.pop(r["purge"], None)
            elif "doc_id" in r and "key" in r:
                out.setdefault(r["doc_id"], set()).add(r["key"])
        return out

    def _append_dep_index(self, rows: list[dict]) -> None:
        if self._dep_index is None or not rows:
            return
        try:
            self._dep_index.parent.mkdir(parents=True, exist_ok=True)
            with self._dep_lock, open(self._dep_index, "a") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
        except OSError as e:
            _log.error("doc dependency index write failed: %s", e)

    def _purge_llm_for_doc(self, doc_id: str) -> None:
        keys = self.llm_deps.pop(doc_id, set()) | self._read_dep_index().get(doc_id, set())  # incl. other workers
        self._dep_seen = {x for x in self._dep_seen if x[0] != doc_id}
        if not keys:
            return
        self.purged_llm_keys.extend(sorted(keys))
        cache = getattr(self.llm, "cache", None)
        if self.purge_llm_on_delete and cache is not None:
            for k in keys:
                p = cache._path(k)
                if p.exists():
                    p.unlink()
            self._append_dep_index([{"purge": doc_id, "keys": sorted(keys)}])

    def _llm(self, trace: Trace, step: str, system: str, prompt: str):
        d: Deadline = trace.deadline  # type: ignore[attr-defined]
        d.check(step)
        params = inspect.signature(self.llm.complete).parameters  # older clients take no deadline
        takes = "deadline" in params or any(x.kind is inspect.Parameter.VAR_KEYWORD for x in params.values())
        kw = {"deadline": d} if takes else {}
        with trace.span(step) as s:
            r = self.llm.complete(system, prompt, tag=f"copilot:{step}", **kw)
            s.attrs["llm"] = {k: v for k, v in r.to_dict().items() if k != "text"}  # usage only, no text
        d.check(f"using the {step} output")
        return r

    # checked in order: SLA SQL also subtracts created_at from closed_at, so it must win over time to close
    _FAMILY_TOPICS = {
        "sla_attainment": (r"\bsla\b|within (?:the |their |its )?(?:[\w' ]{0,20})?(?:target|benchmark|sla)|on[- ]time|"
                           r"attainment", r"\bsla\b|benchmark_days"),
        "time_to_close": (r"time to (?:close|complete|resolve)|days to (?:close|complete|resolve)|close time|"
                          r"closing time|resolution time|how (?:long|fast|quickly)\b.*\b(?:close|closed|resolve|"
                          r"resolved|complete|completed|fixed)", r"closed_at\s*-\s*\w*\.?created_at|days_to_close"),
    }

    def _family_topic(self, question: str, sql_text: str) -> str | None:
        q, sq = question.lower(), sql_text.lower()
        for fam, (q_rx, sql_rx) in self._FAMILY_TOPICS.items():
            if any(m.get("family") == fam for m in self.layer.metrics.values()) and (
                    re.search(q_rx, q) or re.search(sql_rx, sq)):
                return fam
        return None

    def resolve_conflicts(self, question: str, metrics: list[str]) -> tuple[list[str], str | None]:
        """Pick the governed variant the question names; ask when a family is ambiguous."""
        q = question.lower()
        out = []
        for m in metrics:
            meta = self.layer.metrics.get(m, {})
            fam = meta.get("family")
            if not fam:
                out.append(m)
                continue
            variants = [n for n, x in self.layer.metrics.items() if x.get("family") == fam]
            named = definition_signals(q, {n: self.layer.metrics[n] for n in variants})
            if len(named) == 1:
                out.append(named[0])
                continue
            opts = "; ".join(f"*{self.layer.metrics[n]['label']}* (owner: {self.layer.metrics[n].get('owner', '?')}): "
                             f"{self.layer.metrics[n]['description']}" for n in variants)
            return [], (f"Two governed definitions of '{fam.replace('_', ' ')}' exist and they give different "
                        f"numbers. Which one do you want? {opts}")
        return list(dict.fromkeys(out)), None

    # ------------------------------------------------------------ main entry
    def ask(self, user_id: str, question: str, *, slack_user: str | None = None) -> Answer:
        """Never raises: any failure becomes an `error` answer that carries the trace id, and the trace records
        the error type, so failures are visible in the same place as answers."""
        t0 = time.perf_counter()
        trace = Trace(question)
        trace.deadline = Deadline(self.deadline_s, clock=self.deadline_clock)  # type: ignore[attr-defined]
        try:
            return self._ask(trace, t0, user_id, question, slack_user)
        except Exception as e:  # noqa: BLE001 - contained here on purpose; the caller always gets a reply
            trace.attrs["error_type"] = type(e).__name__
            trace.attrs["error"] = str(e)[:300]
            return self._finish(Answer("error", f"Something went wrong while answering, so nothing was shared. "
                                                f"Reference: {trace.trace_id}"), trace, t0, store=False)

    def _ask(self, trace: Trace, t0: float, user_id: str, question: str, slack_user: str | None) -> Answer:
        st = self.dep.directory.state
        trace.attrs.update({"user": user_id, "slack_user": slack_user, "mode": self.mode,
                            "directory_version": st.version})
        if os.environ.get("AA_COPILOT_DISABLED"):  # kill switch (docs/ROLLOUT.md)
            return self._finish(Answer("denied", "The assistant is temporarily disabled."), trace, t0, store=False)
        user = st.users.get(user_id)
        if not user or not user["active"]:
            return self._finish(Answer("denied", "You are not authorised to use this assistant."), trace, t0)
        if not self._admit(user_id):
            trace.attrs["error_type"] = "RateLimited"
            return self._finish(Answer("error", f"You have asked {self.rate_limit_per_min} questions in the last "
                                                f"minute; please wait a moment and ask again."), trace, t0, store=False)

        if self.cache is not None:
            hit = self.cache.get(user_id, question)
            if hit is not None:
                a = Answer(**{k: v for k, v in hit.answer.items() if k in Answer.__dataclass_fields__})
                a.cached = True
                trace.attrs["cache"] = "hit"
                return self._finish(a, trace, t0, store=False)
            trace.attrs["cache"] = "miss"

        live_depts = self._live_departments(user_id)
        return self._answer(trace, t0, user_id, user, question, live_depts)

    def _answer(self, trace: Trace, t0: float, user_id: str, user: dict, question: str,
                live_depts: frozenset[str]) -> Answer:
        """The fixed pipeline: one plan call, then the warehouse and/or document path, then one answer call."""
        plan = self._plan(trace, user, question, live_depts)
        route = plan.get("route", "both")
        if os.environ.get("AA_DISABLE_SQL") and route in ("sql", "both"):
            route = "docs"
        elif os.environ.get("AA_DISABLE_DOCS") and route in ("docs", "both"):
            route = "sql"
        if self.mode == "docs_only":
            route = "docs"
        elif self.mode == "sql_only":
            route = "sql"
        if route not in ("docs", "sql", "both"):
            route = "both"
        trace.attrs["route"] = route
        notices: list[str] = []
        ans = Answer("answered", "", route=route)

        # ---------------- warehouse path
        data_block = "(none)"
        if route in ("sql", "both"):
            res = self._sql_path(trace, user_id, question, plan, live_depts, notices, ans)
            if ans.status == "clarify":
                return self._finish(ans, trace, t0)
            if res is not None:
                data_block = res

        # ---------------- document path
        retrieval: Retrieval | None = None
        sources_block = "(none)"
        tag_map: dict[str, dict[str, Any]] = {}
        if route in ("docs", "both"):
            with trace.span("retrieve") as s:
                retrieval = self.dep.retriever.search(user_id, plan.get("search_query") or question, k=self.k)
                s.attrs.update({"n_allowed_chunks": retrieval.n_allowed_chunks,
                                "n_total_chunks": retrieval.n_total_chunks,
                                "dropped_by_recheck": retrieval.dropped_by_recheck,
                                "hits": [{"chunk_id": h.chunk.chunk_id, "doc_id": h.chunk.doc_id,
                                          "score": round(h.score, 5), "bm25_rank": h.bm25_rank,
                                          "dense_rank": h.dense_rank} for h in retrieval.hits]})
            parts = []
            for i, h in enumerate(retrieval.hits, 1):
                c = h.chunk
                tag_map[str(i)] = {"tag": f"S{i}", "doc_id": c.doc_id, "chunk_id": c.chunk_id, "title": c.title,
                                   "url": c.url, "start": c.start, "end": c.end, "doc_version": c.doc_version}
                parts.append(f"[S{i}] {fence(c.title)} ({c.url})\n{fence(c.text)}")
                # depend on the version the recheck validated (an ACL change bumps it without new text)
                ans.doc_deps[c.doc_id] = h.validated_version or c.doc_version
            sources_block = "\n\n".join(parts) if parts else "(none)"

        # ---------------- answer
        notice_text = ("Tell the user:\n" + "\n".join(f"- {n}" for n in notices) + "\n\n") if notices else ""
        prompt = P.ANSWER_PROMPT.format(question=fence(question), notices=notice_text, sources=sources_block,
                                        data=data_block)
        r = self._llm(trace, "answer", P.ANSWER_SYSTEM, prompt)
        self._track_llm_deps(ans.doc_deps, P.ANSWER_SYSTEM, prompt)
        text, bad = r.text.strip(), self._bad_tags(r.text, tag_map)
        if bad:
            trace.attrs["invalid_citations_first_draft"] = sorted(bad)
            prompt2 = prompt + "\n\n" + P.REGEN_NOTE.format(bad=", ".join(f"[S{b}]" for b in sorted(bad)))
            r = self._llm(trace, "answer_regen", P.ANSWER_SYSTEM, prompt2)
            self._track_llm_deps(ans.doc_deps, P.ANSWER_SYSTEM, prompt2)
            text, bad = r.text.strip(), self._bad_tags(r.text, tag_map)
            if bad:
                text = UNGROUNDED
                ans.status = "error"
        if route in ("docs", "both") and tag_map and ans.status == "answered" and self._uncited(text, tag_map):
            # an answer that drew on documents must cite: an uncited statement is the easiest hallucination to ship
            trace.attrs["uncited_first_draft"] = True
            prompt3 = prompt + "\n\n" + P.REGEN_UNCITED_NOTE
            r = self._llm(trace, "answer_regen_uncited", P.ANSWER_SYSTEM, prompt3)
            self._track_llm_deps(ans.doc_deps, P.ANSWER_SYSTEM, prompt3)
            text = r.text.strip()
            if self._bad_tags(text, tag_map) or self._uncited(text, tag_map):
                text, ans.status = UNGROUNDED, "error"
        if (ans.status == "answered" and not tag_map and not ans.rows and route in ("docs", "both")
                and not REFUSAL_RE.search(text)):
            # nothing the asker can read was retrieved and no data came back: whatever the model wrote has no
            # evidence behind it, so abstain instead of delivering it
            trace.attrs["abstained_no_evidence"] = True
            text = NOT_FOUND
        return self._deliver(trace, t0, user_id, ans, text, tag_map, notices, route)

    def _deliver(self, trace: Trace, t0: float, user_id: str, ans: Answer, text: str, tag_map: dict[str, dict],
                 notices: list[str], route: str) -> Answer:
        """Output contract, citations, and the delivery-time re-authorisation (shared by every answer path)."""
        text, removed = scrub_internal(text)
        if removed:
            trace.attrs["internal_text_removed"] = removed
            # the contract holds for what is delivered: scrubbing must not leave a document answer uncited
            if (route in ("docs", "both", "agent") and tag_map and ans.status == "answered"
                    and self._uncited(text, tag_map)):
                trace.attrs["uncited_after_scrub"] = True
                text, ans.status = UNGROUNDED, "error"
        used = sorted({m for m in TAG_RE.findall(text) if m in tag_map}, key=int)
        ans.citations = [tag_map[m] for m in used]
        ans.text = text
        # appended by code after the model wrote the text: whether the numbers are partial is not the model's call
        ans.notices = notices + ([ans.scope_note] if ans.scope_note and ans.scope_note not in notices else [])

        # ---------------- delivery-time re-authorisation
        if self.delivery_check:
            ok, why = self.authorised(user_id, ans.doc_deps, set(ans.dept_deps))
            trace.attrs["delivery_check"] = why
            if not ok:
                ans = Answer("denied", "Your access changed while this answer was being prepared, so it was "
                                       "discarded. Please ask again.", route=route)
        return self._finish(ans, trace, t0)

    # ------------------------------------------------------------ steps
    def _plan(self, trace: Trace, user: dict, question: str, live_depts: frozenset[str]) -> dict:
        prompt = P.PLAN_PROMPT.format(window_start=WINDOW_START, window_end=DATA_END, catalog=self._catalog(),
                                      user_name=user["name"], user_title=user["title"],
                                      user_depts=", ".join(sorted(live_depts)) or "none", question=fence(question))
        r = self._llm(trace, "plan", P.PLAN_SYSTEM, prompt)
        plan = parse_json(r.text) or {}
        trace.attrs["plan"] = plan
        if not plan:
            trace.attrs["plan_parse_error"] = True
        return plan

    def _sql_path(self, trace: Trace, user_id: str, question: str, plan: dict, live_depts: frozenset[str],
                  notices: list[str], ans: Answer) -> str | None:
        if not live_depts:
            notices.append("You have no access to warehouse data, so no numbers are included.")
            return None
        # Which departments the question selects is decided from the compiled query in code; the planner's
        # `departments_requested` field only adds to it. A filter on departments the asker cannot see is never
        # dropped to make the query runnable (that would answer a different question with their own numbers).
        mq = plan.get("metric_query")
        requested = {d for d in (plan.get("departments_requested") or []) if d in ALL_DEPTS}
        if isinstance(mq, dict):
            for f in mq.get("filters") or []:
                op = OP_ALIASES.get(str(f.get("op", "=")).lower(), str(f.get("op", "=")).lower())
                if f.get("field") in DEPT_COLUMNS and op not in EXCLUDE_OPS:
                    for v in _dept_values(f):
                        requested |= dept_literal_codes(v)
        if plan.get("raw_sql"):
            requested |= raw_sql_departments(plan["raw_sql"])
        denied = requested - live_depts
        if denied:
            names = ", ".join(sorted(CODE_TO_NAME.get(d, d) for d in denied))
            notices.append(f"You do not have access to warehouse data for: {names}. Those departments are not "
                           f"included in any number below.")
            if not (requested & live_depts):
                trace.attrs["dept_scope"] = {"requested": sorted(requested), "denied": sorted(denied)}
                return None
        sql_text = None
        if isinstance(mq, dict) and mq.get("metrics"):
            metrics, clar = self.resolve_conflicts(question, list(mq.get("metrics") or []))
            if clar:
                ans.status, ans.text = "clarify", clar
                trace.attrs["clarify_reason"] = "metric_definition_conflict"
                return None
            mq = {**mq, "metrics": metrics}
            # department filters may only name departments the user can see
            fl = []
            for f in mq.get("filters") or []:
                f = {**f, "op": OP_ALIASES.get(str(f.get("op", "=")).lower(), f.get("op", "="))}
                if f.get("field") == "dept_code":
                    keep = [v for v in _dept_values(f) if v in live_depts]
                    if str(f["op"]).lower() in EXCLUDE_OPS and not keep:
                        continue  # excluding only departments RLS already hides is a no-op
                    if not keep:  # unreachable: an inclusion filter with no visible department returned above
                        return None
                    f = {**f, "value": keep if isinstance(f.get("value"), list) else keep[0]}
                fl.append(f)
            mq["filters"] = fl
            try:
                sql_text = compile_query(mq, self.layer)
                ans.metric_query = mq
                ans.metrics_used = metrics
            except SemanticError as e:
                trace.attrs["semantic_error"] = str(e)
                sql_text = None
        if sql_text is None and plan.get("raw_sql"):
            if raw_sql_departments(plan["raw_sql"]) - live_depts:
                return None  # names a department the asker cannot see (notice added above)
            # raw SQL must not route around a governed definition: if the question or the SQL is about a
            # metric family, the same deterministic rule applies (ask unless the question names one variant)
            fam = self._family_topic(question, plan["raw_sql"])
            if fam:
                variants = [n for n, m in self.layer.metrics.items() if m.get("family") == fam]
                chosen, clar = self.resolve_conflicts(question, variants[:1])
                trace.attrs["raw_sql_family"] = {"family": fam, "named_variant": chosen[0] if chosen else None}
                if clar:  # the question does not say which definition: ask, as on the governed path
                    ans.status, ans.text = "clarify", clar
                    trace.attrs["clarify_reason"] = "metric_definition_conflict"
                    return None
                # naming a variant is not proof the SQL implements it: the population must match the definition
                why = raw_sql_definition_problem(plan["raw_sql"], chosen[0]) if chosen else None
                if why:
                    label = self.layer.metrics[chosen[0]]["label"]
                    notices.append(f"The query was not run: it does not use the governed definition '{label}' "
                                   f"({why}).")
                    trace.attrs["raw_sql_definition_mismatch"] = {"metric": chosen[0], "why": why}
                    trace.attrs["degraded"] = "definition_mismatch"  # never cached: a retry may conform
                    return None
            sql_text = plan["raw_sql"]
            trace.attrs["raw_sql"] = True
        if not sql_text:
            notices.append("The question could not be expressed with the governed metrics.")
            trace.attrs["degraded"] = "not_expressible"  # never cached: a retry may succeed
            return None
        g = check_sql(sql_text)
        with trace.span("sql") as s:
            s.attrs.update({"sql": g.sql, "guard_ok": g.ok, "guard_errors": g.errors})
            if not g.ok:
                notices.append("The generated query was rejected by the SQL guard.")
                trace.attrs["degraded"] = "guard_rejected"  # never cached: a retry may succeed
                return None
            res = self.dep.warehouse.query(user_id, live_depts, g.sql)
            s.attrs.update({"role": res.role, "live_depts": list(res.live_depts), "ok": res.ok, "error": res.error,
                            "row_count": len(res.rows), "truncated": res.truncated, "elapsed_ms": res.elapsed_ms})
        trace.attrs["db_role"] = res.role
        trace.attrs["live_depts"] = sorted(live_depts)
        ans.sql = g.sql
        if not res.ok:
            notices.append("The warehouse query failed.")
            trace.attrs["degraded"] = "warehouse_failed"  # never cached: a retry may succeed
            return None
        ans.columns = res.columns
        ans.rows = [[_jsonable(v) for v in r] for r in res.rows]
        if live_depts != ALL_DEPTS and _all_zero(ans.rows):
            # whatever the SQL looked like, an empty or all-zero result for a scoped user may be RLS hiding the
            # rows the question was about; say so instead of presenting the zero as the answer
            notices.append(f"This result is empty or zero. It covers only the departments you can query "
                           f"({', '.join(sorted(live_depts)) or 'none'}); data for other departments is not visible "
                           f"to you, so this does not show that they had none.")
            trace.attrs["zero_result_scope_notice"] = True
        ans.dept_deps = sorted(live_depts)
        ans.scope_note = scope_note(live_depts, requested)
        if ans.scope_note:
            trace.attrs["scope_note"] = ans.scope_note
        defs = "\n".join(f"- {m}: {self.layer.metrics[m]['label']}. {self.layer.metrics[m]['description']}"
                         for m in ans.metrics_used)
        shown = ans.rows[:40]
        table = " | ".join(fence(str(c)) for c in ans.columns) + "\n" + "\n".join(
            " | ".join(fence(str(v)) for v in r) for r in shown)
        more = f"\n({len(ans.rows) - len(shown)} more rows not shown)" if len(ans.rows) > len(shown) else ""
        scope = ", ".join(sorted(live_depts)) if live_depts != ALL_DEPTS else "all departments"
        qdesc = json.dumps({k: ans.metric_query.get(k) for k in ("dimensions", "time_grain", "time_range", "filters")
                            if ans.metric_query.get(k)}) if ans.metric_query else "raw SQL: " + g.sql[:600]
        return (f"Governed metrics used:\n{defs or '(raw SQL, no governed metric)'}\n"
                f"Query applied (dimensions, time range end-exclusive, filters): {qdesc}\n"
                f"Rows visible to this user cover departments: {scope}. Data runs {WINDOW_START} to {DATA_END}.\n"
                f"Result:\n{table}{more}")

    @staticmethod
    def _uncited(text: str, tag_map: dict) -> bool:
        cited = {m for m in TAG_RE.findall(text or "") if m in tag_map}
        return not cited and not REFUSAL_RE.search(text or "")

    def _bad_tags(self, text: str, tag_map: dict) -> set[str]:
        return {m for m in TAG_RE.findall(text or "") if m not in tag_map}

    def _track_llm_deps(self, doc_deps: dict[str, int], system: str, prompt: str) -> None:
        key = v2_key(getattr(self.llm, "backend", ""), self.llm.model, system, prompt, 0)
        new = []
        for d in doc_deps:
            self.llm_deps.setdefault(d, set()).add(key)
            if (d, key) not in self._dep_seen:
                self._dep_seen.add((d, key))
                new.append({"doc_id": d, "key": key})
        self._append_dep_index(new)

    def authorised(self, user_id: str, doc_deps: dict[str, int], depts: set[str]) -> tuple[bool, str]:
        st = self.dep.directory.state
        if not st.is_active(user_id):
            return False, "user_inactive"
        principals = st.principals(user_id)
        for d, ver in doc_deps.items():
            acl = self.dep.source.live_acl(d)
            if acl is None:
                return False, f"doc_deleted:{d}"
            if not (acl & principals):
                return False, f"doc_acl_revoked:{d}"
            if self.dep.source.live_version(d) != ver:
                return False, f"doc_changed:{d}"
        if not depts <= st.data_departments(user_id):
            return False, "dept_revoked"
        return True, "ok"

    def audience_ok(self, ans: Answer, member_user_ids: list[str | None]) -> bool:
        """True if every channel member may see every source and department the answer used."""
        return all(m is not None and self.authorised(m, ans.doc_deps, set(ans.dept_deps))[0]
                   for m in member_user_ids)

    def _finish(self, ans: Answer, trace: Trace, t0: float, store: bool = True) -> Answer:
        trace.attrs["status"] = ans.status
        for k, v in (("route", ans.route or "n/a"), ("db_role", "n/a"), ("live_depts", []), ("cache", "n/a"),
                     ("delivery_check", "n/a")):  # same schema on every return path
            trace.attrs.setdefault(k, v)
        trace.attrs["sql"] = ans.sql
        trace.attrs["cached"] = ans.cached
        trace.attrs["citations"] = [{k: c[k] for k in ("doc_id", "chunk_id", "start", "end")} for c in ans.citations]
        trace.attrs["doc_deps"] = ans.doc_deps
        trace.attrs["dept_deps"] = ans.dept_deps
        trace.attrs["latency_s"] = round(time.perf_counter() - t0, 3)
        ans.trace_id = trace.trace_id
        ans.trace = trace.to_dict()
        try:  # a full disk or a broken exporter must not turn a delivered answer into an exception
            if self.trace_path is not None:
                trace.write(self.trace_path)
            if os.environ.get("AA_OTEL_JSONL"):
                from analytics_agent.copilot.otel import export

                export(ans.trace, Path(os.environ["AA_OTEL_JSONL"]))
        except OSError as e:
            _log.error("trace write failed for %s: %s", trace.trace_id, e)
            ans.trace["trace_write_error"] = type(e).__name__
        st = self.dep.directory.state
        user = trace.attrs.get("user")
        if store and self.cache is not None and ans.status == "answered" and user in st.users \
                and not trace.attrs.get("degraded"):
            self.cache.put(CacheEntry(user, trace.question, ans.to_dict(), st.fingerprint(user), dict(ans.doc_deps),
                                      frozenset(ans.dept_deps), self.cache.policy_version))
        return ans
