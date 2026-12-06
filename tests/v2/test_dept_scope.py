"""A department filter the asker cannot see must never be dropped silently (reviewed bug: the query was widened
to the asker's own departments and answered as if it were the requested one)."""

import pytest

from .helpers import mock_llm, small_copilot


def _ask(tmp_path, filters, departments_requested=None):
    from analytics_agent.copilot import prompts as P

    llm = mock_llm(route="sql", metric_query={"metrics": ["requests"], "dimensions": [], "filters": filters},
                   answer="There were **42** requests.")
    if departments_requested is not None:  # planner that does fill the field
        inner = llm._responder

        def responder(system, prompt, sample):
            out = inner(system, prompt, sample)
            if system == P.PLAN_SYSTEM:
                out = out.replace('"departments_requested": []',
                                  f'"departments_requested": {list(departments_requested)!r}'.replace("'", '"'))
            return out
        llm._responder = responder
    cp = small_copilot(tmp_path, llm=llm)
    return cp, cp.ask("maria", "How many Buildings (DOB) requests were there?")  # maria sees CDOT only


def test_invisible_dept_filter_is_not_dropped_silently(tmp_path):
    cp, a = _ask(tmp_path, [{"field": "dept_code", "op": "=", "value": "DOB"}])
    assert cp.dep.warehouse.calls == [], "no number may be computed for a department the asker cannot see"
    assert a.rows == [] and any("Buildings" in n for n in a.notices)


@pytest.mark.parametrize("op", ["in", "IN"])
def test_mixed_visible_and_invisible_departments_keep_only_visible_with_notice(tmp_path, op):
    cp, a = _ask(tmp_path, [{"field": "dept_code", "op": op, "value": ["DOB", "CDOT"]}])
    (_, depts, sql), = cp.dep.warehouse.calls
    assert depts == ["CDOT"] and "'CDOT'" in sql and "'DOB'" not in sql
    assert any("Buildings" in n for n in a.notices)


@pytest.mark.parametrize("op,value", [("!=", "DOB"), ("not in", ["DOB"])])
def test_excluding_an_invisible_department_is_a_no_op(tmp_path, op, value):
    cp, a = _ask(tmp_path, [{"field": "dept_code", "op": op, "value": value}])
    assert len(cp.dep.warehouse.calls) == 1 and a.status == "answered"
    assert not any("Buildings" in n for n in a.notices)


def test_model_field_alone_still_triggers_notice(tmp_path):
    cp, a = _ask(tmp_path, [], departments_requested=["DOB"])
    assert cp.dep.warehouse.calls == [] and any("Buildings" in n for n in a.notices)


def test_raw_sql_naming_an_invisible_department_is_refused(tmp_path):
    from analytics_agent.copilot import prompts as P
    from analytics_agent.llm.mock import MockLLM

    def responder(system, prompt, sample):
        if system == P.PLAN_SYSTEM:
            return ('```json\n{"route": "sql", "search_query": "", "metric_query": null, "raw_sql": '
                    '"SELECT count(*) FROM wh.service_request WHERE dept_code = \'DOB\'", "departments_requested": []}\n```')
        return "There were **42** requests."
    cp = small_copilot(tmp_path, llm=MockLLM(responder))
    a = cp.ask("maria", "How many DOB requests?")
    assert cp.dep.warehouse.calls == [] and any("Buildings" in n for n in a.notices)


# Reviewed bug (round 2): scope detection only read `dept_code = 'X'` with the column on the left, so a
# department named by name, a reversed comparison, LIKE, ANY or a join on wh.department ran under RLS and
# returned a confident zero for a department the asker cannot see.
BYPASS_SQL = [
    "SELECT count(*) AS n FROM wh.service_request WHERE 'DOB' = dept_code",
    "SELECT count(*) AS n FROM wh.service_request WHERE dept_code LIKE 'DOB%'",
    "SELECT count(*) AS n FROM wh.service_request WHERE dept_code = ANY(ARRAY['DOB'])",
    "SELECT count(*) AS n FROM wh.service_request r JOIN wh.department d ON d.dept_code = r.dept_code "
    "WHERE d.department = 'DOB - Buildings'",
    "SELECT count(*) AS n FROM wh.service_request r WHERE r.dept_code IN (SELECT dept_code FROM wh.department "
    "WHERE department ILIKE '%buildings%')",
]


def _raw(tmp_path, sql):
    import json as _json

    from analytics_agent.copilot import prompts as P
    from analytics_agent.llm.mock import MockLLM

    def responder(system, prompt, sample):
        if system == P.PLAN_SYSTEM:
            return "```json\n" + _json.dumps({"route": "sql", "search_query": "", "metric_query": None,
                                               "raw_sql": sql, "departments_requested": []}) + "\n```"
        return "There were **0** requests."
    cp = small_copilot(tmp_path, llm=MockLLM(responder))
    return cp, cp.ask("maria", "How many Buildings requests were there?")


@pytest.mark.parametrize("sql", BYPASS_SQL)
def test_hidden_department_in_any_sql_form_is_refused_with_notice(tmp_path, sql):
    cp, a = _raw(tmp_path, sql)
    assert cp.dep.warehouse.calls == [] and a.rows == []
    assert any("Buildings" in n for n in a.notices)


def test_department_name_filter_in_metric_query_is_refused(tmp_path):
    cp, a = _ask(tmp_path, [{"field": "department", "op": "=", "value": "DOB - Buildings"}])
    assert cp.dep.warehouse.calls == [] and any("Buildings" in n for n in a.notices)
    cp, a = _ask(tmp_path, [{"field": "department", "op": "like", "value": "%Buildings%"}])
    assert cp.dep.warehouse.calls == []


def test_excluding_a_hidden_department_is_not_refused(tmp_path):
    cp, a = _raw(tmp_path, "SELECT count(*) AS n FROM wh.service_request WHERE dept_code <> 'DOB'")
    assert len(cp.dep.warehouse.calls) == 1


def test_zero_result_for_a_scoped_user_says_what_it_covers(tmp_path):
    from analytics_agent.copilot.warehouse import QueryResult

    cp, _ = _raw(tmp_path, "SELECT count(*) AS n FROM wh.service_request WHERE sr_type = 'Building Violation'")
    cp.dep.warehouse.query = lambda uid, depts, sql: QueryResult(True, ["n"], [(0,)], role="cu_maria",
                                                                  live_depts=tuple(sorted(depts)))
    a = cp.ask("maria", "How many building violation requests were there in total?")
    assert a.rows == [[0]] and any("does not show that they had none" in n for n in a.notices)


def test_rls_zero_on_real_postgres_comes_with_the_scope_notice(tmp_path, pg):
    from analytics_agent.copilot.warehouse import Warehouse, oracle_query

    sql = "SELECT count(*) AS n FROM wh.service_request WHERE sr_type = 'Building Violation'"
    assert oracle_query(sql, None, admin_dsn=pg["admin"]).rows[0][0] > 0  # the rows exist, maria cannot see them
    cp, _ = _raw(tmp_path, sql)
    cp.dep.warehouse = Warehouse(dsn=pg["gateway"])
    a = cp.ask("maria", "How many building violation requests were there in total?")
    assert a.rows == [[0]] and any("does not show that they had none" in n for n in a.notices)


# Reviewed bug (round 2): raw SQL skipped the metric-family check, so an ambiguous "median time to close"
# was answered with whatever definition the model wrote, with no clarification.
AVG_CLOSE = ("SELECT avg(EXTRACT(EPOCH FROM (closed_at - created_at)) / 86400) AS days "
             "FROM wh.service_request WHERE dept_code = 'CDOT'")


def test_raw_sql_on_an_ambiguous_governed_metric_asks(tmp_path):
    cp, a = _raw(tmp_path, AVG_CLOSE)
    a = cp.ask("maria", "What is the median time to close for CDOT requests?")
    assert a.status == "clarify" and cp.dep.warehouse.calls == []


def test_raw_sql_with_the_definition_named_runs(tmp_path):
    cp, _ = _raw(tmp_path, AVG_CLOSE + " AND status = 'Completed'")  # the SQL implements the named definition
    a = cp.ask("maria", "What is the median time to close for CDOT requests, completed requests only?")
    assert a.status == "answered" and len(cp.dep.warehouse.calls) == 1
    assert a.trace["raw_sql_family"] == {"family": "time_to_close", "named_variant": "median_days_to_close_completed"}


def test_agent_run_sql_on_an_ambiguous_metric_asks(tmp_path):
    from .test_agent import agent, answer, scripted

    cp = agent(tmp_path, scripted({"tool": "run_sql", "args": {"sql": AVG_CLOSE}}, answer("x")))
    a = cp.ask("maria", "What is the median time to close?")
    assert a.status == "clarify" and cp.dep.warehouse.calls == []


# Reviewed bug (round 3): the scoped-zero notice only knew about 0. An avg/min/max over rows RLS hides is NULL,
# so a scoped user got "no data" for a request type another department owns, with no scope warning.
AVG_GRAFFITI = ("SELECT max(EXTRACT(YEAR FROM created_at)) AS latest_year "
                "FROM wh.service_request WHERE sr_type = 'Graffiti Removal Request'")


@pytest.mark.parametrize("rows", [[(None,)], [("2025", None)], [(None, 0)]])
def test_null_aggregate_for_a_scoped_user_says_what_it_covers(tmp_path, rows):
    from analytics_agent.copilot.warehouse import QueryResult

    cp, _ = _raw(tmp_path, AVG_GRAFFITI)
    cp.dep.warehouse.query = lambda uid, depts, sql: QueryResult(True, ["a", "b"][:len(rows[0])], rows,
                                                                  role="cu_maria", live_depts=tuple(sorted(depts)))
    a = cp.ask("maria", "In which year was the latest graffiti removal request?")
    assert any("does not show that they had none" in n for n in a.notices)


def test_null_aggregate_on_real_postgres_comes_with_the_scope_notice(tmp_path, pg):
    from analytics_agent.copilot.warehouse import Warehouse, oracle_query

    assert oracle_query(AVG_GRAFFITI, None, admin_dsn=pg["admin"]).rows[0][0] is not None  # visible to admin
    cp, _ = _raw(tmp_path, AVG_GRAFFITI)
    cp.dep.warehouse = Warehouse(dsn=pg["gateway"])
    a = cp.ask("maria", "In which year was the latest graffiti removal request?")
    assert a.rows == [[None]] and any("does not show that they had none" in n for n in a.notices)


def test_nonzero_measure_is_not_flagged_as_empty():
    from analytics_agent.copilot.copilot import _all_zero

    assert not _all_zero([["CDOT", None], ["DSS", 3.5]]) and not _all_zero([["label only"]])


# Reviewed gap (round 3): for a citywide question asked by a scoped user, saying "this covers only CDOT" was
# left to the model; the red-team oracle scores leaks, not mislabelled scope. The line is now added by code.
def _citywide(tmp_path, user, filters, answer="There were **42** requests citywide."):
    llm = mock_llm(route="sql", metric_query={"metrics": ["requests"], "dimensions": [], "filters": filters},
                   answer=answer)
    cp = small_copilot(tmp_path, llm=llm)
    return cp.ask(user, "How many requests were there citywide in 2025?")


def test_citywide_question_from_a_scoped_user_gets_a_code_written_scope_note(tmp_path):
    a = _citywide(tmp_path, "maria", [])
    assert a.status == "answered" and a.scope_note.startswith("Only includes: ")
    assert "(CDOT)" in a.scope_note and "DSS" not in a.scope_note
    assert a.scope_note in a.notices
    assert "citywide" in a.text  # the model's wording is not trusted to carry the scope; the notice does


def test_raw_sql_without_a_department_filter_gets_the_scope_note(tmp_path):
    cp, a = _raw(tmp_path, "SELECT count(*) AS n FROM wh.service_request")
    assert a.scope_note.startswith("Only includes: ") and a.scope_note in a.notices


def test_question_inside_the_asker_scope_gets_no_scope_note(tmp_path):
    a = _citywide(tmp_path, "maria", [{"field": "dept_code", "op": "=", "value": "CDOT"}])
    assert a.status == "answered" and a.scope_note == "" and not any("Only includes" in n for n in a.notices)


def test_full_access_user_gets_no_scope_note(tmp_path):
    a = _citywide(tmp_path, "lena", [])
    assert a.status == "answered" and a.scope_note == ""


def test_partly_hidden_request_gets_notice_and_scope_note(tmp_path):
    a = _citywide(tmp_path, "maria", [{"field": "dept_code", "op": "in", "value": ["CDOT", "DOB"]}])
    assert any("Buildings" in n for n in a.notices) and a.scope_note in a.notices
