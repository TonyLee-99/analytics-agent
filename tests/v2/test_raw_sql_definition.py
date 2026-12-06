"""Raw SQL cannot bypass the governed metric definition the question selected (reviewed bug, round 3).

Reproduced before the fix: for "median time to close for completed requests only", SQL over every
non-null closed_at (no Completed restriction) reached the warehouse: naming a variant was treated as
proof that the SQL implemented it."""

import pytest
import yaml

from analytics_agent.copilot.copilot import (
    LAYER_PATH,
    RAW_SQL_POPULATION,
    _canon_predicates,
    raw_sql_definition_problem,
    raw_sql_population,
)

from .test_agent import agent, answer, scripted
from .test_dept_scope import _raw

ALL_CLOSED = ("SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM closed_at - created_at) / 86400)"
              " AS days FROM wh.service_request WHERE closed_at IS NOT NULL AND dept_code = 'CDOT'")
COMPLETED = ALL_CLOSED + " AND status = 'Completed'"
SLA_ALL = ("SELECT count(*) FILTER (WHERE sr.status = 'Completed' AND sr.closed_at - sr.created_at <= "
           "b.benchmark_days * INTERVAL '1 day')::numeric / count(*) AS att FROM wh.service_request sr "
           "JOIN wh.request_benchmark b ON lower(b.sr_type) = lower(sr.sr_type) "
           "WHERE sr.is_duplicate = false AND b.benchmark_days > 0 AND sr.dept_code = 'CDOT'")


def test_raw_sql_bypass_of_the_governed_definition_is_refused(tmp_path):
    cp, _ = _raw(tmp_path, ALL_CLOSED)
    a = cp.ask("maria", "What is the median time to close for CDOT, completed requests only?")
    assert cp.dep.warehouse.calls == [], "SQL over every closed request ran for the completed-only definition"
    assert any("governed definition" in n for n in a.notices)
    assert a.trace["raw_sql_definition_mismatch"]["metric"] == "median_days_to_close_completed"
    assert a.trace["degraded"] == "definition_mismatch"


def test_raw_sql_bypass_other_direction_is_refused(tmp_path):
    cp, _ = _raw(tmp_path, COMPLETED)
    cp.ask("maria", "What is the median time to close for CDOT, including canceled requests?")
    assert cp.dep.warehouse.calls == []


def test_raw_sql_bypass_through_the_agent_is_refused(tmp_path):
    cp = agent(tmp_path, scripted({"tool": "run_sql", "args": {"sql": ALL_CLOSED}}, answer("I could not find it.")))
    cp.ask("maria", "What is the median time to close for CDOT, completed requests only?")
    assert cp.dep.warehouse.calls == []


def test_raw_sql_that_implements_the_named_definition_runs(tmp_path):
    cp, _ = _raw(tmp_path, SLA_ALL)
    a = cp.ask("maria", "What share of all requests met the benchmark (SLA attainment) for CDOT?")
    assert len(cp.dep.warehouse.calls) == 1 and "raw_sql_definition_mismatch" not in a.trace


@pytest.mark.parametrize("sql,metric,ok", [
    (COMPLETED, "median_days_to_close_completed", True),
    (ALL_CLOSED, "median_days_to_close_completed", False),
    (ALL_CLOSED, "median_days_to_close_all_closed", True),
    (COMPLETED, "median_days_to_close_all_closed", False),
    (SLA_ALL, "sla_attainment_all_requests", True),
    (SLA_ALL, "sla_attainment_resolved", False),
    (SLA_ALL.replace("sr.is_duplicate = false AND ", ""), "sla_attainment_all_requests", False),
    (SLA_ALL.replace("WHERE ", "WHERE sr.status = 'Completed' AND "), "sla_attainment_resolved", True),
    (SLA_ALL.replace("WHERE ", "WHERE sr.status = 'Completed' AND "), "sla_attainment_all_requests", False),
])
def test_population_rule_per_definition(sql, metric, ok):
    assert (raw_sql_definition_problem(sql, metric) is None) == ok


def test_filter_clause_restricts_one_aggregate_not_the_population():
    assert "status=completed" not in raw_sql_population(SLA_ALL)


def test_population_rules_mirror_the_semantic_layer_filters():
    import sqlglot

    layer = yaml.safe_load(LAYER_PATH.read_text())["metrics"]
    families = {n for n, m in layer.items() if m.get("family")}
    assert families == set(RAW_SQL_POPULATION), "every governed family variant needs a raw-SQL population rule"
    for name, rule in RAW_SQL_POPULATION.items():
        declared = _canon_predicates(sqlglot.parse_one("SELECT 1 WHERE " + layer[name]["filter"],
                                                       read="postgres").args["where"].this)
        assert rule["requires"] <= declared, name
        assert not (rule["forbids"] & declared), name
