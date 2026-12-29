"""Unit tests for statistical session-anomaly detection."""

from tokemetry_server.services.insights import SessionAgg, classify_anomalies


def _agg(
    i: int, total: int, cost: float | None, read: int, inp: int
) -> SessionAgg:
    return SessionAgg(
        session_id=f"s{i}",
        project="proj",
        total_tokens=total,
        cost_usd=cost,
        cache_read_tokens=read,
        input_tokens=inp,
    )


def test_not_enough_data_below_min_sessions() -> None:
    aggs = [_agg(i, 100_000, 1.0, 95_000, 5_000) for i in range(5)]
    report = classify_anomalies(aggs)
    assert report.enough_data is False
    assert report.anomalies == []


def _baseline() -> list[SessionAgg]:
    # 20 well-cached ~100k-token sessions form the normal population.
    return [_agg(i, 100_000 + i * 500, 1.0, 95_000, 5_000) for i in range(20)]


def test_high_token_low_cache_outlier_is_flagged_first() -> None:
    aggs = _baseline()
    # A huge, expensive, poorly-cached session.
    aggs.append(_agg(99, 6_000_000, 50.0, 100_000, 5_900_000))
    report = classify_anomalies(aggs)

    assert report.enough_data is True
    assert report.session_count == 21
    assert report.anomalies, "expected at least one anomaly"
    top = report.anomalies[0]
    assert top.session_id == "s99"
    assert "high tokens" in top.reasons
    assert "low cache reuse" in top.reasons
    # severity = cost * (1 - cache_hit_rate) is the largest here.
    assert top.severity_score > 0


def test_normal_population_has_no_anomalies() -> None:
    report = classify_anomalies(_baseline())
    assert report.enough_data is True
    assert report.anomalies == []


def _with_costs(i: int, spend: float | None, value: float | None) -> SessionAgg:
    return SessionAgg(
        session_id=f"s{i}", project="proj", total_tokens=100_000, cost_usd=None,
        cache_read_tokens=95_000, input_tokens=5_000,
        actual_spend_usd=spend, subscription_value_usd=value,
    )


def test_each_kind_of_cost_has_its_own_baseline() -> None:
    # Subscription sessions are worth about $50, API sessions cost about $1. A $10
    # bill is far outside the normal bill, though it is below any plan value.
    aggs = [_with_costs(i, None, 50.0 + i % 2) for i in range(15)]
    aggs += [_with_costs(100 + i, 1.0 + 0.1 * (i % 2), None) for i in range(15)]
    aggs.append(_with_costs(999, 10.0, None))
    report = classify_anomalies(aggs)
    assert [(a.session_id, a.reasons) for a in report.anomalies] == [("s999", ["high cost"])]
    assert report.anomalies[0].actual_spend_usd == 10.0
    assert report.anomalies[0].subscription_value_usd is None
