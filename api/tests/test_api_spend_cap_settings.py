"""`DAILY_SPEND_CAP_USD`: on by default, off only when someone says so."""

from decimal import Decimal

import pytest
from pydantic import ValidationError
from repolace_api.config import BillingSettings
from repolace_api.spend_cap import daily_spend_cap


def load(monkeypatch, value: str | None) -> BillingSettings:
    if value is None:
        monkeypatch.delenv("DAILY_SPEND_CAP_USD", raising=False)
    else:
        monkeypatch.setenv("DAILY_SPEND_CAP_USD", value)
    return BillingSettings(_env_file=None)


def test_unset_is_ten_dollars(monkeypatch):
    assert daily_spend_cap(load(monkeypatch, None)) == Decimal(10)


@pytest.mark.parametrize("value", ["", "  ", "0", "0.00"])
def test_empty_or_zero_is_no_cap(monkeypatch, value):
    assert daily_spend_cap(load(monkeypatch, value)) is None


def test_a_value_is_used_as_written(monkeypatch):
    assert daily_spend_cap(load(monkeypatch, "25.50")) == Decimal("25.50")


@pytest.mark.parametrize("value", ["-1", "ten", "nan", "inf"])
def test_a_bad_value_is_refused_rather_than_read_as_no_cap(monkeypatch, value):
    with pytest.raises(ValidationError):
        load(monkeypatch, value)
