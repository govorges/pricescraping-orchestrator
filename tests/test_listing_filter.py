"""The worker's tests for its listing filter (pricescraping-worker/tests/test_query.py), run
against the orchestrator's copy of the rules. The two files change together."""

from __future__ import annotations

from orchestrator.listing_filter import QueryFilter
from orchestrator.schemas import FilterSettings, QueryObject


def _q(**kw) -> QueryObject:
    base = dict(id="q", Content="RTX 5090")
    base.update(kw)
    return QueryObject(**base)


def test_require_content_injected_into_include():
    f = QueryFilter(_q())
    assert f.is_valid_listing(["NVIDIA RTX 5090 Gaming OC"], 2000.0) is True


def test_content_match_ignores_spaces():
    f = QueryFilter(_q())
    assert f.is_valid_listing(["rtx5090 blower card"], 2000.0) is True


def test_exclude_or_rejects():
    f = QueryFilter(_q(Exclude=["waterblock"]))
    verdict = f.is_valid_listing(["RTX 5090 waterblock kit"], 2000.0)
    assert verdict != True  # noqa: E712 - explicit: a rejection string
    assert "waterblock" in verdict


def test_price_below_minimum_rejected():
    f = QueryFilter(_q(MinimumValue=500))
    assert f.is_valid_listing(["RTX 5090"], 100.0) != True  # noqa: E712


def test_price_above_maximum_rejected():
    f = QueryFilter(_q(MaximumValue=3000))
    assert f.is_valid_listing(["RTX 5090"], 4000.0) != True  # noqa: E712


def test_none_maximum_allows_any_high_price():
    f = QueryFilter(_q(MaximumValue=None))
    assert f.is_valid_listing(["RTX 5090"], 999_999.0) is True


def test_include_and_operator_requires_all_phrases():
    f = QueryFilter(
        _q(Include=["gaming", "oc"], IncludeSettings=FilterSettings(operator="and"))
    )
    assert f.is_valid_listing(["RTX 5090 Gaming OC"], 2000.0) is True
    assert f.is_valid_listing(["RTX 5090 Gaming"], 2000.0) != True  # noqa: E712


def test_case_sensitive_include():
    f = QueryFilter(
        _q(
            Content="rtx",
            Include=["OC"],
            IncludeSettings=FilterSettings(operator="and", case_sensitive=True, require_content=False),
        )
    )
    assert f.is_valid_listing(["RTX 5090 oc"], 2000.0) != True  # noqa: E712
    assert f.is_valid_listing(["RTX 5090 OC"], 2000.0) is True
