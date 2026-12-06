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
