"""Synthetic contract tests for ``bridge.signup.count_day``.

All accounts, campaigns, dates and conversion values below are fabricated.
The module only describes the aggregation contract; it is not a live check.
"""

import pytest

from bridge.signup import count_day

FIELDS = (
    "account_id,campaign_id,campaign_name,attribution_setting,"
    "conversions,date_start,date_stop"
)
ACCOUNT = "12345678"
PRODUCT = "X9"
DATE = "2026-01-03"
WINDOW = "7d_click"
EVENT = "offsite_conversion.fb_pixel_custom.SignUp"
CORE = ["9100"]


def conversions(value, event=EVENT):
    return [{"action_type": event, "value": value}]


def row(
    campaign="9100",
    value="2",
    *,
    account=ACCOUNT,
    product=PRODUCT,
    window=WINDOW,
    date=DATE,
    event=EVENT,
    conv=None,
):
    """Build one synthetic report row, defaulting to an in-scope SignUp."""
    return {
        "account_id": account,
        "campaign_id": campaign,
        "campaign_name": f"{product} CA",
        "attribution_setting": window,
        "date_start": date,
        "date_stop": date,
        "conversions": conversions(value, event) if conv is None else conv,
    }


def report(*rows, fields=FIELDS):
    return {"params": {"fields": fields}, "data": list(rows)}


def count(rep, **overrides):
    args = {
        "report": rep,
        "product": PRODUCT,
        "account": ACCOUNT,
        "date": DATE,
        "window": WINDOW,
        "campaigns": CORE,
    }
    args.update(overrides)
    return count_day(**args)


def test_explicit_zero_is_accepted_and_returns_zero():
    assert count(report(row(value="0"))) == 0


def test_multiple_required_campaigns_are_summed():
    rep = report(row("9100", "2"), row("9200", "3"))
    assert count(rep, campaigns=["9100", "9200"]) == 5


def test_successful_aggregate_is_a_plain_int():
    rep = report(row("9100", "2"), row("9200", "3"))
    total = count(rep, campaigns=["9100", "9200"])

    assert type(total) is int
    assert total == 5


def test_campaigns_outside_requested_scope_are_ignored():
    rep = report(row("9100", "2"), row("9500", "7"))
    assert count(rep) == 2


def test_missing_required_campaign_is_rejected():
    with pytest.raises(ValueError):
        count(report(row("9100", "2")), campaigns=["9100", "9200"])


def test_duplicate_rows_for_a_required_campaign_are_rejected():
    with pytest.raises(ValueError):
        count(report(row("9100", "2"), row("9100", "3")))


@pytest.mark.parametrize(
    "rep",
    [
        report(row(account="87654321")),
        report(row(window="28d_click")),
        report(row(date="2026-01-04")),
        report(row(product="X8")),
    ],
    ids=["account", "window", "date", "product"],
)
def test_rows_outside_the_requested_scope_are_rejected(rep):
    with pytest.raises(ValueError):
        count(rep)


@pytest.mark.parametrize(
    "fields",
    [
        "account_id,campaign_id,campaign_name,attribution_setting,date_start,date_stop",
        "account_id,campaign_id,campaign_name,conversions,date_start,date_stop",
        "account_id,campaign_id,conversions,date_start,date_stop",
    ],
    ids=["no-conversions", "no-attribution-setting", "no-campaign-name"],
)
def test_missing_requested_fields_are_rejected(fields):
    with pytest.raises(ValueError):
        count(report(row(), fields=fields))


def test_report_without_params_or_data_is_rejected():
    with pytest.raises(ValueError):
        count({"data": [row()]})

    with pytest.raises(ValueError):
        count({"params": {"fields": FIELDS}})


def test_actions_lead_does_not_substitute_for_conversions():
    item = row()
    del item["conversions"]
    item["actions"] = [{"action_type": "lead", "value": "2"}]

    with pytest.raises(ValueError):
        count(report(item))


@pytest.mark.parametrize(
    "event",
    [
        "offsite_conversion.fb_pixel_custom.Signup",
        "offsite_conversion.fb_pixel_custom.signup",
        "offsite_conversion.fb_pixel_custom.Lead",
        "offsite_conversion.fb_pixel_custom.Purchase",
        "omni_signup",
    ],
    ids=["mixed-case", "lower-case", "lead", "purchase", "wrong-name"],
)
def test_wrong_event_name_or_case_is_rejected(event):
    with pytest.raises(ValueError):
        count(report(row(event=event)))


def test_duplicate_events_within_one_row_are_rejected():
    duplicate = conversions("2") + conversions("3")

    with pytest.raises(ValueError):
        count(report(row(conv=duplicate)))


@pytest.mark.parametrize("value", ["2.5", "-1", "-0.5", "", "two", None])
def test_decimal_negative_and_non_numeric_values_are_rejected(value):
    with pytest.raises(ValueError):
        count(report(row(value=value)))


@pytest.mark.parametrize(
    "rep, overrides",
    [
        (report(), {}),
        (report(row(conv=[])), {}),
        (report(row()), {"campaigns": []}),
    ],
    ids=["no-data", "no-conversions", "no-campaigns"],
)
def test_empty_lists_are_rejected(rep, overrides):
    with pytest.raises(ValueError):
        count(rep, **overrides)
