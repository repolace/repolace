import base64
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_REPO_ROOT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

MIN_WEBHOOK_SECRET_CHARS = 16


def _check_secret_length(value: str | None, name: str) -> str | None:
    """Short webhook secrets are guessable; empty means unset for the optional ones (the example file ships `NAME=`)."""
    if value and len(value) < MIN_WEBHOOK_SECRET_CHARS:
        raise ValueError(f"{name} must be at least {MIN_WEBHOOK_SECRET_CHARS} characters")
    return value


def _check_origin(value: str, name: str) -> str:
    """`http(s)://host[:port]`, with a trailing slash dropped; anything else raises. `value` is already stripped."""
    problem = f"{name} must be an http(s) origin, such as https://example.com"
    if any(c in "\\?#@" or c.isspace() or not c.isprintable() for c in value):
        raise ValueError(problem)
    parts = urlsplit(value)
    _ = parts.port  # raises ValueError on a port that is not a number in range
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path not in ("", "/"):
        raise ValueError(problem)
    return f"{parts.scheme}://{parts.netloc}"


def parse_account_ids(raw: str | None) -> frozenset[int] | None:
    """`ALLOWED_INSTALLATION_ACCOUNT_IDS` as a set of GitHub account ids; unset or blank means no restriction (None)."""
    items = [item.strip() for item in (raw or "").split(",") if item.strip()]
    return frozenset(int(item) for item in items) if items else None


class ApiSettings(BaseSettings):
    # In compose the `api` container loads infra/api.env, not the repository .env, so its
    # environment holds only what is read here and in `UiSettings`. Add a field here and add it to
    # infra/api.env.example too; `api/tests/test_api_env_example.py` holds the two equal.
    model_config = SettingsConfigDict(env_file=_REPO_ROOT_ENV_FILE, extra="ignore")

    database_url: str
    redis_url: str
    celery_broker_url: str

    github_app_id: str
    github_app_slug: str
    github_app_private_key_base64: str
    github_app_webhook_secret: str
    api_base_url: str = "http://localhost:8000"
    #: Comma-separated GitHub account ids whose installations of the App are accepted. Unset or empty:
    #: every account is. `BillingSettings` reads the same variable for the sign-in repository list.
    allowed_installation_account_ids: str | None = None

    @field_validator("github_app_webhook_secret")
    @classmethod
    def _webhook_secret_long_enough(cls, value: str) -> str:
        if len(value) < MIN_WEBHOOK_SECRET_CHARS:
            raise ValueError(f"GITHUB_APP_WEBHOOK_SECRET must be at least {MIN_WEBHOOK_SECRET_CHARS} characters")
        return value

    @field_validator("allowed_installation_account_ids")
    @classmethod
    def _account_ids_are_integers(cls, value: str | None) -> str | None:
        parse_account_ids(value)  # raises ValueError on a non-integer entry
        return value

    @property
    def installation_account_ids(self) -> frozenset[int] | None:
        return parse_account_ids(self.allowed_installation_account_ids)

    @property
    def github_app_private_key(self) -> str:
        return base64.b64decode(self.github_app_private_key_base64).decode("utf-8")


@lru_cache
def get_settings() -> ApiSettings:
    return ApiSettings()


class UiSettings(BaseSettings):
    """Only what `mount_ui` needs, so building the app never requires the database or GitHub values."""

    model_config = SettingsConfigDict(env_file=_REPO_ROOT_ENV_FILE, extra="ignore")

    #: Comma-separated `Host` values the UI and API answer to (DNS-rebinding guard).
    #: Add a tunnel hostname here; `UI_ALLOWED_HOSTS=localhost,127.0.0.1,[::1],my.tunnel.example`.
    ui_allowed_hosts: str = "localhost,127.0.0.1,[::1]"
    #: The public website's origin: the app's header and footer link to its benchmark, docs and other pages.
    ui_site_url: str = "https://repolace.rounakkumarsingh.com"

    #: Tempo's origin, which the task page's Timeline is read from (by this process, never the browser).
    #: Empty: no Timeline.
    tempo_url: str = ""
    #: The bearer token that reads traces. Not the one that sends them (`TELEMETRY_OTLP_TOKEN`).
    tempo_token: str = ""

    @field_validator("tempo_url")
    @classmethod
    def _tempo_url_is_an_origin(cls, value: str) -> str:
        value = value.strip()
        return _check_origin(value, "TEMPO_URL") if value else ""

    @field_validator("ui_site_url")
    @classmethod
    def _site_url_is_an_origin(cls, value: str) -> str:
        return _check_origin(value.strip(), "UI_SITE_URL")


class SiteSettings(BaseSettings):
    """The public site process (`repolace_api.site`). Deliberately its own class: that process must
    never need the GitHub App, the broker or the UI allowlist, and the API must never learn the
    site's secrets. Listed in infra/site.env.example."""

    model_config = SettingsConfigDict(env_file=_REPO_ROOT_ENV_FILE, extra="ignore")

    #: `Host` values the public site answers to; anything else is a 400.
    site_allowed_hosts: str = "localhost,127.0.0.1,[::1]"
    #: A role that can INSERT into `waitlist_signups` and nothing else. Unset: the form answers 503.
    site_database_url: str | None = None
    #: Cloudflare Turnstile. Both set turns the check on (and the widget); neither set leaves only
    #: the honeypot and the rate limit.
    turnstile_site_key: str | None = None
    turnstile_secret_key: str | None = None
    #: Trust `CF-Connecting-IP` when the TCP peer is loopback or private (the tunnel connector).
    site_trust_cf_ip: bool = True
    #: The app's origin, where `/sign-in` sends visitors. Empty turns sign-in off: `/sign-in` goes to the waitlist.
    site_app_url: str = "https://app-repolace.rounakkumarsingh.com"

    @field_validator("site_app_url")
    @classmethod
    def _app_url_is_an_origin(cls, value: str) -> str:
        """Empty, or `http(s)://host[:port]` (a trailing slash is dropped). It becomes a redirect target."""
        value = value.strip()
        return _check_origin(value, "SITE_APP_URL") if value else ""


class BillingSettings(BaseSettings):
    """Stripe billing, GitHub sign-in and the daily spending cap. Listed in infra/api.env.example.

    The Stripe fields are optional: unset, the billing routes answer 503. Sign-in is not: every repo
    and task route requires it, so the API refuses to start without it (`access_startup_error`)
    unless `dev_no_auth` is set on a loopback-only install.

    Use a restricted key (`rk_`) with the minimum permissions: Checkout Sessions, Customers,
    Customer Portal sessions and Subscriptions (read). Never a live key from a laptop.
    """

    model_config = SettingsConfigDict(env_file=_REPO_ROOT_ENV_FILE, extra="ignore")

    stripe_secret_key: str | None = None
    #: The signing secret of the webhook endpoint (`whsec_...`; `stripe listen` prints one locally).
    stripe_webhook_secret: str | None = None
    #: The Price id (`price_...`) of the paid monthly plan.
    stripe_price_id: str | None = None
    #: Signs the session cookie. At least 32 random characters.
    session_secret: str | None = None
    #: The GitHub App's OAuth client id and secret ("Request user authorization").
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: str | None = None
    #: Where Stripe and GitHub send the browser back to. Same variable as `ApiSettings.api_base_url`.
    api_base_url: str = "http://localhost:8000"
    #: Local development only: no sign-in, every repository visible. Refused at start-up unless every
    #: allowed host is loopback and the base URL is plain http (`access_startup_error`).
    dev_no_auth: bool = False
    #: Same variable as `ApiSettings.allowed_installation_account_ids`: sign-in lists only repositories of
    #: installations whose account id is here (unset or empty: all).
    allowed_installation_account_ids: str | None = None
    #: The most the whole install may spend on model calls in 24 hours, in US dollars, checked when a
    #: task is enqueued (`repolace_api.spend_cap`). Empty or 0 turns it off. On by default, because a
    #: variable nobody set on a public host must not mean unlimited.
    daily_spend_cap_usd: Decimal = Field(default=Decimal(10), ge=0)

    @field_validator("daily_spend_cap_usd", mode="before")
    @classmethod
    def _empty_cap_is_off(cls, value: object) -> object:
        return 0 if isinstance(value, str) and not value.strip() else value

    @field_validator("stripe_webhook_secret")
    @classmethod
    def _stripe_secret_long_enough(cls, value: str | None) -> str | None:
        return _check_secret_length(value, "STRIPE_WEBHOOK_SECRET")

    @field_validator("allowed_installation_account_ids")
    @classmethod
    def _account_ids_are_integers(cls, value: str | None) -> str | None:
        parse_account_ids(value)
        return value

    @property
    def installation_account_ids(self) -> frozenset[int] | None:
        return parse_account_ids(self.allowed_installation_account_ids)

    @property
    def cookie_secure(self) -> bool:
        return self.api_base_url.lower().startswith("https://")

    @property
    def stripe_ready(self) -> bool:
        return bool(self.stripe_secret_key and self.stripe_webhook_secret and self.stripe_price_id)

    @property
    def signin_ready(self) -> bool:
        return bool(self.github_oauth_client_id and self.github_oauth_client_secret and self.session_secret and len(self.session_secret) >= 32)


@lru_cache
def get_billing_settings() -> BillingSettings:
    return BillingSettings()


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})  # as `ui.security.normalise_host` writes them


def access_startup_error(billing: BillingSettings, allowed_hosts: list[str]) -> str | None:
    """Why the API must not start, or None. Checked in the app's lifespan.

    Without sign-in every repo and task route would be open, so either sign-in is configured or the
    install is explicitly local (`DEV_NO_AUTH`, reachable only on loopback, no https base URL).
    """
    if billing.dev_no_auth:
        public = [h for h in allowed_hosts if h not in LOOPBACK_HOSTS]
        if public:
            return f"DEV_NO_AUTH is set but UI_ALLOWED_HOSTS names non-loopback hosts: {', '.join(public)}"
        if billing.cookie_secure:
            return "DEV_NO_AUTH is set but API_BASE_URL is https, which means a public deployment"
        return None
    if not billing.signin_ready:
        return (
            "sign-in is not configured (GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET and a SESSION_SECRET of "
            "32+ characters); every repo and task route needs it. For a local-only install set DEV_NO_AUTH=1"
        )
    public = [h for h in allowed_hosts if h not in LOOPBACK_HOSTS]
    if public and not billing.cookie_secure:
        return (
            f"UI_ALLOWED_HOSTS names non-loopback hosts ({', '.join(public)}) but API_BASE_URL is not https, so the "
            "session cookie would be sent without Secure over plain http"
        )
    return None
