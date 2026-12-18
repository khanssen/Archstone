#!/usr/bin/env python3
"""Record how FedRAMP's own published records for each listing changed: data/fedramp/record-changes.json.

FedRAMP's status changelog is edited in place. When an entry's track, path, class, status or date is
changed, or an entry is removed, the current file shows only the result. The earlier versions survive in
the commit history of github.com/FedRAMP/marketplace-fedramp-gov-data. This reads that history and keeps,
per listing, what changed, the day, and the commit that changed it. Two files are read:

  fedramp-status-changelog.json   one entry per status change, keyed by unique_id (this format starts
                                  Jul 17, 2026; earlier versions carry no track, path or class)
  fedramp-frc-cso-pkg.json        the package overview published for each listing (from Jul 17, 2026)

Compared day by day (Eastern time), so a value that flips and flips back within a day is not a change.
Left out on purpose, because they are formatting and not a change to what the record says:
  - status names renamed across the whole file (STATUS below), "Unknown" for an empty class
  - dates that move by a day or less (time zone handling)
  - an entry removed and re-added the same day with the same content
  - bulk loads (more than 20 new package files in a day: October 2026, when FedRAMP generated files for
    existing listings from its product table). Those carry a default track (many 20x Pilot listings say
    Rev5), so a listing's first package file is recorded only if it was published outside such a load.

Append-only: a run adds days after the last one recorded and never rewrites earlier ones. If the last
recorded commit is no longer in FedRAMP's repository, it stops and leaves the file alone.
Needs a clone of that repository with its history.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = "https://github.com/FedRAMP/marketplace-fedramp-gov-data"
LOG, PKG = "fedramp-status-changelog.json", "fedramp-frc-cso-pkg.json"
EASTERN = ZoneInfo("America/New_York")
BULK = 20          # new package files in one day that make it a generated load, not provider filings
BACKDATED = 7      # an entry published more than this many days after the date it carries

TRACKS = {"Rev5", "20x", "20x Pilot"}
PATHS = {"Program", "Agency", "JAB", "20x"}
STATUS = {"Authorized": "FedRAMP Certified", "FRR": "FedRAMP Ready", "Legacy FedRAMP Ready": "FedRAMP Ready",
          "Agency Review": "Agency Authorization In Process", "Agency In Process": "Agency Authorization In Process",
          "Ageny In Process": "Agency Authorization In Process", "PMO Review": "FedRAMP In Process",
          "Initial Program Review": "FedRAMP In Process", "Final Program Review": "FedRAMP In Process"}


class Repo:
    def __init__(self, path: Path):
        self.path = path

    def run(self, *a: str) -> bytes:
        return subprocess.run(["git", "-C", str(self.path), *a], capture_output=True, check=True).stdout

    def has(self, rev: str) -> bool:
        return subprocess.run(["git", "-C", str(self.path), "merge-base", "--is-ancestor", rev, "HEAD"],
                              capture_output=True).returncode == 0

    def versions(self, file: str) -> list[tuple[str, str]]:
        """(commit, Eastern date) for each commit that touched the file, oldest first."""
        out = []
        for line in self.run("log", "--first-parent", "--reverse", "--format=%H %cI", "HEAD", "--", file).decode().splitlines():
            rev, stamp = line.split()
            out.append((rev, datetime.fromisoformat(stamp).astimezone(EASTERN).date().isoformat()))
        return out


def records(raw: bytes) -> list[dict] | None:
    try:
        d = json.loads(raw)["data"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    return d if isinstance(d, list) else next((v for v in d.values() if isinstance(v, list)), None)


def cls(v) -> str:
    v = (v or "").strip()
    if len(v) == 1 and v in "ABCD":
        v = "Class " + v
    return v if v.startswith("Class ") else ""


def parse_log(raw: bytes) -> dict | None:
    rows = records(raw)
    if rows is None:
        return None
    out = {}
    for r in rows:
        t = (r.get("cert_type") or "").strip()
        st = (r.get("to_status") or "").strip()
        shifted = bool(t) and t not in TRACKS      # FedRAMP has published a few rows with shifted columns
        out[r["unique_id"]] = None if shifted else {
            "pid": r["product_id"], "track": t, "path": p if (p := (r.get("cert_path") or "").strip()) in PATHS else "",
            "class": cls(r.get("cert_class")), "status": STATUS.get(st, st), "date": (r.get("transition_date") or "")[:10]}
    return out


def parse_pkg(raw: bytes) -> dict | None:
    rows = records(raw)
    if rows is None:
        return None
    out = {}
    for r in rows:
        si = r.get("serviceIdentification") or {k.split(".", 1)[1]: v for k, v in r.items() if k.startswith("serviceIdentification.")}
        pid = r.get("ZD_frid_retro") or si.get("fedRampPackageId")
        t = (si.get("certificationType") or "").strip()
        if pid:
            out[pid] = {"track": t if t in TRACKS else "", "path": (si.get("certificationPath") or "").strip(),
                        "class": cls(si.get("certificationClass"))}
    return out


def gap(a: str, b: str) -> int:
    try:
        return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)
    except ValueError:
        return 9999


def days(repo: Repo, file: str, parse, carry: bool):
    """Yield (date, commit, state before the day, state after it). The first yield has before=None."""
    prev, cur, day, rev_changed = None, None, None, None
    last_raw = None
    for rev, d in repo.versions(file):
        raw = repo.run("show", f"{rev}:{file}")
        if raw == last_raw:
            continue
        last_raw = raw
        state = parse(raw)
        if state is None or not state:
            continue
        if carry:                                   # unreadable row: keep what it said before
            state = {k: (v if v is not None else (cur or {}).get(k)) for k, v in state.items()}
            state = {k: v for k, v in state.items() if v is not None}
        elif cur is not None and len(state) < .5 * len(cur):
            continue                                # a truncated publish (Nov 4, 2026), not 800 removals
        if day is not None and d != day:
            yield day, revs, prev, cur
            prev, revs = cur, []
        elif day is None:
            revs = []
        revs.append((rev, state))
        cur, day = state, d
    if day is not None:
        yield day, revs, prev, cur


def commit_for(revs: list, test) -> str:
    """First commit of the day from which `test` holds to the end of the day."""
    hit = revs[-1][0]
    for rev, state in reversed(revs):
        if not test(state):
            break
        hit = rev
    return hit


def log_events(repo: Repo):
    known: set[str] = set()
    for day, revs, prev, cur in days(repo, LOG, parse_log, carry=True):
        if prev is None:
            known = {r["pid"] for r in cur.values()}
            continue
        gone = {k: v for k, v in prev.items() if k not in cur or cur[k]["pid"] != v["pid"]}
        new = {k: v for k, v in cur.items() if k not in prev or prev[k]["pid"] != v["pid"]}
        for k in list(gone):                        # replaced under a new ID with the same content
            g = gone[k]
            twin = next((n for n, v in new.items() if v["pid"] == g["pid"] and v["status"] == g["status"]
                         and gap(v["date"], g["date"]) <= 1), None)
            if twin:
                yield from edits(day, revs, g, new.pop(twin), twin)
                del gone[k]
        for k, v in cur.items():
            if k in prev and prev[k]["pid"] == v["pid"]:
                yield from edits(day, revs, prev[k], v, k)
        for k, v in gone.items():
            yield v["pid"], {"date": day, "commit": commit_for(revs, lambda s: k not in s or s[k]["pid"] != v["pid"]),
                             "src": "log", "what": "removed", "status": v["status"], "on": v["date"]}
        firsts = {}
        for k, v in sorted(new.items(), key=lambda kv: kv[1]["date"]):
            at = commit_for(revs, lambda s: k in s)
            if v["pid"] not in known:
                firsts.setdefault(v["pid"], (at, v))
            elif gap(v["date"], day) > BACKDATED and v["date"] < day:
                yield v["pid"], {"date": day, "commit": at, "src": "log", "what": "backdated", "status": v["status"], "on": v["date"]}
        for pid, (at, v) in firsts.items():
            known.add(pid)
            yield pid, {"date": day, "commit": at, "src": "log", "what": "first", "status": v["status"],
                        "track": v["track"], "path": v["path"], "class": v["class"]}


def edits(day, revs, a, b, key):
    for f in ("track", "path", "class", "status", "date"):
        if a[f] == b[f] or (f == "date" and gap(a[f], b[f]) <= 1):
            continue
        yield b["pid"], {"date": day, "commit": commit_for(revs, lambda s: key in s and s[key][f] == b[f]), "src": "log",
                         "what": "edit", "field": f, "from": a[f], "to": b[f],
                         **({"status": b["status"], "on": a["date"] if f == "date" else b["date"]} if f in ("status", "date") else {})}


def pkg_events(repo: Repo):
    seen: set[str] = set()
    for day, revs, prev, cur in days(repo, PKG, parse_pkg, carry=False):
        prev = prev or {}
        load = sum(pid not in seen for pid in cur) > BULK
        for pid, v in cur.items():
            if pid not in prev:
                if pid not in seen and v["track"] and not load:
                    yield pid, {"date": day, "commit": commit_for(revs, lambda s: pid in s), "src": "pkg", "what": "first",
                                "track": v["track"], "path": v["path"], "class": v["class"]}
                seen.add(pid)
                continue
            for f in ("track", "path", "class"):
                if prev[pid][f] != v[f]:
                    yield pid, {"date": day, "commit": commit_for(revs, lambda s: pid in s and s[pid][f] == v[f]),
                                "src": "pkg", "what": "edit", "field": f, "from": prev[pid][f], "to": v[f]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fr-repo", required=True, type=Path, help="clone of FedRAMP's repository, with history")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    repo = Repo(args.fr_repo)
    head = repo.run("rev-parse", "HEAD").decode().strip()

    old = json.loads(args.out.read_text(encoding="utf-8")) if args.out.exists() else None
    if old and not repo.has(old["last_commit"]):
        sys.exit(f"record_changes: {old['last_commit']} is no longer in FedRAMP's repository; its history was rewritten. "
                 f"Keeping the recorded changes as they are.")
    if old and old["last_commit"] == head:
        print("record_changes: nothing new"); return

    found: dict[str, list[dict]] = {}
    for pid, e in [*log_events(repo), *pkg_events(repo)]:
        row = found.setdefault(pid, [])
        if e not in row:                            # several entries of one listing edited the same way
            row.append(e)
    if old:
        # Days before the last recorded one are settled; that day may have been recorded part-way through.
        for pid in set(found) | set(old["listings"]):
            keep = [e for e in old["listings"].get(pid, []) if e["date"] < old["last_day"]]
            found[pid] = keep + [e for e in found.get(pid, []) if e["date"] >= old["last_day"]]
    found = {k: sorted(v, key=lambda e: (e["date"], e["src"] == "log")) for k, v in sorted(found.items()) if v}

    last_day = max(d for f in (LOG, PKG) for _, d in repo.versions(f)[-1:])
    args.out.write_text(json.dumps({"repository": REPO, "files": [LOG, PKG], "last_commit": head, "last_day": last_day,
                                    "listings": found}, ensure_ascii=False, separators=(",", ":")).replace('],"', '],\n"') + "\n",
                        encoding="utf-8")
    c = Counter((e["src"], e["what"], e.get("field", "")) for v in found.values() for e in v)
    print(f"record_changes: {sum(c.values())} changes on {len(found)} listings to {last_day}")
    for k, n in c.most_common():
        print("  ", *k, n)


if __name__ == "__main__":
    main()
