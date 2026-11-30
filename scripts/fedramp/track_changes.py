#!/usr/bin/env python3
"""Report marketplace listings whose certification track changed between two snapshots.

The lookup's verdicts rest on the track (traditional Rev5 vs 20x / 20x Pilot)
deciding before the class. If listings start moving between tracks in the
export, that has to be seen the day it happens. Compares cert_type, and also
reports changes to cert_path and cert_class, for every listing present in both
snapshots.

With --raw-dir it also reports, for listings that are certified, a new assessor or a later certified
date than any earlier snapshot showed. Those are how an upgrade on the same listing shows up (Perplexity's
Feb 2026 pilot authorization, assessed by the PMO, became a Class C one assessed by 360 Advanced on Oct 28,
2026, and the export showed only the new one). Blank values are skipped: the export empties fields and
refills them, so each listing is compared with the last non-blank value from any earlier snapshot.

Writes a Markdown issue body to --body and found=true|false to $GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_page as bp  # noqa: E402

FIELDS = ("cert_type", "cert_path", "cert_class")
POST = ("independent_assessor", "cert_date")     # checked on certified listings only
CERTIFIED = ("FedRAMP Certified", "FedRAMP Authorized")


MIN_DATE_SHIFT = 30   # days; smaller moves are FedRAMP correcting a date, not a new certification
SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|company|co|lp|llp|pllc|dba)\b")


def assessor_key(v: str) -> str:
    """Same assessor under different spellings ('Lunarline, Inc.' / 'Lunar Line') gives the same key."""
    kind, name = bp.classify_assessor(v)
    if kind == "pmo":
        return "pmo"
    k = bp._akey(name or v)
    return re.sub(r"\s+", "", SUFFIX.sub(" ", k))


def blank(v) -> bool:
    return v in (None, "", "Unknown", "N/A")


def last_seen(raw_dir: Path, before: Path) -> dict[str, dict[str, str]]:
    """Last non-blank assessor and certified date per listing across every snapshot before `before`."""
    seen: dict[str, dict[str, str]] = {}
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        if f.name >= before.name:
            break
        ps, _ = bp.load_snapshot(f)
        for p in ps:
            for k in POST:
                v = p.get(k)
                if not blank(v):
                    seen.setdefault(p["id"], {})[k] = str(v)[:10] if k == "cert_date" else str(v).strip()
    return seen


def post_auth(new: list[dict], seen: dict[str, dict[str, str]]) -> list[dict]:
    out = []
    for p in new:
        if p.get("status") not in CERTIFIED:
            continue
        prev = seen.get(p["id"], {})
        diff = {}
        a, b = prev.get("independent_assessor"), p.get("independent_assessor")
        if a and not blank(b) and assessor_key(a) != assessor_key(str(b)):
            diff["independent_assessor"] = (a, str(b).strip())
        a, b = prev.get("cert_date"), p.get("cert_date")
        if a and not blank(b) and (date.fromisoformat(str(b)[:10]) - date.fromisoformat(a)).days >= MIN_DATE_SHIFT:
            diff["cert_date"] = (a, str(b)[:10])
        if diff:
            out.append({"id": p["id"], "csp": p.get("csp", ""), "cso": p.get("cso", ""),
                        "status": p.get("status", ""), "diff": diff, "post": True})
    return out


def changes(old: list[dict], new: list[dict]) -> list[dict]:
    before = {p["id"]: p for p in old}
    out = []
    for p in new:
        q = before.get(p["id"])
        if not q:
            continue
        diff = {f: (q.get(f) or "", p.get(f) or "") for f in FIELDS if (q.get(f) or "") != (p.get(f) or "")}
        # Only a track change, or a path/class change on a listing that isn't just being classified for the
        # first time, is worth a look; "Unknown" -> a class is ordinary intake progress.
        if "cert_type" in diff or any(a not in ("", "Unknown") for f, (a, b) in diff.items()):
            out.append({"id": p["id"], "csp": p.get("csp", ""), "cso": p.get("cso", ""),
                        "status": p.get("status", ""), "diff": diff})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--old", required=True, type=Path)
    ap.add_argument("--new", required=True, type=Path)
    ap.add_argument("--body", required=True, type=Path)
    ap.add_argument("--assessors", type=Path, help="data/fedramp/assessors.json, to match assessor spellings")
    ap.add_argument("--raw-dir", type=Path, help="all snapshots, for the post-authorization check")
    args = ap.parse_args()

    bp.load_assessors(args.assessors)
    old, _ = bp.load_snapshot(args.old)
    new, _ = bp.load_snapshot(args.new)
    found = changes(old, new)
    if args.raw_dir:
        seen = last_seen(args.raw_dir, args.new)
        have = {c["id"]: c for c in found}
        for c in post_auth(new, seen):
            if c["id"] in have:
                have[c["id"]]["diff"].update(c["diff"])
                have[c["id"]]["post"] = True
            else:
                found.append(c)
    track = [c for c in found if "cert_type" in c["diff"]]
    post = [c for c in found if c.get("post")]

    lines = []
    if found:
        lines += [f"Between `{args.old.name}` and `{args.new.name}`, {len(found)} "
                  f"{'listing changed' if len(found) == 1 else 'listings changed'} track, path, class, assessor "
                  f"or certified date ({len(track)} changed track; {len(post)} changed after authorization).", "",
                  "A track change moves a listing between traditional and 20x rules on /fedramp-lookup/. "
                  "Check whether the change reflects the listing's actual certification before the next rebuild.", ""]
        if post:
            lines += ["A new assessor or a later certified date on an authorized listing usually means a new "
                      "authorization on the same listing (an upgrade, or a pilot moving to the 2026 program). The "
                      "export then shows only the new one, so check the lookup card's \"Authorizations on this "
                      "listing\" and which agency ATOs predate it.", ""]
        for c in sorted(found, key=lambda c: ("cert_type" not in c["diff"], c["csp"].lower())):
            lines.append(f"### {c['csp']} — {c['cso']} (`{c['id']}`)")
            lines.append(f"{c['status']} · [marketplace]({bp.MARKETPLACE_URL}{c['id']}/) · "
                         f"[lookup](https://www.archstonesecurity.com/fedramp-lookup/?id={c['id']})")
            lines += [f"- **{f}**: `{a or 'blank'}` → `{b or 'blank'}`" for f, (a, b) in c["diff"].items()]
            lines.append("")
    args.body.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"found={'true' if found else 'false'}\n")
    print(f"track_changes: {len(found)} listing(s) changed track, path, class, assessor or certified date "
          f"({len(track)} track, {len(post)} after authorization)")


if __name__ == "__main__":
    main()
