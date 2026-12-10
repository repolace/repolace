"""Secret length, the installation allowlist setting and the cookie signer's handling of odd input."""

import pytest
from api_billing_support import SESSION_SECRET, settings
from pydantic import ValidationError
from repolace_api.config import ApiSettings, parse_account_ids
from repolace_api.sessions import sign, unsign

API_FIELDS = {
    "database_url": "x",
    "redis_url": "x",
    "celery_broker_url": "x",
    "github_app_id": "1",
    "github_app_slug": "s",
    "github_app_private_key_base64": "eA==",
}


def api_settings(**overrides) -> ApiSettings:
    return ApiSettings(_env_file=None, **{**API_FIELDS, "github_app_webhook_secret": "w" * 16, **overrides})


@pytest.mark.parametrize("secret", ["", "short", "w" * 15])
def test_a_short_or_empty_github_webhook_secret_is_refused(secret):
    with pytest.raises(ValidationError):
        api_settings(github_app_webhook_secret=secret)


def test_a_sixteen_character_github_webhook_secret_is_accepted():
    assert api_settings().github_app_webhook_secret == "w" * 16


def test_a_short_stripe_webhook_secret_is_refused_but_empty_means_unset():
    with pytest.raises(ValidationError):
        settings(stripe_webhook_secret="whsec_short")
    assert settings(stripe_webhook_secret="").stripe_ready is False
    assert settings(stripe_webhook_secret=None).stripe_ready is False


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, None), ("", None), (" , ", None), ("1", {1}), (" 1, 22 ,333", {1, 22, 333})]
)
def test_the_account_allowlist_parses(raw, expected):
    assert parse_account_ids(raw) == expected
    assert api_settings(allowed_installation_account_ids=raw).installation_account_ids == expected
    assert settings(allowed_installation_account_ids=raw).installation_account_ids == expected


def test_a_non_integer_account_id_is_refused():
    with pytest.raises(ValidationError):
        api_settings(allowed_installation_account_ids="1,abc")
    with pytest.raises(ValidationError):
        settings(allowed_installation_account_ids="abc")


@pytest.mark.parametrize("token", ["\u00e9.abc", "abc.\u00e9", "\u202e.\u202e", "a\u0000\u00e9.b"])
def test_a_non_ascii_cookie_is_none_not_an_exception(token):
    assert unsign(token, "session", SESSION_SECRET) is None


def test_a_valid_cookie_still_round_trips():
    assert unsign(sign("session", {"uid": "a"}, SESSION_SECRET, max_age=60), "session", SESSION_SECRET)["uid"] == "a"
