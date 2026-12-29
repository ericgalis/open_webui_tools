"""Accepting a risk by comment: the commands, what they may and may not do, and the one file write."""

import asyncio
import base64
import json
import types
from datetime import date

import httpx
import pytest

from app import policy
from app.exceptions import Exceptions, check, command, decision, drop_expired, lines_for, present, renew_lines, scope_of_where
from app.gh import GitHub

TODAY = date(2026, 12, 8)
REASON = "no fixed docker release exists today and the sandbox that runs it is isolated from the network"
ITEMS = [{"id": "CVE-2026-1", "where": "busybox 1.37 in image docker:29.10.0-dind; no fixed image exists yet"},
         {"id": "CVE-2026-2", "where": "golang.org/x/net v0.55 in image docker:29.10.0-dind; no fixed image exists yet"}]


def body(items=ITEMS, file="package-exceptions.txt", renew=False):
    return "## Decision\n\ntext\n\n<!-- decision " + json.dumps({"file": file, "items": items, **({"renew": True} if renew else {})}) + " -->\n"


FOOTER = "\n\n---\n_Posted via Open WebUI (runner)._"


class FakeGitHub:
    """Issues, comments and the exceptions repo's contents API."""

    def __init__(self, issue_body=None, comments=(), labels=("type:decision", "status:needs-you"), file=None, state="open", author="me"):
        self.issue = {"number": 7, "title": "Decision: x", "state": state, "html_url": "u", "body": issue_body if issue_body is not None else body(),
                      "labels": [{"name": x} for x in labels], "user": {"login": author}}
        self.comments = [dict(c) for c in comments]
        self.file, self.sha, self.writes, self.n = file, "s1", [], 100

    def __call__(self, r: httpx.Request) -> httpx.Response:
        m, p = r.method, r.url.path
        b = json.loads(r.content) if r.content else None
        if (m, p) == ("GET", "/user"):
            return httpx.Response(200, json={"login": "me"})
        if (m, p) == ("GET", "/repos/me/proj"):
            return httpx.Response(200, json={"default_branch": "main", "archived": False})
        if (m, p) == ("GET", "/repos/me/security"):
            return httpx.Response(200, json={"default_branch": "trunk", "archived": False})
        if (m, p) == ("GET", "/repos/me/proj/issues/7"):
            return httpx.Response(200, json=self.issue)
        if (m, p) == ("GET", "/repos/me/proj/issues/7/comments"):
            return httpx.Response(200, json=self.comments)
        if (m, p) == ("POST", "/repos/me/proj/issues/7/comments"):
            self.n += 1
            self.comments.append({"id": self.n, "user": {"login": "me"}, "body": b["body"], "created_at": "t"})
            self.writes.append(("comment", b["body"]))
            return httpx.Response(201, json={"html_url": "c"})
        if (m, p) == ("PATCH", "/repos/me/proj/issues/7"):
            if "labels" in b:
                self.issue["labels"] = [{"name": x} for x in b["labels"]]
                self.writes.append(("labels", b["labels"]))
            if b.get("state"):
                self.issue["state"] = b["state"]
                self.writes.append(("state", (b["state"], b.get("state_reason"))))
            return httpx.Response(200, json={**self.issue, "number": 7})
        if (m, p) == ("GET", "/repos/me/security/contents/package-exceptions.txt"):
            if self.file is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"content": base64.b64encode(self.file.encode()).decode(), "sha": self.sha})
        if (m, p) == ("PUT", "/repos/me/security/contents/package-exceptions.txt"):
            self.writes.append(("put", b))
            self.file, self.sha = base64.b64decode(b["content"]).decode(), "s2"
            return httpx.Response(200, json={"commit": {"sha": "c"}})
        return httpx.Response(500, json={"message": f"unexpected {m} {p}"})


def human(id_, text):
    return {"id": id_, "user": {"login": "me"}, "body": text, "created_at": "t"}


def make(fake, exceptions_repo="me/security"):
    cfg = types.SimpleNamespace(token="t", write_branch="dev", trusted_authors=[], exceptions_repo=exceptions_repo)
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    gh = GitHub(http, cfg)
    return Exceptions(gh, cfg, today=lambda: TODAY), http


def run(fake, number=7, **kw):
    ex, http = make(fake, **kw)
    async def go():
        try:
            return await ex.apply("me/proj", number)
        finally:
            await http.aclose()
    return asyncio.run(go())


def test_the_decision_line_is_read_and_checked():
    assert decision(body())["items"][0]["id"] == "CVE-2026-1"
    for bad in (body(file="allowlist.txt"), body(items=[]), body(items=[{"id": "MAL-1", "where": "x"}]), body(items=[{"id": "x y", "where": "x"}]),
                body(items=[{"id": "CVE-1", "where": "a\nb"}]), "no marker", body() + body()):
        assert decision(bad) is None, bad


def test_a_command_needs_ids_days_and_a_real_reason():
    known = ["CVE-2026-1", "CVE-2026-2"]
    ok = lambda text: check(command(text), known)      # noqa: E731
    assert ok(f"/accept all 30d {REASON}") == (known, 30, REASON)
    assert ok(f"/accept CVE-2026-2 7d {REASON}")[0] == ["CVE-2026-2"]
    for text, why in ((f"/accept all 91d {REASON}", "91d is not allowed"), (f"/accept all 0d {REASON}", "0d is not allowed"),
                      ("/accept all 30d too short", "at least 8 words"), (f"/accept all 30d <why> {REASON}", "placeholder"),
                      (f"/accept CVE-9 30d {REASON}", "not on this issue's list"), (f"/accept CVE-2026-1,CVE-2026-1 30d {REASON}", "name the ids")):
        with pytest.raises(ValueError, match=why):
            ok(text)
    assert command("please accept this") is None
    assert command(f"hello\n/accept all 30d {REASON}\nthanks") is not None        # the line may sit among others


def test_lines_follow_the_files_format_and_the_parser_would_take_them():
    items = decision(body())["items"]
    lines = lines_for(items, ["CVE-2026-1"], date(2027, 1, 7), REASON)
    assert lines == [f"CVE-2026-1  2027-01-07  [image:docker]  busybox 1.37 in image docker:29.10.0-dind; no fixed image exists yet; {REASON}"]
    assert present("# c\nCVE-2026-1  2027-01-07  [image:docker]  x\n\nGHSA-1 2027-01-01 [lock:r/a.lock] y\nCVE-OLD  2027-01-01  z\n",
                   date(2026, 12, 1)) == {("CVE-2026-1", "image:docker"), ("GHSA-1", "lock:r/a.lock"), ("CVE-OLD", "")}
    # an expired line does not count: accepting the id again replaces it, and an expired one from before scopes goes with it
    assert present("CVE-2026-1  2026-11-30  [image:docker]  x\nGHSA-1  2027-01-01  [image:y]  y\n", date(2026, 12, 1)) == {("GHSA-1", "image:y")}
    assert drop_expired("CVE-2026-1  2026-11-30  [image:docker]  x\nCVE-2026-1  2026-11-30  old\nCVE-2026-1  2026-11-30  [image:other]  x\n"
                        "GHSA-1  2026-11-01  y\n# CVE-2026-1 note\n", [("CVE-2026-1", "image:docker")], date(2026, 12, 1)) \
        == "CVE-2026-1  2026-11-30  [image:other]  x\nGHSA-1  2026-11-01  y\n# CVE-2026-1 note\n"


def test_the_scope_comes_from_the_marker_or_else_from_the_description():
    assert scope_of_where("busybox in image docker:29.10.0-dind; no fix") == "image:docker"
    assert scope_of_where("x in image ghcr.io/open-webui/open-webui:v0.13.3@sha256:ab; y") == "image:ghcr.io/open-webui/open-webui"
    assert scope_of_where("ghostscript in image photoprism:local (built here), installed by p/Dockerfile") == "image:photoprism:local"
    assert scope_of_where("mcp 1.0 in docker_compose_home_servers/coding_agent/scanner/requirements.lock; no fix") \
        == "lock:docker_compose_home_servers/coding_agent/scanner/requirements.lock"
    assert scope_of_where("expires 2027-01-07; old reason") == ""
    given = decision(body(items=[{**ITEMS[0], "scope": "image:mariadb,image:postgres"}]))["items"][0]
    assert given["scope"] == "image:mariadb,image:postgres"
    assert decision(body(items=[{**ITEMS[0], "scope": "image:x y"}])) is None              # a scope that is not one is no marker
    with pytest.raises(ValueError, match="cannot be read"):
        lines_for([{"id": "CVE-1", "where": "no image named", "scope": ""}], ["CVE-1"], date(2027, 1, 7), REASON)


def test_a_line_for_another_image_does_not_count_and_a_renewal_touches_only_its_own_line():
    fake = FakeGitHub(comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")], file="CVE-2026-1  2027-03-01  [image:python]  other; image\n")
    out = run(fake)
    assert [ln.split()[2] for ln in out["applied"]] == ["[image:docker]"]
    text = "CVE-1  2026-12-20  [image:a]  one\nCVE-1  2026-12-20  [image:b]  two\n"
    new, changed = renew_lines(text, ["CVE-1"], date(2027, 1, 7), REASON, TODAY, {"CVE-1": "image:b"})
    assert changed == [f"CVE-1  2027-01-07  [image:b]  two | renewed 2026-12-08: {REASON}"] and new.startswith("CVE-1  2026-12-20  [image:a]")


def test_the_users_comment_appends_the_lines_and_the_answer_is_posted():
    fake = FakeGitHub(comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")], file="# existing\nCVE-OLD  2027-02-01  x; y z a b\n")
    out = run(fake)
    put = [w for k, w in fake.writes if k == "put"][0]
    text = base64.b64decode(put["content"]).decode()
    assert text.startswith("# existing\nCVE-OLD  2027-02-01  x; y z a b\nCVE-2026-1  2027-01-07  [image:docker]  busybox 1.37")
    assert (put["branch"], put["sha"]) == ("trunk", "s1")                         # the repo's own default branch, on the file as read
    assert "decision #7, comment 1" in put["message"]
    assert out["applied"] and out["left"] == ["CVE-2026-2"] and out["answered"] == [1]
    answer = [w for k, w in fake.writes if k == "comment"][0]
    assert "<!-- accepted 1 -->" in answer and "until 2027-01-07" in answer
    assert "\n---\n_Posted via " in answer                                          # signed, so it can never be taken for a command
    assert not [w for k, w in fake.writes if k == "labels"]                        # one id is still open: not done yet


def test_everything_accepted_marks_the_issue_done_and_closes_it():
    fake = FakeGitHub(comments=[human(1, f"/accept all 30d {REASON}")])
    run(fake)
    assert [w for k, w in fake.writes if k == "labels"] == [["type:decision", "status:done"]]
    assert [w for k, w in fake.writes if k == "state"] == [("closed", "completed")]
    assert fake.file.count("\n") == 2                                              # a file that did not exist is created


def test_a_decision_already_done_but_still_open_is_closed():
    fake = FakeGitHub(labels=("type:decision", "status:done"))
    out = run(fake)
    assert out["closed"] and [w for k, w in fake.writes if k == "state"] == [("closed", "completed")]
    assert not [w for k, w in fake.writes if k in ("put", "comment")]


def test_a_comment_is_applied_once_and_a_second_run_changes_nothing():
    fake = FakeGitHub(comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")])
    run(fake)
    writes = len(fake.writes)
    again = run(fake)
    assert again["applied"] == [] and again["answered"] == [] and len(fake.writes) == writes


def test_an_id_already_in_the_file_is_not_added_twice():
    fake = FakeGitHub(comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")], file="CVE-2026-1  2027-03-01  [image:docker]  already; here and so on\n")
    out = run(fake)
    assert out["applied"] == [] and not [k for k, _ in fake.writes if k == "put"]
    assert "already in the file" in [w for k, w in fake.writes if k == "comment"][0]


def test_a_bad_command_is_answered_and_changes_nothing():
    fake = FakeGitHub(comments=[human(1, "/accept all 365d because I said so and that is all there is to it ok")])
    out = run(fake)
    assert out["applied"] == [] and not [k for k, _ in fake.writes if k == "put"]
    assert "Not applied: 365d is not allowed" in [w for k, w in fake.writes if k == "comment"][0]


def test_a_comment_the_tool_posted_is_never_a_command():
    # the runner, the audit and the Product Owner all write as the user's account: only a footer-less comment is the user's own
    for footer in (FOOTER, "\n\n---\n_Posted via github-tool._"):
        fake = FakeGitHub(comments=[human(1, f"/accept all 30d {REASON}{footer}")])
        out = run(fake)
        assert out["applied"] == [] and fake.writes == [], footer


def test_a_stranger_cannot_accept_anything():
    c = human(1, f"/accept all 30d {REASON}")
    c["user"] = {"login": "stranger"}
    fake = FakeGitHub(comments=[c])
    assert run(fake)["applied"] == [] and fake.writes == []


def test_only_a_decision_issue_from_a_trusted_author_and_only_when_configured():
    for fake in (FakeGitHub(labels=("type:feature",)), FakeGitHub(author="stranger"), FakeGitHub(state="closed"),
                 FakeGitHub(issue_body="no marker"), FakeGitHub(issue_body=body(file="allowlist.txt"))):
        with pytest.raises(policy.PolicyError):
            run(fake)
    with pytest.raises(policy.PolicyError, match="EXCEPTIONS_REPO is not set"):
        run(FakeGitHub(comments=[human(1, f"/accept all 30d {REASON}")]), exceptions_repo="")


def test_the_write_is_refused_for_any_other_repo_or_file():
    ex, http = make(FakeGitHub())

    async def go():
        try:
            for owner, repo, path in (("me", "proj", "package-exceptions.txt"), ("me", "security", "allowlist.txt"),
                                      ("me", "security", ".github/workflows/x.yml")):
                with pytest.raises(policy.PolicyError):
                    await ex.put(owner, repo, path, "x", None, "m")
        finally:
            await http.aclose()
    asyncio.run(go())


@pytest.fixture
def main(monkeypatch):
    import sys
    for k, v in dict(GITHUB_TOKEN="t", SIDECAR_API_KEY="k" * 40, WORKSPACE_API_KEY="w" * 40, EXCEPTIONS_REPO="me/security").items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("app.main", None)
    import app.main as m
    yield m
    sys.modules.pop("app.main", None)


def test_only_the_audits_key_may_apply_or_make_a_decision_issue(main):
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    call = {"repo": "me/proj", "number": 7}
    assert client.post("/v1/exceptions/apply", json=call).status_code == 401
    assert client.post("/v1/exceptions/apply", json=call, headers={"Authorization": "Bearer " + "k" * 40, "X-OWUI-User-Id": "u"}).status_code == 401
    assert client.post("/v1/exceptions/end", json={**call, "gone": True}).status_code == 401                # ending one is the audit's too
    assert client.post("/v1/exceptions/end", json={**call, "gone": True},
                       headers={"Authorization": "Bearer " + "k" * 40, "X-OWUI-User-Id": "u"}).status_code == 401
    made = client.post("/v1/issue", json={"repo": "me/proj", "title": "t", "labels": ["type:decision"]},
                       headers={"Authorization": "Bearer " + "k" * 40, "X-OWUI-User-Id": "u"})
    assert made.status_code == 400 and "only for the audit" in made.json()["message"]
    relabel = client.post("/v1/issue/update", json={"repo": "me/proj", "number": 7, "labels": ["type:decision"]},
                          headers={"Authorization": "Bearer " + "k" * 40, "X-OWUI-User-Id": "u"})
    assert relabel.status_code == 400
    assert main.only_runner("runner", ["type:decision"]) is None               # the workspace key passes this check
    assert main.only_runner("u", ["type:feature"]) is None


RENEWAL = ("# header\nCVE-2026-1  2026-12-20  [image:docker]  busybox in image x; old reason one\n"
           "CVE-2026-2  2027-06-01  [image:docker]  net in image x; old reason two\nCVE-OTHER  2026-12-21  [image:docker]  y; z\n")


def test_a_renewal_moves_the_date_later_keeps_the_old_reason_and_closes_the_issue():
    fake = FakeGitHub(issue_body=body(renew=True), comments=[human(1, f"/accept all 30d {REASON}")], file=RENEWAL)
    out = run(fake)
    text = base64.b64decode([w for k, w in fake.writes if k == "put"][0]["content"]).decode().splitlines()
    assert text[1] == f"CVE-2026-1  2027-01-07  [image:docker]  busybox in image x; old reason one | renewed 2026-12-08: {REASON}"
    assert text[2] == "CVE-2026-2  2027-06-01  [image:docker]  net in image x; old reason two"          # already runs longer: untouched
    assert text[3] == "CVE-OTHER  2026-12-21  [image:docker]  y; z" and text[0] == "# header"            # nothing else changes
    assert out["left"] == [] and [w for k, w in fake.writes if k == "state"] == [("closed", "completed")]


def test_a_renewal_of_lines_that_are_gone_changes_nothing_and_says_so():
    fake = FakeGitHub(issue_body=body(renew=True), comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")], file="# only\n")
    run(fake)
    assert not [w for k, w in fake.writes if k == "put"]
    assert "Nothing to renew" in [w for k, w in fake.writes if k == "comment"][0]


def test_without_the_renew_flag_present_lines_are_not_touched():
    fake = FakeGitHub(comments=[human(1, f"/accept CVE-2026-1 30d {REASON}")], file=RENEWAL)
    run(fake)
    assert not [w for k, w in fake.writes if k == "put"]


AUTO = [{"id": "CVE-2026-1", "where": "busybox 1.37 in image php:8.4-fpm-alpine; no fixed image exists yet", "severity": "high", "kev": False},
        {"id": "CVE-2026-2", "where": "musl 1.2 in image php:8.4-fpm-alpine; no fixed image exists yet", "severity": "medium", "kev": False}]


def auto_body(items=AUTO, days=30):
    return "## Decision\n\n<!-- decision " + json.dumps({"file": "package-exceptions.txt", "items": items, "auto": {"days": days}}) + " -->\n"


def decline(fake, reason, number=7):
    ex, http = make(fake)
    async def go():
        try:
            return await ex.decline("me/proj", number, reason)
        finally:
            await http.aclose()
    return asyncio.run(go())


def test_eligible_findings_are_accepted_automatically_once_and_the_decision_closes():
    fake = FakeGitHub(issue_body=auto_body(), file="CVE-2020-9  2027-01-01  older; kept\n")
    out = run(fake)
    assert [ln.split()[0] for ln in out["auto"]] == ["CVE-2026-1", "CVE-2026-2"] and out["left"] == []
    assert "2027-01-07" in out["auto"][0] and "[accepted automatically, decision #7]" in out["auto"][0]
    assert fake.file.startswith("CVE-2020-9") and fake.file.count("accepted automatically") == 2
    assert out["closed"] and fake.issue["state"] == "closed"          # nothing left to decide: the work is done (2026-12-29)
    assert {x["name"] for x in fake.issue["labels"]} == {"type:decision", "risk:auto-accepted", "status:done"}
    assert "it is closed" in fake.comments[-1]["body"] and "/decline" in fake.comments[-1]["body"]
    puts = len([w for w in fake.writes if w[0] == "put"])
    with pytest.raises(policy.PolicyError):
        run(fake)                               # closed: the audit's poll no longer asks, and nothing is accepted a second time
    assert len([w for w in fake.writes if w[0] == "put"]) == puts


def test_an_older_decision_accepted_automatically_and_left_open_is_closed_on_the_next_poll():
    fake = FakeGitHub(issue_body=auto_body())
    run(fake)
    fake.issue["state"], fake.issue["labels"] = "open", [{"name": "type:decision"}, {"name": "risk:auto-accepted"}]   # as before this change
    n = len(fake.comments)
    out = run(fake)
    assert out["closed"] and out["auto"] == [] and fake.issue["state"] == "closed"
    assert len(fake.comments) == n + 1 and "closed-accepted" in fake.comments[-1]["body"]


def test_a_decision_with_a_critical_still_undecided_stays_open_and_closes_once_the_user_accepts_it():
    items = [{**AUTO[0], "severity": "critical"}, AUTO[1]]
    fake = FakeGitHub(issue_body=auto_body(items))
    out = run(fake)
    assert out["left"] == ["CVE-2026-1"] and fake.issue["state"] == "open" and not out.get("closed")
    fake.comments.append(human(9, f"/accept CVE-2026-1 30d {REASON}"))
    out = run(fake)
    assert out["left"] == [] and out["closed"] and fake.issue["state"] == "closed"


def test_critical_unknown_or_known_exploited_findings_stay_the_users_decision():
    items = [{**AUTO[0], "severity": "critical"}, {**AUTO[1], "kev": True},
             {"id": "CVE-2026-3", "where": "x in image y; no fix", "severity": "high"},       # no "kev": counts as on the list
             {"id": "CVE-2026-4", "where": "z in image y; no fix", "severity": "low", "kev": False}]
    fake = FakeGitHub(issue_body=auto_body(items))
    out = run(fake)
    assert [ln.split()[0] for ln in out["auto"]] == ["CVE-2026-4"]
    assert out["left"] == ["CVE-2026-1", "CVE-2026-2", "CVE-2026-3"] and fake.issue["state"] == "open"
    assert "still your decision" in fake.comments[-1]["body"]


def test_no_auto_marker_or_too_long_means_no_automatic_acceptance():
    for b in (body(items=[{k: v for k, v in i.items()} for i in AUTO]), auto_body(days=31)):
        fake = FakeGitHub(issue_body=b)
        assert run(fake)["auto"] == [] and not [w for w in fake.writes if w[0] == "put"]


def test_decline_removes_only_the_automatic_lines_and_reopens_for_the_user():
    fake = FakeGitHub(issue_body=auto_body(), file="CVE-2026-2  2027-03-01  [image:php]  musl; accepted by the user earlier for a real reason\n")
    run(fake)                                   # CVE-2026-1 accepted automatically; CVE-2026-2 was already in the file
    assert fake.issue["state"] == "closed"
    got = decline(fake, "the base image should change instead")
    assert got["ids"] == ["CVE-2026-1"] and fake.issue["state"] == "open"     # reopened: the decision is the user's again
    assert "CVE-2026-1" not in fake.file and "CVE-2026-2  2027-03-01" in fake.file
    assert {x["name"] for x in fake.issue["labels"]} == {"type:decision", "risk:declined", "status:needs-you"}
    assert "risk:auto-accepted" not in {x["name"] for x in fake.issue["labels"]}
    out = run(fake)                             # never accepted automatically again
    assert out["auto"] == [] and "CVE-2026-1" not in fake.file
    with pytest.raises(policy.PolicyError):
        decline(fake, "no")                     # a reason of a few words


def test_the_users_decline_comment_on_a_reopened_decision_is_applied_once():
    fake = FakeGitHub(issue_body=auto_body())
    run(fake)
    fake.issue["state"] = "open"                # the user reopened the closed Decision to say no
    fake.comments.append(human(5, "/decline I would rather move to another base image"))
    out = run(fake)
    assert [ln.split()[0] for ln in out["declined"]] == ["CVE-2026-1", "CVE-2026-2"] and out["answered"] == [5]
    assert fake.file.strip() == "" and "status:needs-you" in {x["name"] for x in fake.issue["labels"]}
    assert run(fake)["answered"] == []          # answered once


def as_before(fake):
    """An automatically accepted Decision left open, as they were before they closed once accepted (2026-12-29); end_auto still ends those."""
    fake.issue["state"], fake.issue["labels"] = "open", [{"name": "type:decision"}, {"name": "risk:auto-accepted"}]


def end(fake, gone=False, today=TODAY, number=7):
    ex, http = make(fake)
    ex.today = lambda: today
    async def go():
        try:
            return await ex.end_auto("me/proj", number, gone)
        finally:
            await http.aclose()
    return asyncio.run(go())


def test_an_automatic_acceptance_that_expired_is_ended_and_the_issue_closes():
    fake = FakeGitHub(issue_body=auto_body(), file="CVE-2020-9  2027-03-01  older; kept\n")
    run(fake)                                                    # accepted until 2027-01-07
    as_before(fake)
    with pytest.raises(policy.PolicyError, match="still has 2 line"):
        end(fake)                                                # still in force: refused, nothing changes
    assert fake.issue["state"] == "open" and fake.file.count("accepted automatically") == 2
    got = end(fake, today=date(2027, 1, 7))                      # the day it expires
    assert [ln.split()[0] for ln in got["removed"]] == ["CVE-2026-1", "CVE-2026-2"]
    assert fake.file == "CVE-2020-9  2027-03-01  older; kept\n"
    assert fake.issue["state"] == "closed"
    assert {x["name"] for x in fake.issue["labels"]} == {"type:decision", "risk:auto-accepted"}
    assert "<!-- auto-ended -->" in fake.comments[-1]["body"] and "opens a new Decision" in fake.comments[-1]["body"]


def test_findings_that_are_gone_end_the_acceptance_at_once_and_a_renewed_line_keeps_it_otherwise():
    fake = FakeGitHub(issue_body=auto_body(), file="")
    run(fake)
    as_before(fake)
    fake.file = fake.file.replace("2027-01-07", "2027-02-01", 1)  # one line renewed
    with pytest.raises(policy.PolicyError):
        end(fake, today=date(2027, 1, 10))                       # the renewed line is still in force
    got = end(fake, gone=True, today=date(2027, 1, 10))
    assert len(got["removed"]) == 2 and "accepted automatically" not in fake.file and fake.issue["state"] == "closed"
    assert "None of these findings is in the audit's scans" in fake.comments[-1]["body"]


def test_only_an_automatically_accepted_decision_can_be_ended():
    with pytest.raises(policy.PolicyError, match="not an automatically accepted"):
        end(FakeGitHub(issue_body=auto_body()))                  # not accepted yet
    fake = FakeGitHub(issue_body=auto_body())
    run(fake)
    decline(fake, "the base image should change instead")
    with pytest.raises(policy.PolicyError, match="not an automatically accepted"):
        end(fake, gone=True)                                     # declined: the decision is the user's
    with pytest.raises(policy.PolicyError):
        end(FakeGitHub(issue_body=auto_body(), labels=("type:feature", "risk:auto-accepted")), gone=True)


def test_an_expired_line_is_replaced_when_the_finding_is_accepted_again():
    old = "CVE-2026-1  2026-12-01  busybox; no fixed release, not known exploited (CISA KEV), not Critical [accepted automatically, decision #3]\n"
    fake = FakeGitHub(issue_body=auto_body(), file=old)
    out = run(fake)                                              # a new Decision for a finding whose old line expired on 2026-12-01
    assert [ln.split()[0] for ln in out["auto"]] == ["CVE-2026-1", "CVE-2026-2"]
    assert fake.file.count("CVE-2026-1 ") == 1 and "2026-12-01" not in fake.file and "decision #7" in fake.file
    user = FakeGitHub(file="CVE-2026-2  2026-11-01  musl; accepted by the user once\n",
                      comments=[human(5, f"/accept all 30d {REASON}")])
    got = run(user)                                              # the /accept path does the same
    assert sorted(ln.split()[0] for ln in got["applied"]) == ["CVE-2026-1", "CVE-2026-2"]
    assert user.file.count("CVE-2026-2 ") == 1 and "2026-11-01" not in user.file


def test_an_accept_not_in_the_commands_form_is_answered_once_with_the_right_form():
    fake = FakeGitHub(comments=[human(5, "/accept CVE-2026-1 for 30 days as there is no fix and this is protected behind authentication.")])
    out = run(fake)
    assert out["applied"] == [] and out["answered"] == [5] and not [w for k, w in fake.writes if k == "put"]
    said = fake.comments[-1]["body"]
    assert "Not applied" in said and "30d" in said and "<!-- accepted 5 -->" in said
    assert fake.issue["state"] == "open"                 # nothing was accepted, so it still waits on the user
    assert run(fake)["answered"] == []                  # answered once
    fake.comments.append(human(6, f"/accept CVE-2026-1 30d {REASON}"))
    assert [ln.split()[0] for ln in run(fake)["applied"]] == ["CVE-2026-1"]
