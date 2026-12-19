"""Accepting a risk by commenting on its Decision issue, instead of editing the exceptions file by hand.

The audit opens a `Decision:` issue (label `type:decision`, created with the runner's workspace key only) for findings that have no fix
yet. Its body ends with one machine-readable line naming exactly what can be accepted:

    <!-- decision {"file":"package-exceptions.txt","items":[{"id":"CVE-2026-1","where":"busybox 1.37 in image docker:29.10.0-dind; ..."}]} -->

The user accepts by commenting, on github.com, one line:

    /accept CVE-2026-1,CVE-2026-2 30d the sandbox is isolated and the vulnerable code is not reachable from anything it runs
    /accept all 30d <reason>

`apply` then appends the matching lines to the file in the exceptions repo (EXCEPTIONS_REPO) and answers on the issue. What makes this safe:

  * the comment must be the user's own, typed by them: the account behind the token also writes every comment this tool posts for the
    runner, the audit and the Product Owner, so comments that carry this tool's footer (they all do, always) are never commands;
  * only ids the issue's own marker lists can be accepted, only in the one file the marker names (package-exceptions.txt, never Harbor's
    allowlist: that one decides what Harbor lets in), never a malware advisory, for at most MAX_DAYS days, with a reason of real words;
  * only the workspace key (the audit) can ask for it, and only the exceptions repo's file can be written, on its default branch;
  * a comment is applied once: the answer carries `<!-- accepted <comment id> -->`, and an id already in the file is not added twice.

Automatic acceptance (the user's standing decision of 2026-12-19): a marker the audit writes with `"auto": {"days": N}` lets `apply` accept,
with no comment, every listed finding that is eligible: severity High, Medium or Low (never Critical, never unknown), not on CISA's KEV list,
never malware, for at most AUTO_MAX_DAYS days. The lines carry AUTO_TAG, the issue gets one `<!-- auto-accepted -->` answer and the label
`risk:auto-accepted` in place of its status label (it stays open, waiting on no one), and the audit sends the user an ntfy message. Saying no is
`decline` (the user's `/decline <reason>` comment, or the Product Owner's tool on the user's word): it removes only the lines that were accepted
automatically, gives the issue back to the user (status:needs-you, `risk:declined`), and an
issue that was declined is never accepted automatically again. Declining only takes accepted risk away, so Open WebUI's key may ask for it.
"""

import base64
import json
import re
from datetime import date, timedelta

from . import policy

FILES = ("package-exceptions.txt",)
MAX_DAYS = 90
MIN_WORDS = 8
MARK = re.compile(r"<!--\s*decision\s+(\{.*\})\s*-->")
DONE = re.compile(r"<!--\s*accepted\s+(\d+)\s*-->")
OWN_FOOTER = re.compile(r"\n---\n_(Posted|Created) via ")
COMMAND = re.compile(r"^/accept[ \t]+(?P<ids>\S+)[ \t]+(?P<days>\d{1,3})d[ \t]+(?P<reason>\S.*)$", re.M)
ID = re.compile(r"^[A-Z][A-Z0-9]*-[0-9A-Za-z][0-9A-Za-z-]*$")
AUTO_MAX_DAYS = 30
AUTO_SEVERITIES = ("high", "medium", "low")
AUTO_MARK = "<!-- auto-accepted -->"
DECLINED_MARK = "<!-- declined -->"
AUTO_TAG = "[accepted automatically, decision #{number}]"
DECLINE = re.compile(r"^/decline[ \t]+(?P<reason>\S.*)$", re.M)
AUTO_LABEL, DECLINED_LABEL = "risk:auto-accepted", "risk:declined"


def decision(body: str) -> dict | None:
    """The marker of a Decision issue: {'file', 'items': [{'id', 'where'}]}, or None when it is missing or not valid."""
    found = MARK.findall(body or "")
    if len(found) != 1:
        return None
    try:
        d = json.loads(found[0])
    except ValueError:
        return None
    items = d.get("items") if isinstance(d, dict) else None
    if d.get("file") not in FILES or not isinstance(items, list) or not 0 < len(items) <= 40:
        return None
    out = []
    for i in items:
        if not (isinstance(i, dict) and isinstance(i.get("id"), str) and ID.match(i["id"]) and not i["id"].startswith("MAL-")
                and isinstance(i.get("where"), str) and 0 < len(i["where"]) <= 200 and "\n" not in i["where"]):
            return None
        sev = i.get("severity")
        out.append({"id": i["id"], "where": i["where"].strip(), "severity": sev.lower() if isinstance(sev, str) else "",
                    "kev": i.get("kev") is not False})       # a finding not said to be off the KEV list counts as on it
    auto = d.get("auto")
    days = auto.get("days") if isinstance(auto, dict) else None
    auto_days = days if isinstance(days, int) and not isinstance(days, bool) and 1 <= days <= AUTO_MAX_DAYS else None
    return {"file": d["file"], "items": out, "renew": d.get("renew") is True, "auto_days": auto_days}


def auto_eligible(item: dict) -> bool:
    """Whether a finding may be accepted with no comment: High, Medium or Low, not known exploited, not malware."""
    return item["severity"] in AUTO_SEVERITIES and not item["kev"] and not item["id"].startswith("MAL-")


def command(text: str) -> re.Match | None:
    return COMMAND.search(text or "")


def reject(why: str) -> ValueError:
    return ValueError(why)


def check(m: re.Match, known: list[str], max_days: int = MAX_DAYS) -> tuple[list[str], int, str]:
    """(ids, days, reason) of a valid /accept command, or ValueError saying what is wrong."""
    days, reason = int(m["days"]), m["reason"].strip()
    if not 1 <= days <= max_days:
        raise reject(f"{days}d is not allowed: a risk is accepted for 1 to {max_days} days at a time (comment again to renew it)")
    if len(reason.split()) < MIN_WORDS or len(reason) > 600:
        raise reject(f"the reason needs at least {MIN_WORDS} words saying why the vulnerable code is not reachable here, or why the risk is accepted")
    if "<" in reason or ">" in reason:
        raise reject("the reason contains < or >: write the reason itself, not the placeholder")
    ids = known if m["ids"].lower() == "all" else [x for x in m["ids"].split(",") if x]
    if not ids or len(set(ids)) != len(ids):
        raise reject("name the ids to accept, separated by commas, or `all`")
    unknown = [x for x in ids if x not in known]
    if unknown:
        raise reject(f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not on this issue's list ({', '.join(known)})")
    return ids, days, reason


def lines_for(items: list[dict], ids: list[str], expires: date, reason: str) -> list[str]:
    where = {i["id"]: i["where"] for i in items}
    return [f"{id_}  {expires.isoformat()}  {where[id_]}; {reason}" for id_ in ids]


def present(text: str) -> set[str]:
    """The ids already listed in the file (an expired line counts: the user renews or removes it by hand)."""
    out = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.add(line.split(None, 1)[0])
    return out


def renew_lines(text: str, ids: list[str], expires: date, reason: str, today: date) -> tuple[str, list[str]]:
    """(the file with those ids' lines given a later expiry, the new lines). The old reason stays, followed by the renewal and its own reason.
    A line that already runs longer, and an id that is not in the file, are left alone."""
    changed, out = [], []
    for raw in (text or "").splitlines():
        parts = raw.strip().split(None, 2)
        if len(parts) == 3 and parts[0] in ids and not raw.lstrip().startswith("#") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]) \
                and date.fromisoformat(parts[1]) < expires:
            raw = f"{parts[0]}  {expires.isoformat()}  {parts[2]} | renewed {today.isoformat()}: {reason}"
            changed.append(raw)
        out.append(raw)
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), changed


class Exceptions:
    def __init__(self, github, cfg, today=date.today):
        self.github, self.cfg, self.today = github, cfg, today

    def target(self) -> tuple[str, str]:
        if not getattr(self.cfg, "exceptions_repo", ""):
            raise policy.PolicyError("accepting risks by comment is off: EXCEPTIONS_REPO is not set")
        return policy.split_repo(self.cfg.exceptions_repo, "")

    async def _read(self, owner, repo, path) -> tuple[str, str | None]:
        try:
            doc = await self.github.req("GET", f"/repos/{owner}/{repo}/contents/{path}")
        except Exception as e:      # a file that is not there yet starts the list
            if getattr(e, "status", None) == 404:
                return "", None
            raise
        return base64.b64decode(doc["content"]).decode(), doc["sha"]

    async def apply(self, repo_name: str, number: int) -> dict:
        """Apply every new /accept comment on one Decision issue. Returns {'applied': [lines], 'answered': [comment ids], 'left': [ids]}."""
        eo, er = self.target()
        owner, repo = await self.github.resolve(repo_name)
        issue = await self.github.get_issue(owner, repo, number)
        if "type:decision" not in issue["labels"] or not issue["trusted"] or issue["state"] != "open":
            raise policy.PolicyError(f"#{number} is not an open Decision issue written by a trusted author")
        if "status:done" in issue["labels"]:        # answered earlier: it is finished, so it is closed (older ones were left open)
            await self.github.update_issue(owner, repo, number, None, None, "exceptions", close=True)
            return {"applied": [], "answered": [], "left": [], "closed": True}
        marker = decision(issue["body"])
        if not marker:
            raise policy.PolicyError(f"#{number} carries no valid decision line")
        answered = {int(x) for c in issue["comments"] if c["trusted"] for x in DONE.findall(c["body"])}
        accepted = {i for c in issue["comments"] if c["trusted"] and DONE.search(c["body"]) for i in re.findall(r"`(\S+)  \d{4}-", c["body"])}
        known = [i["id"] for i in marker["items"]]
        own = [c for c in issue["comments"] if c["trusted"]]
        auto_done = any(AUTO_MARK in c["body"] for c in own)
        declined = any(DECLINED_MARK in c["body"] for c in own)
        if auto_done and not declined:
            accepted |= {i for c in own if AUTO_MARK in c["body"] for i in re.findall(r"`(\S+)  \d{4}-", c["body"])}
        out = {"applied": [], "answered": [], "left": [], "auto": []}
        if marker["auto_days"] and not marker["renew"] and not auto_done and not declined:
            await self._auto(eo, er, owner, repo, number, issue, marker, accepted, out)
        for c in issue["comments"]:
            if c["id"] in answered or not c["trusted"] or OWN_FOOTER.search(c["body"][-200:]) or DONE.search(c["body"]):
                continue
            if DECLINE.search(c["body"]) and not command(c["body"]):
                if AUTO_MARK in "".join(x["body"] for x in own) and DECLINED_MARK not in "".join(x["body"] for x in own):
                    got = await self.decline(repo_name, number, DECLINE.search(c["body"])["reason"].strip(), comment_id=c["id"])
                    out["declined"] = got["removed"]
                    accepted -= set(got["ids"])
                out["answered"].append(c["id"])
                continue
            m = command(c["body"])
            if not m:
                continue
            todo = [k for k in known if k not in accepted]
            try:
                ids, days, reason = check(m, todo)
                text, sha = await self._read(eo, er, marker["file"])
                until = self.today() + timedelta(days=days)
                if marker["renew"]:       # a renewal: the lines are already in the file, and get a later date
                    new, lines = renew_lines(text, ids, until, reason, self.today())
                    if lines:
                        await self.put(eo, er, marker["file"], new, sha, f"Renew {', '.join(ids)} for {days} days (decision #{number}, comment {c['id']})")
                    accepted.update(ids)
                    out["applied"] += lines
                    say = (f"Renewed until {until.isoformat()}:\n\n" + "\n".join(f"- `{ln}`" for ln in lines) if lines
                           else "Nothing to renew: those lines are gone from the file, or already run past that date.")
                else:
                    have = present(text)
                    ids = [i for i in ids if i not in have]
                    lines = lines_for(marker["items"], ids, until, reason)
                    if lines:
                        new = text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(lines) + "\n"
                        await self.put(eo, er, marker["file"], new, sha, f"Accept {', '.join(ids)} for {days} days (decision #{number}, comment {c['id']})")
                    accepted.update(ids)
                    out["applied"] += lines
                    say = (f"Accepted for {days} days, until {until.isoformat()}:\n\n"
                           + "\n".join(f"- `{ln}`" for ln in lines) if lines else "Nothing to add: those ids are already in the file.")
            except ValueError as e:
                say = f"Not applied: {e}."
            await self.github.comment_issue(owner, repo, number, f"{say}\n\n<!-- accepted {c['id']} -->", "exceptions")
            out["answered"].append(c["id"])
        out["left"] = [k for k in known if k not in accepted]
        # one accepted automatically stays open (without a status: label, so it is not waiting on anyone): /decline still works there
        if not out["left"] and out["answered"] and "status:done" not in issue["labels"] and not out.get("declined") \
                and AUTO_LABEL not in issue["labels"]:
            keep = [x for x in issue["labels"] if not x.startswith("status:")]
            await self.github.update_issue(owner, repo, number, None, keep + ["status:done"], "exceptions", close=True)
            out["closed"] = True
        return out

    async def _auto(self, eo, er, owner, repo, number, issue, marker, accepted, out):
        """Accept the eligible findings with no comment (see the module docstring); one answer on the issue, also when nothing qualified."""
        ok = [i for i in marker["items"] if auto_eligible(i) and i["id"] not in accepted]
        held = [i for i in marker["items"] if not auto_eligible(i)]
        lines = []
        if ok:
            text, sha = await self._read(eo, er, marker["file"])
            have = present(text)
            until = self.today() + timedelta(days=marker["auto_days"])
            reason = ("no fixed release, not known exploited (CISA KEV), not Critical " + AUTO_TAG.format(number=number))
            lines = lines_for(marker["items"], [i["id"] for i in ok if i["id"] not in have], until, reason)
            if lines:
                new = text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(lines) + "\n"
                await self.put(eo, er, marker["file"], new, sha,
                               f"Accept {', '.join(i['id'] for i in ok)} automatically for {marker['auto_days']} days (decision #{number})")
            accepted.update(i["id"] for i in ok)
            out["auto"] = lines
        say = ""
        if ok:
            say = (f"Accepted automatically for {marker['auto_days']} days (no fixed release, not known exploited, not Critical):\n\n"
                   + "\n".join(f"- `{ln}`" for ln in lines) + "\n\nTo say no, comment `/decline <reason>` here, or tell the Product Owner. "
                   "Declining removes these lines and brings the decision back to you.")
        if held:
            say += ("\n\n" if say else "") + "Not accepted automatically (Critical, unknown severity, or known exploited), still your decision: " \
                + ", ".join(f"`{i['id']}`" for i in held)
        await self.github.comment_issue(owner, repo, number, f"{say}\n\n{AUTO_MARK}", "exceptions")
        if ok:
            labels = [x for x in issue["labels"] if x != AUTO_LABEL and (held or not x.startswith("status:"))] + [AUTO_LABEL]
            await self.github.update_issue(owner, repo, number, None, labels, "exceptions")
            issue["labels"] = labels

    async def decline(self, repo_name: str, number: int, reason: str, comment_id: int | None = None) -> dict:
        """Take back what was accepted automatically on one Decision issue: remove those lines from the file, hand the issue back to the user
        (status:needs-you) and never accept it automatically again. Returns {'removed': [lines], 'ids': [ids]}. Lines the user accepted by comment are left alone."""
        reason = (reason or "").strip()
        if len(reason.split()) < 3 or len(reason) > 600 or "\n" in reason:
            raise policy.PolicyError("say in a few words (3 or more, one line) why the risk is not accepted")
        eo, er = self.target()
        owner, repo = await self.github.resolve(repo_name)
        issue = await self.github.get_issue(owner, repo, number)
        if "type:decision" not in issue["labels"] or not issue["trusted"]:
            raise policy.PolicyError(f"#{number} is not a Decision issue written by a trusted author")
        marker = decision(issue["body"])
        if not marker:
            raise policy.PolicyError(f"#{number} carries no valid decision line")
        own = [c for c in issue["comments"] if c["trusted"]]
        if any(DECLINED_MARK in c["body"] for c in own):
            return {"removed": [], "ids": [], "note": "already declined"}
        tag = AUTO_TAG.format(number=number)
        text, sha = await self._read(eo, er, marker["file"])
        known = {i["id"] for i in marker["items"]}
        keep, removed = [], []
        for raw in text.splitlines():
            parts = raw.strip().split(None, 1)
            (removed if parts and parts[0] in known and tag in raw and not raw.lstrip().startswith("#") else keep).append(raw)
        if removed:
            await self.put(eo, er, marker["file"], "\n".join(keep) + ("\n" if keep else ""), sha,
                           f"Decline the automatic acceptance of decision #{number}")
        ids = [r.split(None, 1)[0] for r in removed]
        said = ("Declined: " + reason + "\n\n" + ("Removed:\n\n" + "\n".join(f"- `{ln}`" for ln in removed) if removed
                                                  else "Nothing was in the file to remove.")
                + "\n\nThis decision is yours again: comment `/accept ...` to accept for a while, or leave it; it is never accepted automatically again.")
        await self.github.comment_issue(owner, repo, number, f"{said}\n\n{DECLINED_MARK}" + (f"<!-- accepted {comment_id} -->" if comment_id else ""),
                                        "exceptions")
        labels = [x for x in issue["labels"] if not x.startswith("status:") and x not in (AUTO_LABEL, DECLINED_LABEL)]
        await self.github.update_issue(owner, repo, number, None, labels + [DECLINED_LABEL, "status:needs-you"], "exceptions")
        return {"removed": removed, "ids": ids}

    async def put(self, owner, repo, path, text, sha, message):
        """The one write this module makes: a file of the exceptions repo, on its default branch."""
        eo, er = self.target()
        if (owner, repo) != (eo, er) or path not in FILES:
            raise policy.PolicyError(f"blocked write: {owner}/{repo}/{path}")
        info = await self.github.req("GET", f"/repos/{owner}/{repo}")
        body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": info["default_branch"]}
        if sha:
            body["sha"] = sha
        await self.github.put_file(owner, repo, path, body)
