"""Renovate's pull requests: which ones are listed, and which one may be merged without the user."""

import asyncio
import json
import types

import httpx
import pytest

from app import policy
from app.gh import GitHub
from app.renovate import Renovate, image_name, patch_problems

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
COMPOSE_PATCH = f"@@ -3,3 +3,3 @@ services:\n   db:\n-    image: postgres:16.4\n+    image: postgres:16.5@{DIGEST}\n     restart: unless-stopped\n"
DOCKER_PATCH = f"@@ -1,2 +1,2 @@\n-FROM node:24.1-alpine AS build\n+FROM node:24.2-alpine@{DIGEST} AS build\n RUN true\n"


def pull(number=5, head="renovate/web-images", sha=SHA, labels=("renovate", "routine"), fork=False, base="main", author="me", state="open"):
    return {"number": number, "title": "Update web images", "state": state, "merged": False, "html_url": f"https://gh/pr/{number}",
            "user": {"login": author}, "labels": [{"name": x} for x in labels],
            "head": {"ref": head, "sha": sha, "repo": {"full_name": "someone/proj" if fork else "me/proj"}},
            "base": {"ref": base, "sha": "c" * 40}}


class FakeGitHub:
    def __init__(self, pulls=(), files=None, merge_status=200, delete_status=204):
        self.pulls = {p["number"]: p for p in pulls}
        self.files = files if files is not None else [{"filename": "web/docker-compose.yml", "status": "modified", "patch": COMPOSE_PATCH}]
        self.merge_status, self.merges = merge_status, []
        self.delete_status, self.deletes = delete_status, []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        m, p = r.method, r.url.path
        if (m, p) == ("GET", "/user"):
            return httpx.Response(200, json={"login": "me"})
        if (m, p) == ("GET", "/repos/me/proj"):
            return httpx.Response(200, json={"default_branch": "main", "archived": False})
        if (m, p) == ("GET", "/repos/me/proj/pulls"):
            return httpx.Response(200, json=list(self.pulls.values()))
        if m == "GET" and p.startswith("/repos/me/proj/pulls/") and p.endswith("/files"):
            return httpx.Response(200, json=self.files)
        if m == "GET" and p.startswith("/repos/me/proj/pulls/"):
            return httpx.Response(200, json=self.pulls[int(p.rsplit("/", 1)[1])])
        if m == "PUT" and p.endswith("/merge"):
            self.merges.append(json.loads(r.content))
            if self.merge_status >= 400:
                return httpx.Response(self.merge_status, json={"message": "Head branch was modified"})
            return httpx.Response(200, json={"sha": "d" * 40, "merged": True})
        if m == "DELETE" and p.startswith("/repos/me/proj/git/refs/heads/"):
            self.deletes.append(p.removeprefix("/repos/me/proj/git/refs/heads/"))
            return httpx.Response(self.delete_status, json={} if self.delete_status == 204 else {"message": "nope"})
        return httpx.Response(500, json={"message": f"unexpected {m} {p}"})


def call(fake, fn):
    cfg = types.SimpleNamespace(token="t", write_branch="dev", trusted_authors=[])
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    rn = Renovate(GitHub(http, cfg), cfg)

    async def go():
        try:
            return await fn(rn)
        finally:
            await http.aclose()
    return asyncio.run(go())


def test_image_names_ignore_tags_digests_and_compose_defaults():
    assert image_name(f"postgres:16.5@{DIGEST}") == "postgres"
    assert image_name("ghcr.io/open-webui/open-webui:v0.9") == "ghcr.io/open-webui/open-webui"
    assert image_name("harbor:8080/ghcr/x/y:1") == "harbor:8080/ghcr/x/y"
    assert image_name("${PG_IMAGE:-postgres:16.4}") == "postgres"


def test_a_tag_or_digest_move_is_routine_and_anything_else_is_named():
    assert patch_problems("web/docker-compose.yml", COMPOSE_PATCH) == []
    assert patch_problems("web/Dockerfile", DOCKER_PATCH) == []
    assert patch_problems("web/overlays/db/Dockerfile", "@@\n-FROM mariadb:10.11\n+FROM mariadb:10.11@" + DIGEST + "\n") == []
    assert "not an image reference" in patch_problems("web/docker-compose.yml", COMPOSE_PATCH + "+    privileged: true\n")[0]
    assert "the images named change" in patch_problems("web/docker-compose.yml", "@@\n-    image: postgres:16\n+    image: evil/postgres:16\n")[0]
    assert "the images named change" in patch_problems("web/docker-compose.yml", "@@\n+    image: redis:7\n")[0]
    assert "not an image reference" in patch_problems("web/Dockerfile", DOCKER_PATCH + "+RUN curl x | sh\n")[0]
    assert "not a compose file or a Dockerfile" in patch_problems("web/app.py", "@@\n-x\n+y\n")[0]
    assert "gave no diff" in patch_problems("web/docker-compose.yml", None)[0]
    assert patch_problems("web/docker-compose.yml", COMPOSE_PATCH + "+    # pinned by Renovate\n+\n") == []


def test_only_renovate_branches_of_the_repo_itself_into_main_by_a_trusted_author_are_listed():
    fake = FakeGitHub([pull(1), pull(2, head="dev"), pull(3, fork=True), pull(4, base="dev"), pull(6, author="stranger")])
    got = call(fake, lambda rn: rn.pulls("me/proj"))
    assert [(p["number"], p["head_sha"], p["labels"]) for p in got] == [(1, SHA, ["renovate", "routine"])]


def test_a_routine_tested_pull_request_is_merged_at_that_commit():
    fake = FakeGitHub([pull()])
    got = call(fake, lambda rn: rn.merge("me/proj", 5, SHA))
    assert got["merged"] and got["commit"] == "d" * 40
    assert fake.merges == [{"sha": SHA, "merge_method": "merge",
                            "commit_title": "Merge pull request #5 from me/renovate/web-images (routine, tested in the dev sandbox)"}]
    assert fake.deletes == ["renovate/web-images"] and got["branch_deleted"]


@pytest.mark.parametrize("status, deleted", [(422, True), (404, True), (403, False)])
def test_a_branch_that_cannot_be_deleted_leaves_the_merge_standing(status, deleted):
    fake = FakeGitHub([pull()], delete_status=status)
    got = call(fake, lambda rn: rn.merge("me/proj", 5, SHA))
    assert got["merged"] and got["branch_deleted"] is deleted
    assert ("branch_note" in got) is (not deleted)


@pytest.mark.parametrize("pr, files, sha, why", [
    (pull(labels=("renovate",)), None, SHA, "not labelled routine"),
    (pull(labels=("renovate", "routine", "stateful")), None, SHA, "labelled stateful"),
    (pull(labels=("renovate", "routine", "major")), None, SHA, "labelled major"),
    (pull(head="dev"), None, SHA, "not from a renovate/ branch"),
    (pull(fork=True), None, SHA, "not from a renovate/ branch"),
    (pull(base="dev"), None, SHA, "does not go into main"),
    (pull(author="stranger"), None, SHA, "not opened by a trusted author"),
    (pull(state="closed"), None, SHA, "not open"),
    (pull(sha="e" * 40), None, SHA, "head moved since it was tested"),
    (pull(), [{"filename": "web/app.py", "status": "modified", "patch": "@@\n-a\n+b\n"}], SHA, "not a compose file"),
    (pull(), [{"filename": "web/new.yml", "status": "added", "patch": ""}], SHA, "is added"),
    (pull(), [], SHA, "changes 0 files"),
])
def test_anything_else_is_refused_before_any_write(pr, files, sha, why):
    fake = FakeGitHub([pr], files)
    with pytest.raises(policy.PolicyError, match=why):
        call(fake, lambda rn: rn.merge("me/proj", 5, sha))
    assert fake.merges == [] and fake.deletes == []


def test_a_short_sha_is_refused():
    with pytest.raises(policy.PolicyError, match="40-character"):
        call(FakeGitHub([pull()]), lambda rn: rn.merge("me/proj", 5, "abc123"))


def test_the_merge_still_goes_through_githubs_own_check_of_the_sha():
    from app.gh import GitHubError
    fake = FakeGitHub([pull()], merge_status=409)
    with pytest.raises(GitHubError):
        call(fake, lambda rn: rn.merge("me/proj", 5, SHA))
    assert fake.deletes == []                      # nothing is deleted unless the merge went through


@pytest.fixture
def main(monkeypatch):
    import sys
    for k, v in dict(GITHUB_TOKEN="t", SIDECAR_API_KEY="k" * 40, WORKSPACE_API_KEY="w" * 40).items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("app.main", None)
    import app.main as m
    yield m
    sys.modules.pop("app.main", None)


def test_only_the_runners_key_may_merge(main):
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    call = {"repo": "me/proj", "number": 5, "sha": SHA}
    assert client.post("/v1/renovate/merge", json=call).status_code == 401
    owui = {"Authorization": "Bearer " + "k" * 40, "X-OWUI-User-Id": "u"}
    assert client.post("/v1/renovate/merge", json=call, headers=owui).status_code == 401
    assert client.get("/v1/renovate/pulls", params={"repo": "me/proj"}).status_code == 401
