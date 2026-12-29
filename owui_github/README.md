# GitHub (dev branch) tool for Open WebUI

Lets Open WebUI models **read any branch** of your GitHub repos, **commit only to `dev`**, and
**open pull requests from `dev` into the default branch** for you to review and merge.

```
 Open WebUI container                       github-tool container (this folder)
 ┌────────────────────────────┐  dmz net   ┌────────────────────────────────────────┐
 │ Tool: github_dev_branch    │──:8000────▶│ holds GITHUB_TOKEN (fine-grained PAT)  │──▶ api.github.com
 │ (../github_dev_branch.json)│ API key +  │ write policy: only refs/heads/dev,     │
 │ no GitHub token            │ OWUI user  │ PRs from dev, no .github/workflows/    │
 └────────────────────────────┘    id      └────────────────────────────────────────┘
```

## Why a sidecar?

GitHub tokens can't be limited to a branch. A fine-grained PAT with `Contents: write` can push to
every branch. So the **sidecar** enforces "dev only", and the token never leaves it:

* Every non-GET request passes `app/policy.py:guard_write`, which only allows: create `refs/heads/dev`,
  fast-forward `refs/heads/dev` (never force), create trees/commits, and open a PR whose head is `dev`.
  Merging, force-pushing, deleting branches, and repo settings are all impossible through the tool.
* Paths under `.github/workflows/` are refused (configurable). A workflow committed to `dev` could run
  Actions with your repository secrets.
* The model never sees the token. The Open WebUI tool only holds a sidecar API key, and the sidecar
  has no published port.

**What this does *not* protect against:** anyone who gets the PAT itself can write to any branch.
Keep `.env` at `chmod 600`, give the token an expiry, and don't grant extra permissions.

## Setup

### 1. Fine-grained personal access token

GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**

| Setting | Value |
|---|---|
| Resource owner | your account |
| Expiration | your choice (put the renewal in your calendar) |
| Repository access | **All repositories** |
| Permissions → Repository | **Contents: Read and write**, **Pull requests: Read and write** (Metadata: Read is added automatically) |

**Don't** add *Workflows*, *Administration*, *Secrets*, or any account permissions. Without the
*Workflows* permission, GitHub itself also rejects changes to workflow files, as a second layer.
Organization repos need a separate token whose resource owner is that organization.

### 2. Sidecar

```bash
cd ~/code/openwebui_tools/owui_github
cp .env.example .env && chmod 600 .env
openssl rand -hex 32          # → SIDECAR_API_KEY
$EDITOR .env                  # GITHUB_TOKEN, SIDECAR_API_KEY (optionally ALLOWED_OWUI_USER_IDS)
docker compose up -d --build
docker compose logs -f
```

It joins the external `dmz` network as `github-tool`, and Open WebUI reaches it at `http://github-tool:8000`.

### 3. Open WebUI tool

1. **Workspace → Tools → Import** and choose `../github_dev_branch.json` (repo root). Save.
2. Tool **⚙ Valves**: set `SIDECAR_API_KEY` to the same value as in `.env`.
3. Share the tool only with yourself (or the users/groups who should be able to write to your repos),
   and enable it on the models you want. Use a model with native function calling.
   For a hard server-side limit, list the allowed Open WebUI user ids in `ALLOWED_OWUI_USER_IDS`.
4. Check it: ask *"Which GitHub account are you using?"* (`github_whoami`).

## Tools exposed to the model

| Tool | What it does |
|---|---|
| `github_whoami` | GitHub login, write branch, blocked paths |
| `github_list_repos`, `github_repo_info` | repos, default branch, branches, whether `dev` exists |
| `github_list_files`, `github_read_file` | recursive listing / file contents on **any ref** (paged) |
| `github_search_code` | GitHub code search (default branch only, a GitHub limitation) |
| `github_list_commits`, `github_compare` | history; diff of default branch…`dev` (or any two refs) |
| `github_list_pull_requests` | open/closed PRs |
| `github_commit_files` | one commit to **`dev`** with full-content file writes and/or deletes (max 50 files / 5 MB). Creates `dev` from the default branch if missing. Preserves executable bits. |
| `github_open_pull_request` | PR `dev` → default branch (returns the existing one if already open). Cannot merge. |

Commits are authored as the token's account and carry a `Requested-via: Open WebUI (<user>)` trailer.

## Workspace clones (for the coding-agent runner)

With `WORKSPACE_API_KEY` set and `/fast/workspace` mounted read-write, the sidecar also serves the coding-agent
runner (not Open WebUI, which doesn't have this key):

| Endpoint | Does |
|---|---|
| `POST /v1/workspace/clone` `{"repo": "owner/name" or a GitHub URL, "name"?}` | `git clone` over HTTPS into `/fast/workspace/<name>` (409 if it exists); a failed clone leaves nothing behind |
| `POST /v1/workspace/fetch` `{"name"}` | `git fetch --prune` from the clone's GitHub repo into `origin/*`; the clone's own remote URL (often SSH) is kept |
| `POST /v1/workspace/sync` `{"name"}` | Brings `WRITE_BRANCH` (dev) up to the repository's default branch, which is only read: a fast-forward when dev is behind, a merge commit when it has work of its own, nothing when it already contains it. Same refusals as publish (409 on a conflict, blocked paths). Never forced; the runner calls it before every Feature job |
| `POST /v1/workspace/publish` `{"name", "branch"}` | Puts a local branch on `WRITE_BRANCH` (dev): a fast-forward, or a merge commit onto it built without touching the work tree. Never forced; a conflict is a 409 listing the files, and paths under `BLOCKED_PATH_PREFIXES` are refused |

The only write to GitHub is publish, which, like the API tools, only updates `WRITE_BRANCH`. The token goes to git as an
`http.https://github.com/.extraHeader` in the environment, never in a URL, argument or `.git/config`. Run the
container as UID 1000 so clones belong to the workspace owner.

## Issues (for the PO and the runner)

Used by the Issues tool (`../issues.json`) and the runner. Open WebUI's key plus a user id, or the workspace key.

| Endpoint | What it does |
|---|---|
| `POST /v1/issue` `{"repo", "title", "body", "labels", "parent"?}` | Creates an issue, optionally as a sub-issue of an Epic |
| `POST /v1/issue/comment` `{"repo", "number", "body"}` | Comments |
| `GET /v1/issue?repo&number` | The issue, its comments and (for an Epic) its sub-issues |
| `GET /v1/issues?repo&labels=a,b&state=open&limit=50` | Issues with all the labels, oldest first |
| `POST /v1/pull-request` `{"repo", "title", "body", "closes": [11, 12]}` | Opens the PR from dev into the default branch with a `Closes #N` line per Feature; if one is already open, adds the new Feature's section and its missing `Closes` lines to its body, and retitles it "Features built by the local coder" (the only PR edits allowed: body, and title with it). Also open to the workspace key |
| `POST /v1/issue/update` `{"repo", "number", "body"?, "labels"?}` | Replaces the body and/or all labels |

Rules, in the sidecar so a leaked key or a prompt injection cannot go further:

- **Trust.** Only issues and comments written by the account behind the token (plus `TRUSTED_AUTHORS`, default none) are handed on. On a public repo anyone can write an issue; their text is replaced by a placeholder, they do not appear in lists, and they cannot be updated.
- **Labels.** `type:epic`, `type:feature`, `type:decision` and `status:draft|review|ready|in-progress|in-pr|needs-you|done` are the only `type:` and `status:` labels; others are free text. Only the workspace key (the audit) can create or label a `type:decision` issue.
- **Every comment is signed.** The tool appends a footer (`_Posted via ..._`) to every comment it posts, whoever asked. The account behind the token also writes the runner's, the audit's and the Product Owner's comments, so a comment without the footer is the user's own, typed on github.com, and the only kind that is ever a command (below).
- **No closing, except finished Decisions.** The sidecar never reopens, retitles, assigns, locks, transfers or deletes an issue, and closes only a `Decision:` issue whose decision is finished (below); merging a PR that says `Closes #N` closes the others.

## Accepting a risk by comment

The supply-chain audit opens a `Decision:` issue (`type:decision`) for findings that have no fix yet. Its last line names exactly what can be
accepted, e.g. `<!-- decision {"file":"package-exceptions.txt","items":[{"id":"CVE-2026-1","scope":"image:docker","where":"..."}]} -->`. The user answers with one
comment line on github.com:

    /accept CVE-2026-1,CVE-2026-2 30d the sandbox is isolated and the vulnerable code is not reachable from anything it runs
    /accept all 30d <reason>

and the audit, which polls open Decision issues, calls `POST /v1/exceptions/apply {"repo", "number"}` (workspace key only). The sidecar
checks the comment, appends one line per id to `package-exceptions.txt` in `EXCEPTIONS_REPO` (on that repo's default branch: the single
write the tool makes outside its write branch, in `app/exceptions.py`), and answers on the issue with `<!-- accepted <comment id> -->`.

Each line names its scope after the date, the image or lock file the finding is in:

    CVE-2026-1  2027-01-07  [image:docker]  busybox 1.37 in image docker:29.10.0-dind; no fixed image exists yet; <the user's reason>

The audit and the deployer's gate apply a line only there (`supply_chain/audit/scope.py` in the compose repo); a line for a base image also
covers an image built here on it. The scope comes from the marker item's `scope`. A marker written before scopes existed has none: it is
read from the item's description (`in image <name>`, `in <repo>/<lock file>`), and an item whose scope cannot be read is not accepted (the
answer says so). Since 2026-12-24; before, a line matched its id in every image.

- Only the user's own comment counts (no footer, trusted author), and only ids the issue's own line lists. Only `package-exceptions.txt`,
  never `MAL-*`.
- At most 90 days at a time (comment again to renew), a reason of at least 8 words, no `<...>` placeholders.
- A comment is applied once. An id whose line for the same scope is still in force is not added twice (a line for another image does not
  count); an id whose line has expired gets a new line in place of the old one. A renewal moves only the line of the scope it lists. When every id is accepted the issue gets `status:done` and is closed.
- Off unless `EXCEPTIONS_REPO` (`owner/name`) is set. The token needs Contents: read and write on that repo.

### Accepted automatically, and declining

When the audit writes `"auto": {"days": N}` in the marker (N at most 30) and a severity and a `kev` flag per item, `apply` accepts every item
that is High, Medium or Low, not on CISA's KEV list and not malware, with no comment: the lines end in
`[accepted automatically, decision #N]`, the issue gets one `<!-- auto-accepted -->` answer and the label `risk:auto-accepted` in place of its
status, and the audit sends the user an ntfy message. When that leaves nothing on the issue to decide, it closes (`status:done`): once accepted, the work is done (the user's decision of 2026-12-29), and the exceptions file and the audit's dashboard show what is accepted until when. An issue with a Critical or known-exploited item still undecided stays open until the user's `/accept` covers it, then closes. Critical, unknown-severity and known-exploited items
stay the user's decision, as above: such an issue keeps `status:needs-you` next to `risk:auto-accepted`. It happens once per issue.

A comment that starts with `/accept` but is not in that form (`/accept CVE-1 for 30 days ...`) is answered once with the right form, and nothing is accepted.

Saying no: the user's comment `/decline <reason>` on the issue, or `POST /v1/exceptions/decline {"repo", "number", "reason"}` (Open WebUI's
key too: the Product Owner's `risk_decline` tool, on the user's word; declining only removes accepted risk). It removes only the lines accepted
automatically on that issue, sets `risk:declined` and `status:needs-you`, reopens it if it was closed (the one reopen the write policy allows: with `status:needs-you`), and the issue is never accepted automatically again. A comment `/decline` on a closed issue is read once the user reopens it.

**When it ends.** The audit's daily run calls `POST /v1/exceptions/end {"repo", "number", "gone"}` (workspace key only) for an issue
labelled `risk:auto-accepted` once none of its lines is in force any more (they expired, or the user removed them), or with `gone: true` once
none of its findings is in the audit's scans. The sidecar checks it itself: it refuses while a line of that issue is still in force, unless
`gone`, and refuses an issue that was declined or never accepted automatically. It removes the issue's own lines from the file (the expired
ones; with `gone`, all of them), answers with `<!-- auto-ended -->`, drops the status label and closes the issue. If the findings are still
there, the audit opens a new Decision for them in the same run, which follows the usual rules (accepted automatically again when they
qualify). A line the user renewed (the weekly renewals issue) keeps its tag and keeps the issue open until the new date.

### Renovate's routine pull requests

`GET /v1/renovate/pulls?repo=` (Open WebUI's key or the runner's) lists the open pull requests from the repository's own `renovate/` branches
into its default branch, with their head commit. `POST /v1/renovate/merge {"repo", "number", "sha"}` (the runner's key only) merges one after
the runner tested that commit in the dev sandbox. It is the only write to the default branch, and `app/renovate.py` checks, from GitHub's own
answers at that moment, that the pull request is open, from a same-repository `renovate/` branch, by a trusted author, labelled `routine`
and not `stateful`, `runtime-version` or `major`, still at the tested commit, and changes nothing but compose `image:` and Dockerfile `FROM`
lines, naming the same images before and after (only tags and digests move). GitHub refuses the merge as well if the head moved.

## Limits

* Text files only for writes. Content is the whole new file (no patch application).
* Commits fast-forward `dev`. If `dev` moved in the meantime, the commit fails with a "retry" error
  rather than overwriting.
* Code search covers only the default branch. Use `github_list_files` / `github_read_file` with
  `ref=dev` for work in progress.

## Source archives for the dev sandbox

`GET /v1/source/<owner>/<repo>/<commit>.tar.gz` serves one commit of a repository as a gzip tar of its checked-out tree (no `.git`), for
the dev sandbox's image builds in the compose repo: a Dockerfile there takes a GitHub repository as a named build context
(`additional_contexts`), which the host's BuildKit fetches from GitHub, and the sandbox, which cannot reach GitHub, fetches here instead.
It takes no key, so it serves only public content: repositories named in `SOURCE_REPOS` (owner/name, comma separated; empty = off), at a
full 40-hex commit id, fetched anonymously (a private repository fails even if listed). Repositories with submodules are refused.
Archives are cached in the container by commit (the 12 most recent).

## Tests

```bash
docker compose build
docker run --rm -u 0 -v "$PWD/sidecar/tests:/srv/tests:ro" --entrypoint sh github-tool:local \
  -c 'pip install -q pytest==8.3.4 && python -m pytest -q -p no:cacheprovider tests'
```

The runner's gates run the same tests in the dev sandbox, from a virtual environment built from `sidecar/requirements.lock` with the
sandbox's pytest. Dependencies are hash-locked: edit `sidecar/requirements.in`, then run `supply_chain/lock.sh owui_github/sidecar` in
the compose repo (14-day cooldown, malware check); the Dockerfile installs only what the lock names.
