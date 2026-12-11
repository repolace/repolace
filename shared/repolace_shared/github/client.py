from urllib.parse import quote

import httpx
import structlog

from repolace_shared.github.auth import (
    DEFAULT_MIN_TTL_SECONDS,
    GITHUB_API_BASE,
    InstallationTokenCache,
    build_app_jwt,
)
from repolace_shared.github.schemas import Branch, Installation, Issue, PullRequest, Repository
from repolace_shared.github.transport import RetryingTransport

log = structlog.get_logger()

_PAGE_SIZE = 100
_MAX_PAGES = 50


class RepoListTooLargeError(RuntimeError):
    """An installation has more repositories than the page cap lets us read.

    Raised instead of returning what was read: the sync deactivates every repository missing from
    the list, so a truncated one would deactivate real repositories.
    """


class BranchList(list[Branch]):
    """The branches seen, and whether the page cap cut the listing short.

    A caller that needs to know a branch does NOT exist must not trust a
    truncated list: it asks `get_branch` instead.
    """

    truncated: bool = False


class GithubClient:
    def __init__(
        self, app_id: str, private_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._app_id = app_id
        self._private_key = private_key
        self._token_cache = InstallationTokenCache(app_id, private_key)
        self._http = httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            headers={"Accept": "application/vnd.github+json"},
            # Generous: the connection these run over is not always a good one.
            timeout=httpx.Timeout(30.0, connect=15.0),
            transport=RetryingTransport(transport),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_installation_token(
        self, installation_id: int, min_ttl_seconds: float = DEFAULT_MIN_TTL_SECONDS
    ) -> str:
        """Mint (or reuse) an installation token.

        Public because `git push` needs one outside of any API call, and needs
        it minted at push time rather than at task start -- see
        ``repolace_shared.git.workspace.installation_token_provider``.
        """
        return await self._token_cache.get_token(installation_id, self._http, min_ttl_seconds=min_ttl_seconds)

    async def get_installation(self, installation_id: int) -> Installation:
        app_jwt = build_app_jwt(self._app_id, self._private_key)
        response = await self._http.get(
            f"/app/installations/{installation_id}",
            headers={"Authorization": f"Bearer {app_jwt}"},
        )
        response.raise_for_status()
        return Installation.model_validate(response.json())

    async def list_app_installations(self) -> list[Installation]:
        """Every account that has installed the App, suspended ones included."""
        installations: list[Installation] = []
        page = 1
        while True:
            response = await self._http.get(
                "/app/installations",
                headers={"Authorization": f"Bearer {build_app_jwt(self._app_id, self._private_key)}"},
                params={"per_page": _PAGE_SIZE, "page": page},
            )
            response.raise_for_status()
            batch = response.json()
            installations.extend(Installation.model_validate(item) for item in batch)
            if len(batch) < _PAGE_SIZE:
                break
            page += 1
            if page > _MAX_PAGES:
                log.warning("github.pagination.max_pages_exceeded", endpoint="app/installations")
                break
        return installations

    async def list_installation_repos(self, installation_id: int) -> list[Repository]:
        """The complete list, or `RepoListTooLargeError`. Never a partial one."""
        token = await self._token_cache.get_token(installation_id, self._http)
        repos: list[Repository] = []
        page = 1
        while True:
            response = await self._http.get(
                "/installation/repositories",
                headers={"Authorization": f"token {token}"},
                params={"per_page": _PAGE_SIZE, "page": page},
            )
            response.raise_for_status()
            batch = response.json()["repositories"]
            # One page past the cap is requested only to tell "exactly full" from "there is more".
            if page > _MAX_PAGES and batch:
                raise RepoListTooLargeError(
                    f"installation {installation_id} has more than {_MAX_PAGES * _PAGE_SIZE} repositories; "
                    "refusing to use a partial list"
                )
            repos.extend(Repository.model_validate(repo) for repo in batch)
            if len(batch) < _PAGE_SIZE:
                break
            page += 1
        return repos

    async def list_repo_open_issues(self, installation_id: int, owner: str, repo: str) -> list[Issue]:
        token = await self._token_cache.get_token(installation_id, self._http)
        issues: list[Issue] = []
        page = 1
        while True:
            response = await self._http.get(
                f"/repos/{owner}/{repo}/issues",
                headers={"Authorization": f"token {token}"},
                params={"state": "open", "per_page": _PAGE_SIZE, "page": page},
            )
            response.raise_for_status()
            batch = response.json()
            issues.extend(Issue.model_validate(issue) for issue in batch)
            if len(batch) < _PAGE_SIZE:
                break
            page += 1
            if page > _MAX_PAGES:
                log.warning("github.pagination.max_pages_exceeded", owner=owner, repo=repo)
                break
        return [issue for issue in issues if not issue.is_pull_request]

    async def list_branches(self, installation_id: int, owner: str, repo: str) -> BranchList:
        token = await self._token_cache.get_token(installation_id, self._http)
        branches = BranchList()
        page = 1
        while True:
            response = await self._http.get(
                f"/repos/{owner}/{repo}/branches",
                headers={"Authorization": f"token {token}"},
                params={"per_page": _PAGE_SIZE, "page": page},
            )
            response.raise_for_status()
            batch = response.json()
            branches.extend(Branch.model_validate(branch) for branch in batch)
            if len(batch) < _PAGE_SIZE:
                break
            page += 1
            if page > _MAX_PAGES:
                log.warning("github.pagination.max_pages_exceeded", owner=owner, repo=repo)
                branches.truncated = True
                break
        return branches

    async def branch_exists(self, installation_id: int, owner: str, repo: str, name: str) -> bool:
        """Ask GitHub about one branch. `name` is URL-quoted (slashes kept: they are part of the name)."""
        token = await self._token_cache.get_token(installation_id, self._http)
        response = await self._http.get(
            f"/repos/{owner}/{repo}/branches/{quote(name, safe='/')}",
            headers={"Authorization": f"token {token}"},
        )
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def create_pull_request(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
    ) -> PullRequest:
        """Open a PR from the agent branch against the task's target branch.

        ``head`` must already exist on the remote: GitHub resolves it server
        side, so the branch has to be pushed before this is called.
        """
        token = await self._token_cache.get_token(installation_id, self._http)
        response = await self._http.post(
            f"/repos/{owner}/{repo}/pulls",
            headers={"Authorization": f"token {token}"},
            json={"title": title, "body": body, "head": head, "base": base},
        )
        response.raise_for_status()
        pull_request = PullRequest.model_validate(response.json())
        log.info(
            "github.pull_request.created",
            owner=owner,
            repo=repo,
            number=pull_request.number,
            head=head,
            base=base,
        )
        return pull_request
