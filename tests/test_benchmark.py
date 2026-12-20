from healing.benchmark import CASES, evaluate, summarize


def test_policy_benchmark_denominators_and_identical_recovery_inputs():
    rows = evaluate()
    assert len(rows) == len(CASES) * 3
    results = summarize(rows)["policy_variants"]
    assert results["static_allowlist"]["inappropriate_authorizations"] == {
        "count": 6,
        "denominator": 8,
    }
    assert results["dependency_freshness"]["stale_plans_caught_including_provider"] == {
        "count": 6,
        "denominator": 6,
    }
    assert {variant["suitable_change_coverage"]["count"] for variant in results.values()} == {5}
    assert {variant["functional_false_closures"]["count"] for variant in results.values()} == {0}
    assert all(variant["alert_only_false_closures"]["count"] for variant in results.values())
