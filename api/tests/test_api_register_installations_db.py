"""The admin command that fills a fresh database from the App's existing installations."""

import httpx
import pytest
from repolace_api.register_installations import register_installations
from repolace_shared.db.models import GithubInstallation, RegisteredRepo
from repolace_shared.github.client import RepoListTooLargeError
from repolace_shared.github.schemas import Installation, Repository
from sqlalchemy import select

pytestmark = [pytest.mark.anyio, pytest.mark.db]


def installation(installation_id: int, login: str, **overrides) -> Installation:
    account = {"login": login, "id": installation_id, "type": "Organization"}
    return Installation.model_validate({"id": installation_id, "account": account, **overrides})


def repository(repo_id: int, owner: str) -> Repository:
    return Repository.model_validate(
        {
            "id": repo_id,
            "name": f"r{repo_id}",
            "full_name": f"{owner}/r{repo_id}",
            "owner": {"login": owner},
            "default_branch": "main",
            "private": False,
        }
    )


class AppGithub:
    def __init__(self, repos: dict[int, list[Repository]], *installations: Installation):
        self._repos = repos
        self._installations = {i.id: i for i in installations}

    async def list_app_installations(self) -> list[Installation]:
        return list(self._installations.values())

    async def get_installation(self, installation_id: int) -> Installation:
        return self._installations[installation_id]

    async def list_installation_repos(self, installation_id: int) -> list[Repository]:
        if installation_id not in self._repos:
            request = httpx.Request("GET", "https://api.github.test/installation/repositories")
            raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(500, request=request))
        return self._repos[installation_id]


def two_accounts() -> AppGithub:
    return AppGithub(
        {1: [repository(11, "acme")], 2: [repository(21, "zeta"), repository(22, "zeta")]},
        installation(1, "acme"),
        installation(2, "zeta"),
    )


async def full_names(session) -> list[str]:
    session.expire_all()
    return sorted((await session.execute(select(RegisteredRepo.full_name))).scalars())


async def test_a_fresh_database_gets_every_installation(db_session, db_session_factory):
    assert await register_installations(db_session_factory, two_accounts()) == 0

    assert await full_names(db_session) == ["acme/r11", "zeta/r21", "zeta/r22"]


async def test_running_it_again_adds_nothing(db_session, db_session_factory):
    await register_installations(db_session_factory, two_accounts())
    await register_installations(db_session_factory, two_accounts())

    assert await full_names(db_session) == ["acme/r11", "zeta/r21", "zeta/r22"]


async def test_one_installation_id_leaves_the_others_alone(db_session, db_session_factory):
    await register_installations(db_session_factory, two_accounts(), installation_id=1)

    assert await full_names(db_session) == ["acme/r11"]


async def test_a_failing_installation_is_counted_and_the_rest_are_registered(db_session, db_session_factory):
    github = AppGithub({2: [repository(21, "zeta")]}, installation(1, "acme"), installation(2, "zeta"))

    assert await register_installations(db_session_factory, github) == 1

    assert await full_names(db_session) == ["zeta/r21"]
    assert await db_session.get(GithubInstallation, 1) is None


async def test_a_repo_list_over_the_page_cap_fails_that_installation_and_deactivates_nothing(
    db_session, db_session_factory
):
    class FirstTooLarge(AppGithub):
        async def list_installation_repos(self, installation_id: int) -> list[Repository]:
            if installation_id == 1:
                raise RepoListTooLargeError("too many")
            return await super().list_installation_repos(installation_id)

    await register_installations(db_session_factory, two_accounts())
    github = FirstTooLarge({2: [repository(21, "zeta")]}, installation(1, "acme"), installation(2, "zeta"))

    assert await register_installations(db_session_factory, github) == 1

    db_session.expire_all()
    active = select(RegisteredRepo.full_name).where(RegisteredRepo.is_active).order_by(RegisteredRepo.full_name)
    # acme's repo is untouched; zeta, listed after it, was still synced (r22 gone).
    assert list((await db_session.execute(active)).scalars()) == ["acme/r11", "zeta/r21"]


async def test_a_suspended_installation_is_recorded_with_no_active_repos(db_session, db_session_factory):
    await register_installations(db_session_factory, two_accounts())
    suspended = AppGithub({}, installation(1, "acme", suspended_at="2026-12-01T10:00:00Z"))

    assert await register_installations(db_session_factory, suspended) == 0

    db_session.expire_all()
    assert (await db_session.get(GithubInstallation, 1)).suspended_at is not None
    active = select(RegisteredRepo.full_name).where(RegisteredRepo.is_active).order_by(RegisteredRepo.full_name)
    assert list((await db_session.execute(active)).scalars()) == ["zeta/r21", "zeta/r22"]


async def test_a_sync_after_an_unsuspend_clears_the_timestamp(db_session, db_session_factory):
    suspended = AppGithub({}, installation(1, "acme", suspended_at="2026-12-01T10:00:00Z"))
    await register_installations(db_session_factory, suspended)

    await register_installations(db_session_factory, two_accounts())

    db_session.expire_all()
    assert (await db_session.get(GithubInstallation, 1)).suspended_at is None


async def test_an_account_off_the_allowlist_is_skipped_not_failed(db_session, db_session_factory):
    failed = await register_installations(db_session_factory, two_accounts(), allowed_account_ids=frozenset({2}))

    assert failed == 0
    assert await full_names(db_session) == ["zeta/r21", "zeta/r22"]
    assert await db_session.get(GithubInstallation, 1) is None


async def test_a_suspended_installation_off_the_allowlist_is_not_recorded(db_session, db_session_factory):
    github = AppGithub({}, installation(1, "acme", suspended_at="2026-01-01T00:00:00Z"))

    assert await register_installations(db_session_factory, github, allowed_account_ids=frozenset({2})) == 0

    assert await db_session.get(GithubInstallation, 1) is None
