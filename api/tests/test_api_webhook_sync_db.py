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
from repolace_shared.github.schemas import Installation, Repository
from sqlalchemy import select

pytestmark = [pytest.mark.anyio, pytest.mark.db]

SECRET = "webhook-secret"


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


async def deliver(session_factory, github: SyncGithub, event: str, action: str) -> httpx.Response:
    app = FastAPI()
    app.include_router(github_router)
    app.state.session_factory = session_factory
    app.dependency_overrides[get_github_client] = lambda: github
    app.dependency_overrides[get_settings] = Settings
    body = json.dumps({"action": action, "installation": {"id": INSTALLATION_ID}}).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/github/webhook", content=body, headers={"X-Hub-Signature-256": signature, "X-GitHub-Event": event}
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
