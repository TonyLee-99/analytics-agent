"""The deterministic SQL scorer (eval/copilot_eval.rows_match) and the delivered-text check.

Reviewed bug (round 3): numbers were matched as an unordered bag per row, so swapping two counts
(completed vs canceled) scored as correct, and integer counts were accepted within 1%."""

from analytics_agent.eval.copilot_eval import key_value, rows_match, text_reports


def test_strict_scorer_rejects_swapped_columns():
    assert not rows_match([[20, 10]], [[10, 20]])
    assert not rows_match([["CDOT", 20, 10], ["DSS", 7, 3]], [["CDOT", 10, 20], ["DSS", 3, 7]])


def test_strict_scorer_needs_one_column_mapping_for_all_rows():
    # each row alone could be matched by some column order, but no single order fits both rows
    assert not rows_match([[1, 2], [4, 3]], [[1, 2], [3, 4]])


def test_strict_scorer_accepts_reordered_columns_and_rows():
    assert rows_match([["DSS", 3, 7], ["CDOT", 10, 20]], [["CDOT", 10, 20], ["DSS", 3, 7]])
    assert rows_match([[0.5, "x", 12]], [["x", 12, 0.5]])  # a column order change keeps values with columns


def test_strict_scorer_compares_integer_counts_exactly():
    assert not rows_match([[1001]], [[1000]])
    assert rows_match([[1000]], [[1000]]) and rows_match([[1000.0]], [[1000]])
    assert rows_match([[12.31]], [[12.3]])  # non-integer measures keep the 1% tolerance
    assert rows_match([[45.0]], [[0.45]])  # a fraction reported as a percentage


def test_strict_scorer_extra_helper_columns_and_nulls():
    assert rows_match([["CDOT", 5, 99]], [["CDOT", 5]])  # extra system column is allowed
    assert rows_match([[None]], [[None]]) and not rows_match([[None]], [[3]])
    assert not rows_match([[1], [2]], [[1]])


def test_key_only_compares_the_last_gold_column():
    assert rows_match([["CDOT", 999, 7]], [["CDOT", 5, 7]], key_only=True)
    assert not rows_match([["CDOT", 5, 8]], [["CDOT", 5, 7]], key_only=True)


def test_delivered_text_must_state_the_key_figure():
    assert text_reports("Median time to close was **4.2 days** [S1].", 4.2153)
    assert text_reports("There were 1,234,567 requests.", 1234567)
    assert text_reports("Attainment was 87%.", 0.8712)
    assert not text_reports("There were 1,234 requests.", 4321)
    assert not text_reports("Attainment was 78%.", 0.8712)
    assert key_value([["CDOT", 3, 0.5]]) == 0.5 and key_value([[1], [2]]) is None


def test_moved_column_is_accepted_only_when_identifiable():
    gold_cols = ["work_requests", "canceled_requests", "cancellation_rate"]
    # the canceled count is named on both sides; the other count is then fixed by elimination
    assert rows_match([[541, 2933, 0.1845]], [[2933, 541, 0.1845]],
                      got_cols=["canceled_count", "total_count", "canceled_fraction"], gold_cols=gold_cols)
    # same values, column names that do not say which count is which
    assert not rows_match([[541, 2933, 0.1845]], [[2933, 541, 0.1845]],
                          got_cols=["a", "b", "c"], gold_cols=gold_cols)
    # a fraction and a count can trade places: their kinds tell them apart
    assert rows_match([[0.4035, 14771, 36607]], [[36607, 14771, 0.4035]],
                      got_cols=["on_time_fraction", "on_time_count", "denominator"],
                      gold_cols=["resolved_requests", "on_time_requests", "sla_attainment_resolved"])
