"""Source archives against a local bare repository standing in for github.com."""

import asyncio
import io
import subprocess
import tarfile

import pytest

from app import policy, source


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def github(tmp_path, monkeypatch):
    """A fake github.com with me/ui; returns (Sources, upstream work tree, its commit)."""
    root, work = tmp_path / "github", tmp_path / "upstream"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "package.json").write_text("{}\n")
    (work / "src").mkdir()
    (work / "src" / "a.js").write_text("x\n")
    (work / ".gitattributes").write_text("src export-ignore\n")      # BuildKit's checkout keeps it; so must the archive
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
    (root / "me").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(work), str(root / "me" / "ui.git"))
    git(root / "me" / "ui.git", "config", "uploadpack.allowReachableSHA1InWant", "true")
    monkeypatch.setattr(source, "GITHUB", f"file://{root}")
    return source.Sources(tmp_path / "cache", source.allowed_repos("me/ui, other/thing")), work, git(work, "rev-parse", "HEAD")


def run(coro):
    return asyncio.run(coro)


def names(path):
    with tarfile.open(path) as tar:
        return sorted(tar.getnames())


def test_a_listed_repo_at_a_commit_is_served_as_its_tree_without_git(github):
    src, _, commit = github
    path = run(src.archive("me", "ui", commit))
    assert names(path) == [".gitattributes", "package.json", "src", "src/a.js"]
    assert run(src.archive("me", "ui.git", commit)) == path                 # cached, and the .git suffix is the same repo
    assert not [p for p in src.cache.iterdir() if p.name.startswith(".work-")]


@pytest.mark.parametrize("owner,repo,commit,status", [
    ("me", "secret", "a" * 40, 403),          # not listed
    ("me", "ui", "main", 400),                # a branch can move
    ("me", "ui", "a" * 39, 400),
])
def test_anything_else_is_refused(github, owner, repo, commit, status):
    src, _, _ = github
    with pytest.raises(source.SourceError) as e:
        run(src.archive(owner, repo, commit))
    assert e.value.status == status


def test_a_listed_repo_that_cannot_be_read_anonymously_fails(github):
    src, _, _ = github
    with pytest.raises(source.SourceError) as e:
        run(src.archive("other", "thing", "b" * 40))                       # listed, but not there (as a private repo would be)
    assert e.value.status == 502


def test_off_without_a_list_and_bad_names_refused(github, tmp_path):
    _, _, commit = github
    with pytest.raises(source.SourceError) as e:
        run(source.Sources(tmp_path / "c2", set()).archive("me", "ui", commit))
    assert e.value.status == 503
    with pytest.raises(policy.PolicyError):
        source.allowed_repos("me/ui/extra")


def test_submodules_are_refused(github):
    src, work, _ = github
    (work / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = https://example.com/x.git\n')
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "two")
    git(work, "push", "-q", str(src.cache.parent / "github" / "me" / "ui.git"), "main")
    with pytest.raises(source.SourceError) as e:
        run(src.archive("me", "ui", git(work, "rev-parse", "HEAD")))
    assert e.value.status == 422
