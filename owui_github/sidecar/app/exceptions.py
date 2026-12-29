"""Accepting a risk by commenting on its Decision issue, instead of editing the exceptions file by hand.

The audit opens a `Decision:` issue (label `type:decision`, created with the runner's workspace key only) for findings that have no fix
yet. Its body ends with one machine-readable line naming exactly what can be accepted:

    <!-- decision {"file":"package-exceptions.txt","items":[{"id":"CVE-2026-1","scope":"image:docker","where":"busybox 1.37 in image docker:29.10.0-dind; ..."}]} -->

The user accepts by commenting, on github.com, one line:

    /accept CVE-2026-1,CVE-2026-2 30d the sandbox is isolated and the vulnerable code is not reachable from anything it runs
    /accept all 30d <reason>

`apply` then appends the matching lines to the file in the exceptions repo (EXCEPTIONS_REPO) and answers on the issue. Each line names its
scope after the date, the image or lock file the finding is in (`CVE-2026-1  2027-01-07  [image:docker]  busybox ...`): the audit and the
deployer's gate apply it there only (supply_chain/audit/scope.py in the compose repo). A marker written before scopes existed has none; it is
read from the finding's description (`... in image docker:29.10.0-dind`), and a finding whose scope cannot be read is not accepted.
What makes this safe:

  * the comment must be the user's own, typed by them: the account behind the token also writes every comment this tool posts for the
    runner, the audit and the Product Owner, so comments that carry this tool's footer (they all do, always) are never commands;
  * only ids the issue's own marker lists can be accepted, only in the one file the marker names (package-exceptions.txt), never a
    malware advisory, for at most MAX_DAYS days, with a reason of real words;
  * only the workspace key (the audit) can ask for it, and only the exceptions repo's file can be written, on its default branch;
  * a comment is applied once: the answer carries `<!-- accepted <comment id> -->`, and an id whose line is in force is not added twice
    (an expired line is replaced by the new one).

Automatic acceptance (the user's standing decision of 2026-12-19): a marker the audit writes with `"auto": {"days": N}` lets `apply` accept,
with no comment, every listed finding that is eligible: severity High, Medium or Low (never Critical, never unknown), not on CISA's KEV list,
never malware, for at most AUTO_MAX_DAYS days. The lines carry AUTO_TAG, the issue gets one `<!-- auto-accepted -->` answer and the label
`risk:auto-accepted`, and the audit sends the user an ntfy message. Saying no is
`decline` (the user's `/decline <reason>` comment, or the Product Owner's tool on the user's word): it removes only the lines that were accepted
automatically, gives the issue back to the user (status:needs-you, `risk:declined`, reopened if it was closed), and an
issue that was declined is never accepted automatically again. Declining only takes accepted risk away, so Open WebUI's key may ask for it.

Closing (the user's decision of 2026-12-29: "once a Decision is made to accept, the work is done"): a Decision closes, `status:done`, as soon
as nothing on it is left to decide, whether its findings were accepted automatically, by the user's `/accept`, or both. The exceptions file
and the audit's dashboard show what is accepted and until when; the weekly renewals issue brings lines back before they expire, and a
finding still there after its line expired gets a new Decision. A Decision with a Critical or known-exploited finding still undecided stays
open, waiting on the user. To say no to a closed one: the Product Owner's decline, or reopen it and comment `/decline <reason>`.

Ending (`end_auto`, the audit's daily run, workspace key only), for an issue accepted automatically that is still open (one with an undecided item, or from before
Decisions closed once accepted): when none of its lines is in force,
or until none of its findings is in the audit's scans (`gone`). Then its own lines leave the file, it gets one `<!-- auto-ended -->` answer
and is closed; a finding still there gets a new Decision from the audit. Refused while one of its lines is in force and the findings are
not gone.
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
ATTEMPT = re.compile(r"^/accept\b.*$", re.M)        # a line that starts like a command: answered with the right form when it is not one
ID = re.compile(r"^[A-Z][A-Z0-9]*-[0-9A-Za-z][0-9A-Za-z-]*$")
AUTO_MAX_DAYS = 30
AUTO_SEVERITIES = ("high", "medium", "low")
AUTO_MARK = "<!-- auto-accepted -->"
DECLINED_MARK = "<!-- declined -->"
AUTO_TAG = "[accepted automatically, decision #{number}]"
DECLINE = re.compile(r"^/decline[ \t]+(?P<reason>\S.*)$", re.M)
AUTO_LABEL, DECLINED_LABEL = "risk:auto-accepted", "risk:declined"
ENDED_MARK = "<!-- auto-ended -->"
SCOPE = re.compile(r"^(?:image|lock):[\w.\-/:]+(?:,(?:image|lock):[\w.\-/:]+)*$")
TOKEN = re.compile(r"^\[([^\[\]\s]+)\]$")
WHERE_IMAGE = re.compile(r"\bin image ([^\s;,]+)")
WHERE_LOCK = re.compile(r"\bin ([\w.-]+/[^\s;,]+\.(?:lock|json|txt|toml|yaml|yml))\b")


CLOSED_NOTE = ("Nothing on this Decision is left to decide, so it is closed: the accepted lines are in the exceptions file until their dates, "
               "and the audit's dashboard counts them. Before they expire the weekly renewals issue asks again; a finding still there after "
               "that gets a new Decision. To say no: tell the Product Owner, or reopen this issue and comment `/decline <reason>`.")


def scope_of_where(where: str) -> str:
    """The scope a finding's description names, as a line writes it (`image:docker`, `image:photoprism:local`, `lock:<repo>/<path>`), or ''.
    The image's tag and digest are left out: a line covers the repository, so a renewal outlives a tag bump."""
    m = WHERE_IMAGE.search(where or "")
    if m:
        ref = m[1].split("@", 1)[0]
        if ref.endswith(":local"):
            return f"image:{ref}"
        head, _, last = ref.rpartition("/")
        return f"image:{(head + '/' if head else '') + last.split(':', 1)[0]}"
    m = WHERE_LOCK.search(where or "")
    return f"lock:{m[1]}" if m else ""


def line_key(raw: str) -> tuple[str, str] | None:
    """(id, scope) of one line of the file (scope '' for a line written before scopes existed), or None for a comment or a blank."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    parts = line.split(None, 3)
    tok = TOKEN.match(parts[2]) if len(parts) >= 3 else None
    return parts[0], tok[1] if tok else ""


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
        given = i.get("scope")
        if given is not None and not (isinstance(given, str) and len(given) <= 200 and SCOPE.match(given)):
            return None
        out.append({"id": i["id"], "where": i["where"].strip(), "severity": sev.lower() if isinstance(sev, str) else "",
                    "kev": i.get("kev") is not False,        # a finding not said to be off the KEV list counts as on it
                    "scope": given if given is not None else ("" if d.get("renew") is True else scope_of_where(i["where"]))})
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
    """The lines accepting these ids, each scoped as its marker item says. ValueError for an item with no scope: a line without one would
    cover nothing (the audit names it as an error), so it is refused here, before anything is written."""
    by = {i["id"]: i for i in items}
    blind = [x for x in ids if not by[x].get("scope")]
    if blind:
        raise ValueError(f"the scope (the image or lock file) of {', '.join(blind)} cannot be read from this Decision; the audit opens a new "
                         "one with it, accept there")
    return [f"{id_}  {expires.isoformat()}  [{by[id_]['scope']}]  {by[id_]['where']}; {reason}" for id_ in ids]


def _expiry(raw: str) -> date | None:
    """The expiry date of one line of the file, or None for a comment, a blank or a line without a date."""
    parts = raw.strip().split(None, 2)
    if len(parts) < 2 or raw.lstrip().startswith("#") or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
        return None
    try:
        return date.fromisoformat(parts[1])
    except ValueError:
        return None


def present(text: str, today: date) -> set[tuple[str, str]]:
    """The (id, scope) pairs the file accepts now. An expired line does not count: accepting it again replaces it (drop_expired)."""
    out = set()
    for raw in (text or "").splitlines():
        key = line_key(raw)
        if key:
            when = _expiry(raw)
            if when is None or when > today:
                out.add(key)
    return out


def drop_expired(text: str, keys, today: date) -> str:
    """The file without the expired lines of these (id, scope) pairs, so a new acceptance replaces them instead of sitting next to them."""
    keys, kept = set(keys), []
    ids = {k[0] for k in keys}
    for raw in (text or "").splitlines():
        key, when = line_key(raw), _expiry(raw)
        # an expired line of the id written before scopes existed goes too: it covers nothing and would only sit there
        if key and (key in keys or (key[1] == "" and key[0] in ids)) and when is not None and when <= today:
            continue
        kept.append(raw)
    return "\n".join(kept) + ("\n" if kept and (text or "").endswith("\n") else "")


def renew_lines(text: str, ids: list[str], expires: date, reason: str, today: date, scopes: dict | None = None) -> tuple[str, list[str]]:
    """(the file with those ids' lines given a later expiry, the new lines). The old reason stays, followed by the renewal and its own reason.
    With `scopes` ({id: scope}), only the line of that id with that scope is renewed (one id may have a line per image). A line that
    already runs longer, and an id that is not in the file, are left alone."""
    changed, out = [], []
    for raw in (text or "").splitlines():
        parts = raw.strip().split(None, 2)
        key = line_key(raw)
        if len(parts) == 3 and parts[0] in ids and not raw.lstrip().startswith("#") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]) \
                and (not (scopes or {}).get(parts[0]) or key[1] == scopes[parts[0]]) and date.fromisoformat(parts[1]) < expires:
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
        marker = decision(issue["body"])
        answered = {int(x) for c in issue["comments"] if c["trusted"] for x in DONE.findall(c["body"])}
        unread = [c for c in issue["comments"] if c["id"] not in answered and c["trusted"] and not OWN_FOOTER.search(c["body"][-200:])
                  and not DONE.search(c["body"]) and (ATTEMPT.search(c["body"]) or DECLINE.search(c["body"]))]
        if "status:done" in issue["labels"] and not unread:     # answered earlier and nothing new: finished, so it is closed
            await self.github.update_issue(owner, repo, number, None, None, "exceptions", close=True)
            return {"applied": [], "answered": [], "left": [], "closed": True}
        if not marker:
            raise policy.PolicyError(f"#{number} carries no valid decision line")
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
                tried = ATTEMPT.search(c["body"])
                if tried:       # #413: "/accept CVE-... for 30 days as ..." was ignored without a word, so the risk stayed unaccepted
                    todo = [k for k in known if k not in accepted]
                    example = f"/accept {todo[0] if len(todo) == 1 else 'all'} 30d <why the risk is acceptable here>" if todo else "/accept all 30d <reason>"
                    await self.github.comment_issue(owner, repo, number,
                        f"Not applied: `{tried.group(0).strip()[:120]}` is not in the form `/accept <ids or all> <days>d <reason>`, so nothing was "
                        f"accepted. Write the days as a number followed by `d` (1 to {MAX_DAYS}), on one line, for example:\n\n`{example}`\n\n"
                        f"<!-- accepted {c['id']} -->", "exceptions")
                    out["answered"].append(c["id"])
                continue
            todo = [k for k in known if k not in accepted]
            try:
                ids, days, reason = check(m, todo)
                text, sha = await self._read(eo, er, marker["file"])
                until = self.today() + timedelta(days=days)
                if marker["renew"]:       # a renewal: the lines are already in the file, and get a later date
                    new, lines = renew_lines(text, ids, until, reason, self.today(), {i["id"]: i["scope"] for i in marker["items"]})
                    if lines:
                        await self.put(eo, er, marker["file"], new, sha, f"Renew {', '.join(ids)} for {days} days (decision #{number}, comment {c['id']})")
                    accepted.update(ids)
                    out["applied"] += lines
                    say = (f"Renewed until {until.isoformat()}:\n\n" + "\n".join(f"- `{ln}`" for ln in lines) if lines
                           else "Nothing to renew: those lines are gone from the file, or already run past that date.")
                else:
                    have = present(text, self.today())
                    scope_of = {i["id"]: i["scope"] for i in marker["items"]}
                    ids = [i for i in ids if (i, scope_of[i]) not in have]
                    lines = lines_for(marker["items"], ids, until, reason)
                    if lines:
                        text = drop_expired(text, [(i, scope_of[i]) for i in ids], self.today())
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
        # nothing left to decide: the work is done, so the Decision closes (accepted automatically, by comment, or both; see the docstring)
        decided = out["answered"] or out["auto"] or (auto_done and not declined)
        if not out["left"] and decided and not out.get("declined"):
            if not out["answered"] and not out["auto"]:     # one accepted on an earlier pass, from before Decisions closed when answered
                await self.github.comment_issue(owner, repo, number, CLOSED_NOTE + "\n\n<!-- closed-accepted -->", "exceptions")
            keep = [x for x in issue["labels"] if not x.startswith("status:")]
            await self.github.update_issue(owner, repo, number, None, keep + ["status:done"], "exceptions", close=True)
            out["closed"] = True
        return out

    async def _auto(self, eo, er, owner, repo, number, issue, marker, accepted, out):
        """Accept the eligible findings with no comment (see the module docstring); one answer on the issue, also when nothing qualified."""
        ok = [i for i in marker["items"] if auto_eligible(i) and i["id"] not in accepted and i["scope"]]
        held = [i for i in marker["items"] if not auto_eligible(i) or not i["scope"]]
        lines = []
        if ok:
            text, sha = await self._read(eo, er, marker["file"])
            have = present(text, self.today())
            until = self.today() + timedelta(days=marker["auto_days"])
            reason = ("no fixed release, not known exploited (CISA KEV), not Critical " + AUTO_TAG.format(number=number))
            fresh = [i["id"] for i in ok if (i["id"], i["scope"]) not in have]
            lines = lines_for(marker["items"], fresh, until, reason)
            if lines:
                text = drop_expired(text, [(i["id"], i["scope"]) for i in ok if i["id"] in fresh], self.today())
                new = text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(lines) + "\n"
                await self.put(eo, er, marker["file"], new, sha,
                               f"Accept {', '.join(i['id'] for i in ok)} automatically for {marker['auto_days']} days (decision #{number})")
            accepted.update(i["id"] for i in ok)
            out["auto"] = lines
        say = ""
        if ok:
            say = (f"Accepted automatically for {marker['auto_days']} days (no fixed release, not known exploited, not Critical):\n\n"
                   + "\n".join(f"- `{ln}`" for ln in lines) + "\n\n" + (CLOSED_NOTE if not held else
                   "To say no, comment `/decline <reason>` here, or tell the Product Owner. Declining removes these lines and brings the decision back to you."))
        if held:
            say += ("\n\n" if say else "") + "Not accepted automatically (Critical, unknown severity, known exploited, or no readable scope), still your decision: " \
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
        await self.github.update_issue(owner, repo, number, None, labels + [DECLINED_LABEL, "status:needs-you"], "exceptions",
                                       reopen=issue["state"] != "open")      # closed once accepted: the decision is the user's again
        return {"removed": removed, "ids": ids}

    async def end_auto(self, repo_name: str, number: int, gone: bool) -> dict:
        """Close a Decision issue whose automatic acceptance is over (the audit asks, daily): none of its lines is still in force, or
        (gone=True) none of its findings is in the audit's scans any more. Its own lines leave the file (the expired ones; with gone, all of
        them), the issue gets one answer and is closed. If the findings are still there, the audit opens a new Decision for them, which follows
        the usual rules. Refused while a line it accepted is still in force and the findings are not gone: ending it then would hide a risk
        that is still accepted. Returns {'closed': True, 'removed': [lines]}."""
        eo, er = self.target()
        owner, repo = await self.github.resolve(repo_name)
        issue = await self.github.get_issue(owner, repo, number)
        if "type:decision" not in issue["labels"] or not issue["trusted"] or issue["state"] != "open":
            raise policy.PolicyError(f"#{number} is not an open Decision issue written by a trusted author")
        own = [c for c in issue["comments"] if c["trusted"]]
        if AUTO_LABEL not in issue["labels"] or not any(AUTO_MARK in c["body"] for c in own) or any(DECLINED_MARK in c["body"] for c in own):
            raise policy.PolicyError(f"#{number} is not an automatically accepted Decision")
        marker = decision(issue["body"])
        if not marker:
            raise policy.PolicyError(f"#{number} carries no valid decision line")
        tag, today = AUTO_TAG.format(number=number), self.today()
        text, sha = await self._read(eo, er, marker["file"])
        mine = [raw for raw in text.splitlines() if tag in raw and _expiry(raw) is not None]
        live = [raw for raw in mine if _expiry(raw) > today]
        if live and not gone:
            last = max(_expiry(raw) for raw in live)
            raise policy.PolicyError(f"#{number} still has {len(live)} line(s) in force, until {last.isoformat()}")
        removed = mine if gone else [raw for raw in mine if raw not in live]
        if removed:
            keep = [raw for raw in text.splitlines() if raw not in removed]
            await self.put(eo, er, marker["file"], "\n".join(keep) + ("\n" if keep else ""), sha,
                           f"Remove the automatic acceptance of decision #{number} ({'its findings are gone' if gone else 'expired'})")
        why = ("None of these findings is in the audit's scans any more, so nothing is left to accept." if gone else
               "The automatic acceptance has ended: none of its lines is in force any more.")
        said = (why + ("\n\nRemoved from the file:\n\n" + "\n".join(f"- `{ln}`" for ln in removed) if removed else "")
                + ("" if gone else "\n\nIf the findings are still there and still have no fix, the audit opens a new Decision for them, which "
                   "follows the usual rules (accepted automatically again when they qualify)."))
        await self.github.comment_issue(owner, repo, number, f"{said}\n\n{ENDED_MARK}", "exceptions")
        labels = [x for x in issue["labels"] if not x.startswith("status:")]
        await self.github.update_issue(owner, repo, number, None, labels, "exceptions", close=True)
        return {"closed": True, "removed": removed}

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
