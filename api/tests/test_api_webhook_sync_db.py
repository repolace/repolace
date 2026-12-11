"""The signed `installation` and `installation_repositories` webhooks write the repository rows.

Database-backed, and driven through the HTTP route so the signature check, the dispatch and the
GitHub error mapping are all in the path.
"""

import hashlib
import hmac
import json

import httpx
import pytest
from api_support import INSTALLATION_ID, seed_repo
from fastapi import FastAPI
from repolace_api.config import get_settings
from repolace_api.deps import get_github_client
from repolace_api.routes.github import router as github_router
from repolace_shared.db.models import GithubInstallation, RegisteredRepo
from repolace_shared.github.client import RepoListTooLargeError
from repolace_shared.github.schemas import Installation, Repository
from sqlalchemy import select

pytestmark = [pytest.mark.anyio, pytest.mark.db]

SECRET = "webhook-secret-of-16+chars"


def repository(repo_id: int, name: str, **overrides) -> Repository:
    fields = {
        "id": repo_id,
        "name": name,
        "full_name": f"acme/{name}",
        "owner": {"login": "acme"},
        "default_branch": "main",
        "private": False,
    }
    return Repository.model_validate({**fields, **overrides})


class SyncGithub:
    def __init__(self, *repos: Repository, error: Exception | None = None):
        self._repos = list(repos)
        self._error = error

    async def get_installation(self, installation_id: int) -> Installation:
        if self._error is not None:
            raise self._error
        return Installation.model_validate(
            {"id": installation_id, "account": {"login": "acme", "id": 1, "type": "Organization"}}
        )

    async def list_installation_repos(self, installation_id: int) -> list[Repository]:
        return list(self._repos)


class Settings:
    github_app_webhook_secret = SECRET
    installation_account_ids = None


class OnlyAccount2(Settings):
    installation_account_ids = frozenset({2})


async def post_webhook(
    session_factory, github: SyncGithub, body, headers: dict, settings: type = Settings
) -> httpx.Response:
    app = FastAPI()
    app.include_router(github_router)
    app.state.session_factory = session_factory
    app.dependency_overrides[get_github_client] = lambda: github
    app.dependency_overrides[get_settings] = settings
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/github/webhook", content=body, headers=headers)


def signed(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


async def deliver(
    session_factory, github: SyncGithub, event: str, action: str, settings: type = Settings
) -> httpx.Response:
    body = json.dumps({"action": action, "installation": {"id": INSTALLATION_ID}}).encode()
    return await post_webhook(
        session_factory, github, body, {"X-Hub-Signature-256": signed(body), "X-GitHub-Event": event}, settings
    )


async def repos_by_id(session) -> dict[int, RegisteredRepo]:
    session.expire_all()
    rows = (await session.execute(select(RegisteredRepo))).scalars().all()
    return {row.github_repo_id: row for row in rows}


async def test_created_registers_the_installation_and_its_repos(db_session, db_session_factory):
    github = SyncGithub(repository(1, "one"), repository(2, "two", private=True))

    response = await deliver(db_session_factory, github, "installation", "created")

    assert response.status_code == 200
    installation = await db_session.get(GithubInstallation, INSTALLATION_ID)
    assert installation.account_login == "acme"
    rows = await repos_by_id(db_session)
    assert {r.full_name for r in rows.values()} == {"acme/one", "acme/two"}
    assert rows[2].private is True and all(r.is_active for r in rows.values())


async def test_a_resync_updates_known_repos_and_deactivates_missing_ones(db_session, db_session_factory):
    await seed_repo(db_session, github_repo_id=1, name="old-name", full_name="acme/old-name", is_active=False)
    await seed_repo(db_session, github_repo_id=2, name="removed", full_name="acme/removed")

    await deliver(db_session_factory, SyncGithub(repository(1, "new-name")), "installation_repositories", "removed")

    rows = await repos_by_id(db_session)
    assert rows[1].full_name == "acme/new-name" and rows[1].is_active is True
    assert rows[2].is_active is False


async def test_an_event_we_do_not_handle_is_acknowledged(db_session, db_session_factory):
    response = await deliver(db_session_factory, SyncGithub(), "push", "none")

    assert response.status_code == 200
    assert await repos_by_id(db_session) == {}


async def test_a_github_error_is_a_502_and_writes_nothing(db_session, db_session_factory):
    request = httpx.Request("GET", "https://api.github.test/app/installations/1")
    error = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))

    response = await deliver(db_session_factory, SyncGithub(error=error), "installation", "created")

    assert response.status_code == 502
    assert await repos_by_id(db_session) == {}


async def test_a_repo_list_over_the_page_cap_is_a_502_and_deactivates_nothing(db_session, db_session_factory):
    class TooMany(SyncGithub):
        async def list_installation_repos(self, installation_id: int) -> list[Repository]:
            raise RepoListTooLargeError("too many")

    await seed_repo(db_session, github_repo_id=1)

    response = await deliver(db_session_factory, TooMany(), "installation_repositories", "added")

    assert response.status_code == 502
    assert (await repos_by_id(db_session))[1].is_active is True


async def test_an_installation_of_an_account_not_on_the_allowlist_is_acknowledged_and_writes_nothing(
    db_session, db_session_factory
):
    response = await deliver(db_session_factory, SyncGithub(repository(1, "one")), "installation", "created", OnlyAccount2)

    assert response.status_code == 200
    assert await repos_by_id(db_session) == {}
    assert await db_session.get(GithubInstallation, INSTALLATION_ID) is None


async def test_an_installation_of_an_allowed_account_syncs(db_session, db_session_factory):
    class OnlyAccount1(Settings):
        installation_account_ids = frozenset({1})

    await deliver(db_session_factory, SyncGithub(repository(1, "one")), "installation", "created", OnlyAccount1)

    assert set(await repos_by_id(db_session)) == {1}


async def test_a_non_ascii_signature_is_401_not_a_crash(db_session_factory):
    headers = {"X-Hub-Signature-256": "sha256=\u00e9".encode("latin-1"), "X-GitHub-Event": "ping"}

    response = await post_webhook(db_session_factory, SyncGithub(), b"{}", headers)

    assert response.status_code == 401


@pytest.mark.parametrize(
    "payload", [b"[]", b"null", b"42", b"not json", b"{}", b'{"installation": 5}', b'{"installation": {"id": "x"}}']
)
async def test_a_signed_payload_of_the_wrong_shape_is_ignored_not_a_500(db_session, db_session_factory, payload):
    for event in ("installation", "installation_repositories"):
        headers = {"X-Hub-Signature-256": signed(payload), "X-GitHub-Event": event}

        response = await post_webhook(db_session_factory, SyncGithub(repository(1, "one")), payload, headers)

        assert response.status_code == 200
    assert await repos_by_id(db_session) == {}


async def test_an_installation_event_without_an_action_is_ignored(db_session, db_session_factory):
    body = json.dumps({"installation": {"id": INSTALLATION_ID}}).encode()
    headers = {"X-Hub-Signature-256": signed(body), "X-GitHub-Event": "installation"}

    response = await post_webhook(db_session_factory, SyncGithub(repository(1, "one")), body, headers)

    assert response.status_code == 200
    assert await repos_by_id(db_session) == {}


async def test_a_body_over_a_megabyte_is_413_by_content_length_and_while_streaming(db_session_factory):
    big = b"x" * 1_000_001
    headers = {"X-Hub-Signature-256": signed(big), "X-GitHub-Event": "push"}

    assert (await post_webhook(db_session_factory, SyncGithub(), big, headers)).status_code == 413

    async def chunks():  # no Content-Length: the cap has to hold on what arrives
        for _ in range(11):
            yield b"x" * 100_000

    assert (await post_webhook(db_session_factory, SyncGithub(), chunks(), headers)).status_code == 413
