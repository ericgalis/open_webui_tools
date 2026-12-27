"""Renovate's pull requests, for the coding-agent runner: list them, and merge a routine one after the runner tested it in the dev sandbox.

Merging is the one write here that lands on the default branch, so it is allowed only for a pull request that is, at the moment of the merge:

  * open, into the default branch, from a `renovate/` branch of the same repository (never a fork);
  * opened by a trusted author (Renovate runs with the owner's own fine-grained token);
  * labelled `routine` by renovate.json, and not `stateful`, `runtime-version` or `major`;
  * at exactly the commit the runner tested (GitHub refuses the merge if the head moved since);
  * nothing but image references: every changed file is a compose file or a Dockerfile, every changed line is an `image:` or `FROM` line
    (or blank, or a comment), and each file names the same images before and after, so only tags and digests move.

After the merge, the pull request's `renovate/` branch is deleted (since 2026-12-27). A merged branch that stays counts against
Renovate's branch limit, and Renovate keeps it for the stack's next update. Five such branches held every slot from 12-22 to 12-27, so no
PR was opened. The delete is only ever of the branch just merged. When it fails (already deleted, or GitHub refuses), the merge still
stands, and the answer says so.

Those checks are made here, from GitHub's own answers, not taken from the caller. Like exceptions.py's one file write, the merge does not go
through GitHub.req, whose write policy refuses anything but the write branch.
"""

import re
from collections import Counter

from . import policy
from .gh import API, GitHubError, _error_message

PREFIX = "renovate/"
ROUTINE = "routine"
NEVER = {"stateful", "runtime-version", "major"}
MAX_FILES = 30
COMPOSE = re.compile(r"(^|/)(docker-)?compose(\.[\w-]+)?\.ya?ml$")
DOCKERFILE = re.compile(r"(^|/)([\w.-]*\.)?Dockerfile(\.[\w-]+)?$")
IMAGE = re.compile(r"""^\s*image:\s*["']?(?P<ref>[^\s"'#]+)["']?\s*(#.*)?$""")
FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<ref>\S+)(\s+AS\s+\S+)?\s*$", re.I)
QUIET = re.compile(r"^\s*(#.*)?$")
VAR = re.compile(r"^\$\{\w+:?-(?P<ref>[^}]+)\}$")
SHA = re.compile(r"^[0-9a-f]{40}$")


def image_name(ref: str) -> str:
    """The repository part of an image reference: `postgres:16.5@sha256:..` -> `postgres`, `${X:-ghcr.io/a/b:1}` -> `ghcr.io/a/b`."""
    m = VAR.match(ref)
    ref = (m.group("ref") if m else ref).split("@", 1)[0]
    head, _, last = ref.rpartition("/")
    return (head + "/" if head else "") + last.split(":", 1)[0]


def patch_problems(filename: str, patch: str | None) -> list[str]:
    """Why one changed file is more than a tag or digest move ([] when it is only that)."""
    if not (COMPOSE.search(filename) or DOCKERFILE.search(filename)):
        return [f"{filename} is not a compose file or a Dockerfile"]
    if patch is None:
        return [f"{filename}: GitHub gave no diff (binary or too large)"]
    out, before, after = [], Counter(), Counter()
    line_re = IMAGE if COMPOSE.search(filename) else FROM
    for line in patch.splitlines():
        if line.startswith("@@") or line[:1] not in ("+", "-"):
            continue
        text = line[1:]
        m = line_re.match(text)
        if m:
            (after if line[0] == "+" else before)[image_name(m.group("ref"))] += 1
        elif not QUIET.match(text):
            out.append(f"{filename}: a changed line is not an image reference: {text.strip()[:80]}")
    if before != after:
        out.append(f"{filename}: the images named change ({', '.join(sorted(before))} -> {', '.join(sorted(after))}), not only their tags")
    return out


class Renovate:
    def __init__(self, github, cfg):
        self.gh, self.cfg = github, cfg

    @staticmethod
    def _view(p: dict) -> dict:
        return {"number": p["number"], "title": p["title"], "head": p["head"]["ref"], "head_sha": p["head"]["sha"],
                "base": p["base"]["ref"], "base_sha": p["base"]["sha"], "labels": sorted(x["name"] for x in p.get("labels", [])),
                "author": (p.get("user") or {}).get("login", ""), "link": p["html_url"]}

    async def pulls(self, repo: str) -> list[dict]:
        """Open pull requests from this repository's own `renovate/` branches into its default branch, by trusted authors."""
        owner, name = await self.gh.resolve(repo)
        meta = await self.gh.req("GET", f"/repos/{owner}/{name}")
        trusted = await self.gh.trusted_authors()
        data = await self.gh.req("GET", f"/repos/{owner}/{name}/pulls", params={"state": "open", "per_page": 50})
        return [self._view(p) for p in data
                if p["head"]["ref"].startswith(PREFIX) and (p["head"].get("repo") or {}).get("full_name") == f"{owner}/{name}"
                and p["base"]["ref"] == meta["default_branch"] and (p.get("user") or {}).get("login", "").lower() in trusted]

    async def problems(self, owner: str, name: str, number: int, sha: str) -> tuple[dict, list[str]]:
        """(the pull request, why it may not be merged automatically); [] when it may."""
        meta = await self.gh.req("GET", f"/repos/{owner}/{name}")
        p = await self.gh.req("GET", f"/repos/{owner}/{name}/pulls/{int(number)}")
        out = []
        if p.get("state") != "open" or p.get("merged"):
            out.append("it is not open")
        if p["base"]["ref"] != meta["default_branch"]:
            out.append(f"it does not go into {meta['default_branch']}")
        if not p["head"]["ref"].startswith(PREFIX) or (p["head"].get("repo") or {}).get("full_name") != f"{owner}/{name}":
            out.append("it is not from a renovate/ branch of this repository")
        if (p.get("user") or {}).get("login", "").lower() not in await self.gh.trusted_authors():
            out.append("it was not opened by a trusted author")
        labels = {x["name"] for x in p.get("labels", [])}
        if ROUTINE not in labels:
            out.append(f"it is not labelled {ROUTINE}")
        if labels & NEVER:
            out.append(f"it is labelled {', '.join(sorted(labels & NEVER))}")
        if p["head"]["sha"] != sha:
            out.append("its head moved since it was tested")
        files = await self.gh.req("GET", f"/repos/{owner}/{name}/pulls/{int(number)}/files", params={"per_page": 100})
        if not files or len(files) > MAX_FILES:
            out.append(f"it changes {len(files)} files")
        for f in files[:MAX_FILES]:
            out += patch_problems(f["filename"], f.get("patch")) if f.get("status") == "modified" else [f"{f['filename']} is {f.get('status')}"]
        return self._view(p), out

    async def merge(self, repo: str, number: int, sha: str) -> dict:
        if not SHA.match(sha or ""):
            raise policy.PolicyError("sha must be the full 40-character commit the runner tested")
        owner, name = await self.gh.resolve(repo)
        view, why = await self.problems(owner, name, number, sha)
        if why:
            raise policy.PolicyError(f"#{number} is not merged automatically: " + "; ".join(why))
        headers = {"Authorization": f"Bearer {self.cfg.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        r = await self.gh.http.request("PUT", API + f"/repos/{owner}/{name}/pulls/{int(number)}/merge", headers=headers,
                                       json={"sha": sha, "merge_method": "merge",
                                             "commit_title": f"Merge pull request #{int(number)} from {owner}/{view['head']} (routine, tested in the dev sandbox)"})
        if r.status_code >= 400:
            raise GitHubError(r.status_code, _error_message(r))
        out = {"number": int(number), "merged": True, "commit": r.json().get("sha"), "link": view["link"], "branch_deleted": False}
        branch = view["head"]
        if branch.startswith(PREFIX):              # problems() made sure of it; checked again because this is a delete
            d = await self.gh.http.request("DELETE", API + f"/repos/{owner}/{name}/git/refs/heads/{branch}", headers=headers)
            if d.status_code in (204, 404, 422):   # 404/422: already gone (the repository deletes merged branches itself)
                out["branch_deleted"] = True
            else:
                out["branch_note"] = f"the branch {branch} was not deleted: {d.status_code} {_error_message(d)}"
        return out
