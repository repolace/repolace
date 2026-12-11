"""Register the GitHub App's existing installations in this database.

For a fresh deployment: GitHub only sends an `installation` webhook when something changes, so an
App that was installed before this database existed is never announced to it.

    repolace-register-installations                       # every installation of the App
    repolace-register-installations --installation-id 123

Safe to run again. It makes nothing visible by itself: each user must sign in afterwards, which is
what records the repositories they may see.
"""

import argparse
import asyncio
import sys

import httpx
import structlog
from repolace_shared.db.session import create_engine, create_session_factory
from repolace_shared.github.client import GithubClient, RepoListTooLargeError
from repolace_shared.github.schemas import Installation
from repolace_shared.logging import configure_logging
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repolace_api.config import get_settings
from repolace_api.github_sync import account_allowed, deactivate_all_repos, sync_installation, upsert_installation

log = structlog.get_logger()


async def handle_suspended(installation: Installation, db: AsyncSession) -> None:
    """A suspended installation: GitHub lists it, but refuses it a token, so its repos can't be read."""
    # What the webhook's `suspend` leaves behind: the installation recorded, none of its repos active.
    await upsert_installation(installation, db)
    await deactivate_all_repos(installation.id, db)
    await db.commit()
    log.info("register.installation.suspended", installation_id=installation.id)


async def register_installations(
    session_factory: async_sessionmaker[AsyncSession],
    github: GithubClient,
    installation_id: int | None = None,
    allowed_account_ids: frozenset[int] | None = None,
) -> int:
    """Sync one installation, or all of them. Returns how many failed; one failure doesn't stop the rest.

    An installation whose account is not in `allowed_account_ids` is skipped (logged, not a failure).
    """
    if installation_id is None:
        installations = await github.list_app_installations()
    else:
        installations = [await github.get_installation(installation_id)]
    log.info("register.found", installation_count=len(installations))

    failed = 0
    for installation in installations:
        if not account_allowed(installation, allowed_account_ids):
            log.warning(
                "register.installation.skipped",
                installation_id=installation.id,
                account_id=installation.account.id,
                account=installation.account.login,
                reason="account not in ALLOWED_INSTALLATION_ACCOUNT_IDS",
            )
            continue
        # A session each, so a failed installation leaves nothing half-written for the next commit.
        try:
            async with session_factory() as db:
                if installation.suspended_at is not None:
                    await handle_suspended(installation, db)
                else:
                    await sync_installation(installation.id, db, github, allowed_account_ids)
        except (httpx.HTTPError, RepoListTooLargeError, SQLAlchemyError) as exc:
            failed += 1
            log.error(
                "register.installation.failed",
                installation_id=installation.id,
                account=installation.account.login,
                error=str(exc),
            )
    return failed


async def _run(installation_id: int | None) -> int:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    github = GithubClient(settings.github_app_id, settings.github_app_private_key)
    try:
        return await register_installations(
            create_session_factory(engine), github, installation_id, settings.installation_account_ids
        )
    finally:
        await github.aclose()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Register the GitHub App's existing installations in this database.")
    parser.add_argument("--installation-id", type=int, help="only this installation (default: all of them)")
    args = parser.parse_args()
    configure_logging("register-installations")
    sys.exit(1 if asyncio.run(_run(args.installation_id)) else 0)


if __name__ == "__main__":
    main()
