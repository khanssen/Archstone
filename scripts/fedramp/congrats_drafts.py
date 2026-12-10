#!/usr/bin/env python3
"""Draft congratulation posts for listings FedRAMP newly certified. Drafts only: nothing is posted.

The marketplace export is not reliable enough to post from directly, so a listing becomes a draft
only when all of these hold:

  1. It is a real transition: the listing was in an earlier snapshot with a non-certified status,
     and has been certified in every snapshot since. Listings that first appear already certified
     (Cisco, Transform9 and Salesforce did this in Oct 2026, then vanished) never become drafts.
  2. Its own event log has a "Status changed ... to FedRAMP Certified/Authorized" entry, dated within
     --recent-days of today and no later than the first snapshot that showed it certified.
  3. The new status has held for at least --hold-snapshots later snapshots spanning --hold-days days.
  4. FedRAMP's cert_type and cert_class are both filled in. The post's wording comes only from them.

Anything that fails a check for a reason other than "not held long enough yet" goes on a review list
instead. Class changes, relabels and new certified dates on listings already certified are not news
and are ignored.

Each listing is drafted or noted once; data/fedramp/congrats-state.json remembers which.
Writes the drafts to --out-dir/drafts-YYYY-MM-DD.md, a Markdown issue body to --body, and
found=true|false to $GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_page as bp  # noqa: E402

CERTIFIED = ("FedRAMP Certified", "FedRAMP Authorized")
TYPES = ("Rev5", "20x", "20x Pilot")
LOOKUP = "https://archstonesecurity.com/fedramp-lookup/?id="
EVENT = re.compile(r"\bto (FedRAMP Certified|FedRAMP Authorized)\s*$")
SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|company|co|lp|llp|pllc|plc|limited|gmbh)\b\.?", re.I)


def blank(v) -> bool:
    return v in (None, "", "Unknown", "N/A")


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", SUFFIX.sub("", (s or "").lower()))


def iso(d: str) -> date:
    return date.fromisoformat(d[:10])


def load_snaps(raw_dir: Path) -> list[tuple[date, dict[str, dict]]]:
    out = []
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        ps, _ = bp.load_snapshot(f)
        out.append((iso(f.name[len("products-"):]), {p["id"]: p for p in ps}))
    return out


def cert_event(p: dict) -> str | None:
    """Date (YYYY-MM-DD) of the latest event-log entry moving this listing into certified status."""
    best = None
    for e in p.get("event_log") or []:
        d = (e.get("description") or "").strip()
        if not EVENT.search(d) or re.search(r"from (FedRAMP Certified|FedRAMP Authorized) to", d):
            continue
        when = (e.get("date") or "")[:10]
        if when and (best is None or when > best):
            best = when
    return best


def post_text(p: dict, names: dict) -> tuple[str, list[str]]:
    """The draft, and any notes for Karen about it."""
    notes = []
    co = names.get("companies", {}).get(p["csp"])
    if co and co.get("display"):
        company = co["display"]
    else:
        company = p["csp"]
        notes.append(f'Company name is as the export spells it. Add "{p["csp"]}" to data/fedramp/congrats-names.json to set a display name.')
    if co and co.get("linkedin"):
        company = f'{company} ({co["linkedin"]})'

    # House style: never "Rev5" in Archstone copy; the traditional track is "traditional FedRAMP".
    track = "traditional FedRAMP" if p["cert_type"] == "Rev5" else f'FedRAMP {p["cert_type"]}'
    kind = f'{track} {p["cert_class"]} certification'
    product = p["cso"].strip()
    plain = co.get("display") if co else p["csp"]
    line = f"Congratulations to {company} on {kind}"
    line += "." if norm(product) == norm(plain) else f" for {product}."

    akind, aname = bp.classify_assessor(p.get("independent_assessor") or "")
    if akind == "3pao":
        shown = bp.assessor_label(aname).rstrip(".")   # "A-LIGN", not the legal name
        tag = names.get("assessors", {}).get(shown, {}).get("linkedin")
        line += f" Assessed by {shown}{f' ({tag})' if tag else ''}."
    elif akind == "other":
        notes.append(f'Assessor left out: the export lists "{aname}", which isn\'t on the recognized-3PAO list.')
    line += f"\n\n{LOOKUP}{p['id']}"
    return line, notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--raw-dir", required=True, type=Path)
    ap.add_argument("--names", required=True, type=Path)
    ap.add_argument("--state", required=True, type=Path)
    ap.add_argument("--assessors", type=Path, help="assessors.json, so the 3PAO names match the site")
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--body", required=True, type=Path)
    ap.add_argument("--today", default=date.today().isoformat())
    ap.add_argument("--recent-days", type=int, default=30)
    ap.add_argument("--hold-snapshots", type=int, default=2)
    ap.add_argument("--hold-days", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing")
    a = ap.parse_args()

    if a.assessors and hasattr(bp, "load_assessors"):
        bp.load_assessors(a.assessors)
    today = iso(a.today)
    cutoff = today - timedelta(days=a.recent_days)
    names = json.loads(a.names.read_text(encoding="utf-8")) if a.names.exists() else {}
    state = json.loads(a.state.read_text(encoding="utf-8")) if a.state.exists() else {"drafted": {}, "noted": {}}
    snaps = load_snaps(a.raw_dir)
    if len(snaps) < 2:
        print("Need at least two snapshots.")
        return 0
    last_i = len(snaps) - 1
    last_day, latest = snaps[-1]

    drafts, review, waiting = [], [], []
    for lid, p in sorted(latest.items(), key=lambda kv: (kv[1]["csp"], kv[1]["cso"])):
        if p["status"] not in CERTIFIED or lid in state["drafted"] or lid in state["noted"]:
            continue
        k = last_i                                     # start of the unbroken certified run
        while k > 0 and lid in snaps[k - 1][1] and snaps[k - 1][1][lid]["status"] in CERTIFIED:
            k -= 1
        if k == 0:
            continue                                   # certified since tracking began: old news
        first_day = snaps[k][0]
        label = f'{p["csp"]} — {p["cso"]} (`{lid}`)'
        seen_before = [s[lid] for _, s in snaps[:k] if lid in s]

        if lid not in snaps[k - 1][1]:
            if any(q["status"] in CERTIFIED for q in seen_before):
                continue                               # back after a dropout: not news
            if not seen_before and first_day >= cutoff:
                review.append((lid, label, f"Appeared already certified on {first_day}, with no earlier status. "
                               "Three listings did this in Oct 2026 and then vanished. Check the marketplace before posting anything."))
            continue
        if any(q["status"] in CERTIFIED for q in seen_before):
            review.append((lid, label, f"Certified again on {first_day} after losing certified status earlier. Check what happened."))
            continue

        ev = cert_event(p)
        if not ev:
            review.append((lid, label, f"Certified since {first_day}, but its event log has no dated status change to certified."))
            continue
        if iso(ev) < cutoff:
            continue                                   # a late backfill of an old certification: not news
        if iso(ev) > first_day + timedelta(days=1):
            review.append((lid, label, f"Event log dates the certification {ev}, after the snapshot that first showed it ({first_day})."))
            continue
        if p["cert_type"] not in TYPES or blank(p.get("cert_class")):
            review.append((lid, label, f'Certified {ev}, but the export gives type "{p["cert_type"]}" and class "{p.get("cert_class")}".'))
            continue
        held = last_i - k
        if held < a.hold_snapshots or (last_day - first_day).days < a.hold_days:
            waiting.append((lid, label, f"certified {ev}; seen in {held + 1} snapshot(s) since {first_day}"))
            continue
        text, notes = post_text(p, names)
        drafts.append((lid, label, ev, first_day, held + 1, p.get("independent_assessor"), text, notes))

    if not drafts and not review:
        print(f"No new drafts or review items. {len(waiting)} waiting to hold.")
        for w in waiting:
            print("  waiting:", w[1], "-", w[2])
        _output(False)
        return 0

    md = [f"# Congratulation drafts, {a.today}", "",
          "Drafts only. Check each one against its marketplace listing before you post it.", ""]
    if drafts:
        md += ["## Ready to post", ""]
        for lid, label, ev, first_day, n, assessor, text, notes in drafts:
            md += [f"### {label}", "", "```", text, "```", "",
                   f"- Event log: status changed to certified on {ev}",
                   f"- Certified in every snapshot since {first_day} ({n} snapshots)",
                   f"- Assessor in the export: {assessor or '(blank)'}"]
            md += [f"- **Note:** {x}" for x in notes]
            md += [""]
    if review:
        md += ["## Check before posting anything", ""]
        md += [f"- {label}: {why}" for _, label, why in review] + [""]
    if waiting:
        md += ["## Waiting for the status to hold (no action needed)", ""]
        md += [f"- {label}: {why}" for _, label, why in waiting] + [""]
    text = "\n".join(md)

    if a.dry_run:
        print(text)
        return 0
    a.out_dir.mkdir(parents=True, exist_ok=True)
    (a.out_dir / f"drafts-{a.today}.md").write_text(text, encoding="utf-8")
    a.body.write_text(text, encoding="utf-8")
    for lid, _, ev, *_ in drafts:
        state["drafted"][lid] = {"on": a.today, "event": ev}
    for lid, _, why in review:
        state["noted"][lid] = {"on": a.today, "why": why}
    a.state.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _output(True)
    return 0


def _output(found: bool) -> None:
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(f"found={'true' if found else 'false'}\n")


if __name__ == "__main__":
    sys.exit(main())
