import hashlib
import hmac
import json
from datetime import UTC, datetime

import httpx
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from repolace_shared.db.models import GithubInstallation
from repolace_shared.github.client import GithubClient
from sqlalchemy.ext.asyncio import AsyncSession

from repolace_api.config import ApiSettings, get_settings
from repolace_api.deps import get_db, get_github_client
from repolace_api.github_sync import deactivate_all_repos, sync_installation

router = APIRouter(prefix="/github", tags=["github"])
log = structlog.get_logger()


@router.get("/install")
def install(settings: ApiSettings = Depends(get_settings)) -> RedirectResponse:
    return RedirectResponse(f"https://github.com/apps/{settings.github_app_slug}/installations/new")


@router.get("/callback")
async def callback(installation_id: int | None = None, setup_action: str | None = None) -> RedirectResponse:
    """Where GitHub sends the browser after an install (the App's Setup URL).

    The query string carries no proof of who is calling, so nothing here may read or write state or
    call GitHub. The signed `installation` and `installation_repositories` webhooks do the repository
    sync. This only sends the browser through sign-in, so the user's own token re-reads which
    repositories they can access and the new ones show up in `/ui/repos`.
    """
    log.info("github.callback", installation_id=installation_id, setup_action=setup_action)
    return RedirectResponse("/auth/github/login?next=/ui/repos", status_code=303)


@router.post("/webhook")
async def webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    settings: ApiSettings = Depends(get_settings),
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> dict[str, str]:
    body = await request.body()
    _verify_signature(body, x_hub_signature_256, settings.github_app_webhook_secret)
    payload = json.loads(body)

    installation_id = payload.get("installation", {}).get("id")
    structlog.contextvars.bind_contextvars(installation_id=installation_id)
    # Not `event=`: structlog's first parameter has that name, so passing it again is a TypeError.
    log.info("github.webhook", github_event=x_github_event, action=payload.get("action"))

    if x_github_event == "installation":
        await _handle_installation_event(payload, db, github)
    elif x_github_event == "installation_repositories":
        await _handle_installation_repositories_event(payload, db, github)
    else:
        log.info("github.webhook.ignored", github_event=x_github_event)

    return {"status": "ok"}


def _verify_signature(body: bytes, signature: str | None, secret: str) -> None:
    if signature is None:
        raise HTTPException(status_code=401, detail="missing signature")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="invalid signature")


async def _handle_installation_event(payload: dict, db: AsyncSession, github: GithubClient) -> None:
    action = payload["action"]
    installation_id = payload["installation"]["id"]

    if action in ("created", "unsuspend"):
        await _sync_installation(installation_id, db, github)
        return

    if action == "suspend":
        installation = await db.get(GithubInstallation, installation_id)
        if installation is not None:
            installation.suspended_at = datetime.now(UTC)

    if action in ("suspend", "deleted"):
        await deactivate_all_repos(installation_id, db)
        await db.commit()
    else:
        log.info("github.webhook.installation.ignored", action=action)


async def _handle_installation_repositories_event(payload: dict, db: AsyncSession, github: GithubClient) -> None:
    installation_id = payload["installation"]["id"]
    await _sync_installation(installation_id, db, github)


async def _sync_installation(installation_id: int, db: AsyncSession, github: GithubClient) -> None:
    try:
        await sync_installation(installation_id, db, github)
    except httpx.HTTPStatusError as exc:
        log.error(
            "github.api.error",
            installation_id=installation_id,
            status_code=exc.response.status_code,
            url=str(exc.request.url),
        )
        raise HTTPException(status_code=502, detail="GitHub API error") from exc
    except httpx.RequestError as exc:
        log.error("github.api.unreachable", installation_id=installation_id, error=str(exc))
        raise HTTPException(status_code=502, detail="GitHub API unreachable") from exc
