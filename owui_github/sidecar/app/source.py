"""Source archives for the dev sandbox's image builds: GET /v1/source/<owner>/<repo>/<commit>.tar.gz.

A Dockerfile that builds from a GitHub repository takes it as a named build context instead of running `git fetch` itself
(compose: `additional_contexts: {<name>: "https://github.com/<owner>/<repo>.git#<commit>"}`). On the host, BuildKit fetches that
context from GitHub. The dev sandbox cannot reach GitHub, so its build scripts (dev_sandbox/build-test.sh and stack-test.sh in
the compose repo) ask here and swap the context for the extracted archive: the same bytes, without opening GitHub to the sandbox.

The endpoint takes no key (the sandbox holds none), so it serves only what anyone may read:
  - a repository named in SOURCE_REPOS (owner/name, comma separated; empty = off),
  - at a full 40-hex commit id, which names immutable content,
  - fetched anonymously, without the token: a private repository fails, even if it is listed.
The archive is the checked-out tree without .git, as BuildKit's git context gives it to a build (a checkout, so .gitattributes
export-ignore does not apply, unlike GitHub's own archives). A repository with submodules is refused, because the host's build
would include them and this archive would not. Archives are cached by commit; the oldest go when there are more than KEEP.
"""

import asyncio
import os
import re
import secrets
import shutil
import tarfile
from pathlib import Path

from . import policy

GITHUB = os.environ.get("GITHUB_GIT_URL", "https://github.com").rstrip("/")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
TIMEOUT = 900
KEEP = 12


class SourceError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def allowed_repos(text: str) -> set[str]:
    out = set()
    for item in (text or "").split(","):
        item = item.strip()
        if item:
            owner, repo = policy.split_repo(item, "")
            out.add(f"{owner}/{repo}".lower())
    return out


class Sources:
    def __init__(self, cache: Path, repos: set[str]):
        self.cache = cache
        self.repos = repos
        self.locks: dict[str, asyncio.Lock] = {}

    async def _git(self, *args: str, cwd: Path) -> None:
        # no token and no credential helper: only public repositories can be read
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        proc = await asyncio.create_subprocess_exec("git", *args, cwd=cwd, env=env,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise SourceError(504, f"git {args[0]} timed out after {TIMEOUT} s")
        if proc.returncode:
            raise SourceError(502, f"git {args[0]} failed (a private repository cannot be served): "
                                   f"{err.decode(errors='replace').strip()[-300:]}")

    async def archive(self, owner: str, repo: str, commit: str) -> Path:
        owner, repo = policy.check_name(owner, "owner"), policy.check_name(repo.removesuffix(".git"), "repo")
        if not self.repos:
            raise SourceError(503, "source archives are off: SOURCE_REPOS is empty")
        if f"{owner}/{repo}".lower() not in self.repos:
            raise SourceError(403, f"{owner}/{repo} is not in SOURCE_REPOS")
        if not COMMIT_RE.fullmatch(commit):
            raise SourceError(400, "the commit must be a full 40-character hex id (a branch or tag can move)")
        out = self.cache / f"{owner}__{repo}__{commit}.tar.gz"
        async with self.locks.setdefault(out.name, asyncio.Lock()):
            if out.exists():
                out.touch()
                return out
            self.cache.mkdir(parents=True, exist_ok=True)
            work = self.cache / f".work-{secrets.token_hex(4)}"
            work.mkdir()
            try:
                await self._git("init", "-q", ".", cwd=work)
                await self._git("fetch", "-q", "--depth", "1", f"{GITHUB}/{owner}/{repo}.git", commit, cwd=work)
                await self._git("-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD", cwd=work)
                if (work / ".gitmodules").exists():
                    raise SourceError(422, f"{owner}/{repo} has submodules, which this archive would leave out")
                part = out.with_suffix(".part")
                await asyncio.to_thread(_tar, work, part)
                part.replace(out)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            self._prune()
            return out

    def _prune(self) -> None:
        kept = sorted(self.cache.glob("*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in kept[KEEP:]:
            old.unlink(missing_ok=True)


def _tar(work: Path, dest: Path) -> None:
    with tarfile.open(dest, "w:gz") as tar:
        for path in sorted(work.iterdir()):
            if path.name != ".git":
                tar.add(path, arcname=path.name)
