"""Writing a GitHub App installation and its repositories to the database.

Shared by the webhook (`routes/github.py`) and the admin command (`register_installations.py`), so
there is one set of rules for what a registered repository is. GitHub errors propagate as `httpx`
errors; each caller decides what they mean.
"""

from datetime import datetime

import structlog
from repolace_shared.db.models import GithubInstallation, RegisteredRepo
from repolace_shared.github.client import GithubClient
from repolace_shared.github.schemas import Installation, Repository
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()


def account_allowed(installation: Installation, allowed_account_ids: frozenset[int] | None) -> bool:
    """None (`ALLOWED_INSTALLATION_ACCOUNT_IDS` unset or empty) allows every account."""
    return allowed_account_ids is None or installation.account.id in allowed_account_ids


async def sync_installation(
    installation_id: int,
    db: AsyncSession,
    github: GithubClient,
    allowed_account_ids: frozenset[int] | None = None,
) -> int | None:
    """Make the database match what GitHub says about one installation. Commits; returns the repo count.

    Returns None, writing nothing, for an installation whose account is not in `allowed_account_ids`.
    """
    installation = await github.get_installation(installation_id)
    if not account_allowed(installation, allowed_account_ids):
        log.warning(
            "github.installation.refused",
            installation_id=installation_id,
            account_id=installation.account.id,
            account=installation.account.login,
        )
        return None
    repos = await github.list_installation_repos(installation_id)

    await upsert_installation(installation, db)
    await _upsert_repos(installation_id, repos, db)
    await db.commit()
    log.info("github.installation.synced", installation_id=installation_id, repo_count=len(repos))
    return len(repos)


async def upsert_installation(installation: Installation, db: AsyncSession) -> GithubInstallation:
    row = await db.get(GithubInstallation, installation.id)
    if row is None:
        row = GithubInstallation(id=installation.id)
        db.add(row)
    row.account_login = installation.account.login
    row.account_id = installation.account.id
    row.account_type = installation.account.type
    # Both directions: a sync after an unsuspend must clear the old timestamp.
    row.suspended_at = datetime.fromisoformat(installation.suspended_at) if installation.suspended_at else None
    return row


async def deactivate_all_repos(installation_id: int, db: AsyncSession) -> None:
    await db.execute(
        update(RegisteredRepo).where(RegisteredRepo.installation_id == installation_id).values(is_active=False)
    )


async def _upsert_repos(installation_id: int, repos: list[Repository], db: AsyncSession) -> None:
    existing_rows = (
        (await db.execute(select(RegisteredRepo).where(RegisteredRepo.installation_id == installation_id)))
        .scalars()
        .all()
    )
    existing_by_repo_id = {row.github_repo_id: row for row in existing_rows}

    seen_repo_ids: set[int] = set()
    for repo in repos:
        seen_repo_ids.add(repo.id)
        row = existing_by_repo_id.get(repo.id)
        if row is None:
            db.add(
                RegisteredRepo(
                    installation_id=installation_id,
                    github_repo_id=repo.id,
                    owner=repo.owner.login,
                    name=repo.name,
                    full_name=repo.full_name,
                    default_branch=repo.default_branch,
                    private=repo.private,
                    is_active=True,
                )
            )
        else:
            row.owner = repo.owner.login
            row.name = repo.name
            row.full_name = repo.full_name
            row.default_branch = repo.default_branch
            row.private = repo.private
            row.is_active = True

    for row in existing_rows:
        if row.github_repo_id not in seen_repo_ids:
            row.is_active = False
