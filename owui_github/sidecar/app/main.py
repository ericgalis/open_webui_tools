"""github-tool sidecar.

Holds the GitHub token so Open WebUI never does. Listens on :8000 on the Docker network only
(no published port). The Open WebUI tool authenticates with a shared API key and the Open
WebUI user id. Reads work on any branch; writes only ever touch WRITE_BRANCH.

With WORKSPACE_API_KEY set, the coding-agent runner (not Open WebUI) can also clone repos into and fetch them in
/fast/workspace, and publish a local branch to WRITE_BRANCH (app/workspace.py), with its own key.
"""

import logging
import os
import secrets
import sys
from pathlib import Path

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import policy
from .exceptions import Exceptions
from .gh import GitHub, GitHubError
from .renovate import Renovate
from .source import Sources, SourceError, allowed_repos
from .workspace import Workspace, WorkspaceError

log = logging.getLogger("github-tool")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


class Config:
    def __init__(self):
        missing = [k for k in ("GITHUB_TOKEN", "SIDECAR_API_KEY") if not os.environ.get(k)]
        if missing:
            sys.exit(f"missing required env vars: {', '.join(missing)}")
        self.token = os.environ["GITHUB_TOKEN"]
        self.api_key = os.environ["SIDECAR_API_KEY"]
        if len(self.api_key) < 32:
            sys.exit("SIDECAR_API_KEY must be at least 32 characters")
        self.write_branch = policy.check_name(os.environ.get("WRITE_BRANCH", "dev"), "WRITE_BRANCH")
        self.blocked_prefixes = [
            p.strip() for p in os.environ.get("BLOCKED_PATH_PREFIXES", ".github/workflows/").split(",") if p.strip()
        ]
        self.allowed_users = {u.strip() for u in os.environ.get("ALLOWED_OWUI_USER_IDS", "").split(",") if u.strip()}
        self.workspace_key = os.environ.get("WORKSPACE_API_KEY", "")
        # logins besides the token's own whose issues and comments the pipeline may act on (default: none)
        self.trusted_authors = [a.strip() for a in os.environ.get("TRUSTED_AUTHORS", "").split(",") if a.strip()]
        if self.workspace_key and len(self.workspace_key) < 32:
            sys.exit("WORKSPACE_API_KEY must be at least 32 characters")
        self.workspace_root = Path(os.environ.get("WORKSPACE", "/fast/workspace"))
        # the private repo whose package-exceptions.txt a Decision issue's /accept comment may append to (owner/name; empty = off)
        self.exceptions_repo = os.environ.get("EXCEPTIONS_REPO", "").strip()
        if self.exceptions_repo:
            policy.split_repo(self.exceptions_repo, "")
        # public repositories (owner/name, comma separated) whose commits the dev sandbox may fetch as build contexts (source.py)
        self.source_repos = allowed_repos(os.environ.get("SOURCE_REPOS", ""))


cfg = Config()
http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10))
github = GitHub(http, cfg)
workspace = Workspace(cfg.workspace_root, cfg.token, cfg.write_branch, tuple(cfg.blocked_prefixes))
exceptions = Exceptions(github, cfg)
renovate = Renovate(github, cfg)
sources = Sources(Path(os.environ.get("SOURCE_CACHE", "/tmp/source-cache")), cfg.source_repos)

app = FastAPI(title="github-tool", docs_url=None, redoc_url=None, openapi_url=None)


def authorize(authorization: str = Header(""), x_owui_user_id: str = Header("")) -> str:
    if not secrets.compare_digest(authorization.encode(), f"Bearer {cfg.api_key}".encode()):
        raise HTTPException(401, "invalid api key")
    if not x_owui_user_id:
        raise HTTPException(400, "missing X-OWUI-User-Id header")
    if cfg.allowed_users and x_owui_user_id not in cfg.allowed_users:
        raise HTTPException(403, "this Open WebUI user is not allowed to use the GitHub tool")
    return x_owui_user_id


def authorize_workspace(authorization: str = Header("")) -> None:
    if not cfg.workspace_key:
        raise HTTPException(503, "workspace endpoints are off: WORKSPACE_API_KEY is not set")
    if not secrets.compare_digest(authorization.encode(), f"Bearer {cfg.workspace_key}".encode()):
        raise HTTPException(401, "invalid api key")


def authorize_issues(authorization: str = Header(""), x_owui_user_id: str = Header("")) -> str:
    """Issue and pull-request endpoints take Open WebUI's key (with a user id) or the runner's workspace key."""
    if cfg.workspace_key and secrets.compare_digest(authorization.encode(), f"Bearer {cfg.workspace_key}".encode()):
        return "runner"
    return authorize(authorization, x_owui_user_id)


@app.exception_handler(WorkspaceError)
async def _workspace_error(request: Request, exc: WorkspaceError):
    return JSONResponse({"error": "workspace_error", "message": exc.message}, status_code=exc.status)


@app.exception_handler(SourceError)
async def _source_error(request: Request, exc: SourceError):
    return JSONResponse({"error": "source_error", "message": exc.message}, status_code=exc.status)


@app.exception_handler(policy.PolicyError)
async def _policy_error(request: Request, exc: policy.PolicyError):
    return JSONResponse({"error": "not_allowed", "message": str(exc)}, status_code=400)


@app.exception_handler(GitHubError)
async def _github_error(request: Request, exc: GitHubError):
    status = exc.status if exc.status in (400, 403, 404, 409, 413, 415, 422, 429) else 502
    return JSONResponse({"error": "github_error", "status": exc.status, "message": exc.message}, status_code=status)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/v1/whoami")
async def whoami(user: str = Depends(authorize)):
    return {
        "github_login": await github.login(),
        "write_branch": cfg.write_branch,
        "blocked_path_prefixes": cfg.blocked_prefixes,
    }


@app.get("/v1/repos")
async def list_repos(query: str = "", max_results: int = Query(30, ge=1, le=100), user: str = Depends(authorize)):
    return {"results": await github.list_repos(query, max_results)}


@app.get("/v1/repo")
async def repo_info(repo: str, user: str = Depends(authorize)):
    return await github.repo_info(*await github.resolve(repo))


@app.get("/v1/tree")
async def tree(
    repo: str,
    ref: str | None = None,
    path: str = "",
    max_entries: int = Query(500, ge=1, le=5000),
    user: str = Depends(authorize),
):
    return await github.tree(*await github.resolve(repo), ref, path, max_entries)


@app.get("/v1/file")
async def read_file(
    repo: str,
    path: str,
    ref: str | None = None,
    offset: int = Query(0, ge=0),
    max_chars: int = Query(40000, ge=1000, le=200000),
    user: str = Depends(authorize),
):
    meta, text = await github.read_file(*await github.resolve(repo), path, ref)
    return {"file": meta, **policy.page_text(text, offset, max_chars)}


@app.get("/v1/commits")
async def commits(
    repo: str,
    ref: str | None = None,
    path: str | None = None,
    max_results: int = Query(20, ge=1, le=100),
    user: str = Depends(authorize),
):
    return {"results": await github.commits(*await github.resolve(repo), ref, path, max_results)}


@app.get("/v1/compare")
async def compare(repo: str, base: str | None = None, head: str | None = None, user: str = Depends(authorize)):
    return await github.compare(*await github.resolve(repo), base, head)


@app.get("/v1/search/code")
async def search_code(
    query: str, repo: str | None = None, max_results: int = Query(20, ge=1, le=50), user: str = Depends(authorize)
):
    return {"results": await github.search_code(query, repo, max_results)}


@app.get("/v1/pulls")
async def pulls(repo: str, state: str = Query("open", pattern="^(open|closed|all)$"), user: str = Depends(authorize)):
    return {"results": await github.pulls(*await github.resolve(repo), state)}


class Change(BaseModel):
    path: str
    content: str | None = None
    delete: bool = False


class CommitRequest(BaseModel):
    repo: str
    message: str
    changes: list[Change] = Field(min_length=1)
    requested_by: str | None = None


class PullRequestRequest(BaseModel):
    repo: str
    title: str
    body: str = ""
    draft: bool = False
    closes: list[int] = []             # Feature issue numbers: "Closes #N" lines in the PR body
    requested_by: str | None = None


@app.post("/v1/commit")
async def commit(req: CommitRequest, user: str = Depends(authorize)):
    owner, repo = await github.resolve(req.repo)
    result = await github.commit(owner, repo, req.message, [c.model_dump() for c in req.changes], req.requested_by)
    log.info("owui user %s committed to %s/%s@%s: %s", user, owner, repo, cfg.write_branch, result.get("commit"))
    return result


@app.post("/v1/pull-request")
async def pull_request(req: PullRequestRequest, user: str = Depends(authorize_issues)):
    owner, repo = await github.resolve(req.repo)
    result = await github.open_pull_request(owner, repo, req.title, req.body, req.draft, req.requested_by, req.closes)
    log.info("owui user %s pull request %s/%s: %s", user, owner, repo, result.get("link"))
    return result


class IssueRequest(BaseModel):
    repo: str
    title: str
    body: str = ""
    labels: list[str] = []
    parent: int | None = None          # an Epic's issue number: the new issue becomes its sub-issue
    requested_by: str | None = None


class IssueCommentRequest(BaseModel):
    repo: str
    number: int
    body: str
    requested_by: str | None = None


def only_runner(user: str, labels) -> None:
    """A Decision issue is what lets a comment change the exceptions file, so only the runner's key (the audit) may make or label one."""
    if "type:decision" in (labels or []) and user != "runner":
        raise policy.PolicyError("the type:decision label is only for the audit")


@app.post("/v1/issue")
async def create_issue(req: IssueRequest, user: str = Depends(authorize_issues)):
    only_runner(user, req.labels)
    owner, repo = await github.resolve(req.repo)
    result = await github.create_issue(owner, repo, req.title, req.body, req.labels, req.parent, req.requested_by)
    log.info("owui user %s created issue %s/%s#%s", user, owner, repo, result["number"])
    return result


@app.post("/v1/issue/comment")
async def comment_issue(req: IssueCommentRequest, user: str = Depends(authorize_issues)):
    owner, repo = await github.resolve(req.repo)
    return await github.comment_issue(owner, repo, req.number, req.body, req.requested_by)


class IssueUpdateRequest(BaseModel):
    repo: str
    number: int
    body: str | None = None            # replaces the whole body
    labels: list[str] | None = None    # replaces all labels
    requested_by: str | None = None


@app.get("/v1/issue")
async def get_issue(repo: str, number: int, user: str = Depends(authorize_issues)):
    return await github.get_issue(*await github.resolve(repo), number)


@app.get("/v1/issues")
async def list_issues(repo: str, labels: str = "", state: str = "open", limit: int = Query(50, ge=1, le=200),
                      user: str = Depends(authorize_issues)):
    found = await github.list_issues(*await github.resolve(repo), [x for x in labels.split(",") if x], state, limit)
    return {"results": found}


@app.post("/v1/issue/update")
async def update_issue(req: IssueUpdateRequest, user: str = Depends(authorize_issues)):
    only_runner(user, req.labels)
    owner, repo = await github.resolve(req.repo)
    result = await github.update_issue(owner, repo, req.number, req.body, req.labels, req.requested_by)
    log.info("%s updated issue %s/%s#%s", user, owner, repo, req.number)
    return result


class ExceptionsRequest(BaseModel):
    repo: str
    number: int


@app.post("/v1/exceptions/apply")
async def apply_exceptions(req: ExceptionsRequest, _: None = Depends(authorize_workspace)):
    """Apply the user's new `/accept` comments on one Decision issue (exceptions.py). Only the workspace key may ask."""
    result = await exceptions.apply(req.repo, req.number)
    if result["applied"]:
        log.info("exceptions: %d line(s) added for %s#%s", len(result["applied"]), req.repo, req.number)
    return result


class EndRequest(BaseModel):
    repo: str
    number: int
    gone: bool = False


@app.post("/v1/exceptions/end")
async def end_exceptions(req: EndRequest, _: None = Depends(authorize_workspace)):
    """Close an automatically accepted Decision issue whose acceptance is over (exceptions.py): the audit asks, daily. Only the workspace key."""
    result = await exceptions.end_auto(req.repo, req.number, req.gone)
    log.info("exceptions: closed %s#%s, automatic acceptance over (%d line(s) removed)", req.repo, req.number, len(result["removed"]))
    return result


class DeclineRequest(BaseModel):
    repo: str
    number: int
    reason: str


@app.post("/v1/exceptions/decline")
async def decline_exceptions(req: DeclineRequest, user: str = Depends(authorize_issues)):
    """Take back what was accepted automatically on one Decision issue (exceptions.py). Declining only removes accepted risk, so Open WebUI's
    key (the Product Owner, on the user's word) may ask, as well as the runner's."""
    result = await exceptions.decline(req.repo, req.number, req.reason)
    log.info("%s declined the automatic acceptance on %s#%s (%d line(s) removed)", user, req.repo, req.number, len(result["removed"]))
    return result


@app.get("/v1/renovate/pulls")
async def renovate_pulls(repo: str, user: str = Depends(authorize_issues)):
    """Renovate's open pull requests (renovate.py), with their head commit, for the runner's sandbox test."""
    return {"results": await renovate.pulls(repo)}


class RenovateMergeRequest(BaseModel):
    repo: str
    number: int
    sha: str


@app.post("/v1/renovate/merge")
async def renovate_merge(req: RenovateMergeRequest, _: None = Depends(authorize_workspace)):
    """Merge one routine Renovate pull request at the commit the runner tested. The runner's key only: Open WebUI cannot merge."""
    result = await renovate.merge(req.repo, req.number, req.sha)
    log.info("runner merged routine Renovate PR %s#%s at %s", req.repo, req.number, req.sha[:12])
    return result


class CloneRequest(BaseModel):
    repo: str
    name: str | None = None


class FetchRequest(BaseModel):
    name: str


class PublishRequest(BaseModel):
    name: str
    branch: str


@app.post("/v1/workspace/clone")
async def workspace_clone(req: CloneRequest, _: None = Depends(authorize_workspace)):
    result = await workspace.clone(req.repo, req.name)
    log.info("cloned %s into /fast/workspace/%s", result["source"], result["name"])
    return result


@app.post("/v1/workspace/fetch")
async def workspace_fetch(req: FetchRequest, _: None = Depends(authorize_workspace)):
    return await workspace.fetch(req.name)


@app.post("/v1/workspace/sync")
async def workspace_sync(req: FetchRequest, _: None = Depends(authorize_workspace)):
    result = await workspace.sync(req.name)
    log.info("synced %s of %s from %s: %s (%s)", result["published_to"], result["source"], result["branch"],
             result["commit"], result["how"])
    return result


@app.post("/v1/workspace/publish")
async def workspace_publish(req: PublishRequest, _: None = Depends(authorize_workspace)):
    result = await workspace.publish(req.name, req.branch)
    log.info("published %s of %s to %s: %s (%s)", req.branch, result["source"], result["published_to"],
             result["commit"], result["how"])
    return result


@app.get("/v1/source/{owner}/{repo}/{commit}.tar.gz")
async def source_archive(owner: str, repo: str, commit: str):
    """One commit of a public repository named in SOURCE_REPOS, as a gzip tar of its tree, for the dev sandbox's builds (source.py).
    No key: the sandbox holds none, and nothing here is private."""
    path = await sources.archive(owner, repo, commit)
    log.info("source archive %s/%s@%s served", owner, repo, commit[:12])
    return FileResponse(path, media_type="application/gzip")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
