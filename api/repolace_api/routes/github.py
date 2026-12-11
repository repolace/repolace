import hashlib
import hmac
import json
from datetime import UTC, datetime

import httpx
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from repolace_shared.db.models import GithubInstallation
from repolace_shared.github.client import GithubClient, RepoListTooLargeError
from sqlalchemy.ext.asyncio import AsyncSession

from repolace_api.bodies import read_capped_body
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
    body = await read_capped_body(request)
    _verify_signature(body, x_hub_signature_256, settings.github_app_webhook_secret)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        log.info("github.webhook.ignored", github_event=x_github_event, reason="body is not a JSON object")
        return {"status": "ok"}

    installation_id = _installation_id(payload)
    structlog.contextvars.bind_contextvars(installation_id=installation_id)
    # Not `event=`: structlog's first parameter has that name, so passing it again is a TypeError.
    log.info("github.webhook", github_event=x_github_event, action=payload.get("action"))

    if installation_id is None:
        log.info("github.webhook.ignored", github_event=x_github_event, reason="no installation id")
    elif x_github_event == "installation":
        await _handle_installation_event(payload, installation_id, db, github, settings)
    elif x_github_event == "installation_repositories":
        await _sync_installation(installation_id, db, github, settings)
    else:
        log.info("github.webhook.ignored", github_event=x_github_event)

    return {"status": "ok"}


def _installation_id(payload: dict) -> int | None:
    installation = payload.get("installation")
    installation_id = installation.get("id") if isinstance(installation, dict) else None
    return installation_id if isinstance(installation_id, int) and not isinstance(installation_id, bool) else None


def _verify_signature(body: bytes, signature: str | None, secret: str) -> None:
    if signature is None:
        raise HTTPException(status_code=401, detail="missing signature")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    # Bytes, not str: compare_digest raises TypeError on a str with non-ASCII characters.
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise HTTPException(status_code=401, detail="invalid signature")


async def _handle_installation_event(
    payload: dict, installation_id: int, db: AsyncSession, github: GithubClient, settings: ApiSettings
) -> None:
    action = payload.get("action")

    if action in ("created", "unsuspend"):
        await _sync_installation(installation_id, db, github, settings)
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


async def _sync_installation(installation_id: int, db: AsyncSession, github: GithubClient, settings: ApiSettings) -> None:
    try:
        await sync_installation(installation_id, db, github, settings.installation_account_ids)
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
    except RepoListTooLargeError as exc:
        log.error("github.installation.too_many_repos", installation_id=installation_id, error=str(exc))
        raise HTTPException(status_code=502, detail="installation has too many repositories to sync") from exc
