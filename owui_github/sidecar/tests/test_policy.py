import pytest

from app import policy

WB = "dev"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/repos/o/r/git/trees", {}),
        ("POST", "/repos/o/r/git/commits", {}),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/heads/dev", "sha": "x"}),
        ("PATCH", "/repos/o/r/git/refs/heads/dev", {"sha": "x", "force": False}),
        ("POST", "/repos/o/r/pulls", {"head": "dev", "base": "main"}),
        ("POST", "/repos/o/r/pulls", {"head": "o:dev", "base": "main"}),
        ("POST", "/repos/o/r/issues", {"title": "t", "body": "b", "labels": ["type:epic"]}),
        ("POST", "/repos/o/r/issues/12/comments", {"body": "b"}),
        ("PATCH", "/repos/o/r/issues/12", {"body": "ticked", "labels": ["status:in-progress"]}),
        ("PATCH", "/repos/o/r/issues/12", {"labels": ["status:in-pr"]}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "closed", "state_reason": "completed"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "open", "labels": ["type:decision", "risk:declined", "status:needs-you"]}),   # a declined Decision
        ("PATCH", "/repos/o/r/pulls/3", {"body": "Closes #1"}),
        ("PATCH", "/repos/o/r/pulls/3", {"body": "Closes #1", "title": "Features built by the local coder"}),
        ("POST", "/repos/o/r/issues/12/sub_issues", {"sub_issue_id": 99}),
    ],
)
def test_allowed_writes(method, path, body):
    policy.guard_write(method, path, body, WB)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("PATCH", "/repos/o/r/git/refs/heads/main", {"sha": "x", "force": False}),
        ("PATCH", "/repos/o/r/git/refs/heads/dev", {"sha": "x", "force": True}),
        ("PATCH", "/repos/o/r/git/refs/heads/dev", {"sha": "x"}),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/heads/main", "sha": "x"}),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/tags/v1", "sha": "x"}),
        ("POST", "/repos/o/r/pulls", {"head": "feature", "base": "main"}),
        ("POST", "/repos/o/r/pulls", {"head": "evil:dev", "base": "main"}),
        ("PUT", "/repos/o/r/contents/README.md", {"branch": "dev"}),
        ("PUT", "/repos/o/r/pulls/1/merge", {}),
        ("DELETE", "/repos/o/r/git/refs/heads/dev", {}),
        ("DELETE", "/repos/o/r", {}),
        ("PATCH", "/repos/o/r", {"default_branch": "dev"}),
        ("POST", "/user/repos", {"name": "x"}),
        ("POST", "/repos/o/r/merges", {"base": "main", "head": "dev"}),
        ("POST", "/repos/o/r/issues", {"title": "t", "assignees": ["x"]}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "closed"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "closed", "state_reason": "not_planned"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "open", "state_reason": "reopened"}),
        ("PATCH", "/repos/o/r/issues/12", {"title": "renamed"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "open"}),                                   # reopening only hands it back to the user
        ("PATCH", "/repos/o/r/issues/12", {"state": "open", "labels": ["status:ready"]}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "open", "labels": ["status:needs-you"], "body": "x"}),
        ("PATCH", "/repos/o/r/issues/12", {"labels": ["status:ready"], "state": "closed"}),
        ("PATCH", "/repos/o/r/issues/12", {"assignees": ["x"]}),
        ("PATCH", "/repos/o/r/issues/12", {}),
        ("PATCH", "/repos/o/r/pulls/3", {"state": "closed"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "closed", "state_reason": "not_planned"}),
        ("PATCH", "/repos/o/r/issues/12", {"state": "open", "state_reason": "reopened"}),
        ("PATCH", "/repos/o/r/pulls/3", {"body": "x", "base": "evil"}),
        ("DELETE", "/repos/o/r/issues/12/sub_issue", {}),
        ("PUT", "/repos/o/r/issues/12/lock", {}),
        ("POST", "/repos/o/r/issues/12/comments", {"body": "b", "x": 1}),
        ("POST", "/repos/o/r/issues/abc/comments", {"body": "b"}),
    ],
)
def test_blocked_writes(method, path, body):
    with pytest.raises(policy.PolicyError):
        policy.guard_write(method, path, body, WB)


@pytest.mark.parametrize("path", ["../x", "a/../b", "/abs", "a//b", ".git/config", "a/.GIT/hooks", "dir/", "a\\b", ""])
def test_bad_paths(path):
    with pytest.raises(policy.PolicyError):
        policy.check_path(path, [])


def test_blocked_prefix_case_insensitive():
    with pytest.raises(policy.PolicyError):
        policy.check_path(".GitHub/Workflows/ci.yml", [".github/workflows/"])
    assert policy.check_path(".github/dependabot.yml", [".github/workflows/"]) == ".github/dependabot.yml"


def test_split_repo():
    assert policy.split_repo("name", "me") == ("me", "name")
    assert policy.split_repo("org/name", "me") == ("org", "name")
    for bad in ("a/b/c", "../x", "o/.."):
        with pytest.raises(policy.PolicyError):
            policy.split_repo(bad, "me")
