"""Build /fedramp-solicitations/ and /cui-solicitations/ from the SAM.gov tracker's data.

The data comes from khanssen/sam-fedramp-tracker (docs/data.json and docs/cui.json), which refreshes weekly
from SAM.gov's public Contract Opportunities bulk files. This script wraps the page template (page.html, or
cui_page.html with --page cui) in the site's navigation and styles, and checks the data before it replaces
the published copy.

  python scripts/sam/build_sam_page.py --data NEW.json --nav-source index.html --out fedramp-solicitations
  python scripts/sam/build_sam_page.py --page cui --data NEW.json --nav-source index.html --out cui-solicitations \
      --embed nist-800-171.html      # also refresh the figures on the 800-171 page

Refuses (exit 1, nothing written) if the new data lacks the fields the page reads, or has far fewer rows
than the published copy: a broken download should not replace a good page.
"""
import argparse
import datetime as dt
import html
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "fedramp"))
import build_page as bp  # noqa: E402  site nav, base styles

# page kind -> (template, fields the page can't do without)
PAGES = {
    "fedramp": ("page.html", {"NoticeId", "Bucket", "FedRAMPLevels", "FedRAMPStatusWords", "PostedDate",
                              "OpportunityKey", "Title", "Agency"}),
    "cui": ("cui_page.html", {"NoticeId", "Bucket", "Revisions", "Civilian", "Awardee", "PostedDate",
                              "OpportunityKey", "Title", "Agency"}),
}
MIN_ROW_SHARE = 0.9   # new data must keep at least 90% of the published copy's rows


def check(new: dict, old: dict | None, need: set) -> str | None:
    missing = need - set(new.get("fields") or [])
    if missing:
        return f"fields missing: {sorted(missing)}"
    if not new.get("rows"):
        return "no rows"
    if old and old.get("rows") and len(new["rows"]) < MIN_ROW_SHARE * len(old["rows"]):
        return f"rows fell from {len(old['rows'])} to {len(new['rows'])}"
    if old and new.get("generated", "") < old.get("generated", ""):
        return f"older than the published copy ({new.get('generated')} < {old.get('generated')})"
    return None


def day(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return f"{d:%b} {d.day}, {d.year}"


def cui_block(data: dict) -> str:
    """The figures box for the 800-171 page, counted the way cui_page.html counts them: notices grouped into
    opportunities, each under the strongest language any of its notices used."""
    notices = [dict(zip(data["fields"], r)) for r in data["rows"]]
    rank = {b: i for i, b in enumerate(data["buckets"])}
    opps: dict = {}
    for n in notices:
        o = opps.setdefault(n["OpportunityKey"], {"rank": 99, "revs": set(), "latest": n})
        o["rank"] = min(o["rank"], rank[n["Bucket"]])
        o["revs"] |= set(filter(None, n["Revisions"].split(";")))
        if n["PostedDate"] >= o["latest"]["PostedDate"]:
            o["latest"] = n
    none = rank["800-171, no revision stated"]
    r3 = sorted((o["latest"] for o in opps.values() if "3" in o["revs"]), key=lambda n: n["PostedDate"], reverse=True)
    figures = [(len(r3), "name Revision 3"), (sum("2" in o["revs"] for o in opps.values()), "name Revision 2"),
               (sum(o["rank"] == none for o in opps.values()), "name 800-171 but no revision"),
               (sum(o["rank"] == 0 for o in opps.values()), "name GSA's CUI guide")]
    title = lambda t: html.escape(t if len(t) <= 90 else t[:90].rsplit(" ", 1)[0] + "…")
    out = ['<section class="notices" aria-labelledby="notices-h">',
           '  <h2 id="notices-h">What contract notices say now</h2>',
           f'  <p>SAM.gov contract opportunities posted since {day(data["startDate"])}, by the revision of 800-171 they name.</p>',
           '  <ul class="figures">', *(f"    <li><b>{v:,}</b>{label}</li>" for v, label in figures), '  </ul>']
    if r3:
        out += ['  <h3>Latest to name Revision 3</h3>', '  <ul class="recent">',
                *(f'    <li><a href="https://sam.gov/opp/{html.escape(n["NoticeId"])}/view" target="_blank" rel="noopener">{title(n["Title"])}</a>, '
                  f'{html.escape((n["SubTier"] or n["Agency"]).title().replace(" Of ", " of ").replace(" The ", " the ").replace("Dept ", "Department ").replace(" And ", " and "))}, {day(n["PostedDate"])}</li>' for n in r3[:3]), '  </ul>']
    out += ['  <p><a href="/cui-solicitations/">See every notice, who posted it and which are open</a></p>',
            f'  <p class="source">Source: SAM.gov, data as of {day(data["generated"][:10])}, updated weekly. Notice titles and descriptions only, not attachments. '
            'Naming a revision is not always the same as requiring it.</p>', '</section>']
    return "\n".join("        " + line for line in out)


def embed(path: Path, block: str) -> None:
    with path.open(encoding="utf-8", newline="") as fh:
        page = fh.read()
    nl = "\r\n" if "\r\n" in page else "\n"
    new, n = re.subn(r"(<!-- cui-notices:start[^\n]*?-->).*?([ \t]*<!-- cui-notices:end -->)",
                     lambda m: m[1] + nl + block.replace("\n", nl) + nl + m[2], page, flags=re.S)
    if n != 1:
        print(f"build_sam_page: {path} should have one cui-notices block, found {n}", file=sys.stderr)
        sys.exit(1)
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(new)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--page", choices=PAGES, default="fedramp", help="which page to build")
    ap.add_argument("--data", required=True, type=Path, help="the tracker's data.json or cui.json")
    ap.add_argument("--nav-source", type=Path, help="page whose navigation is copied (the homepage)")
    ap.add_argument("--out", required=True, type=Path, help="output folder")
    ap.add_argument("--embed", type=Path, help="with --page cui: page whose cui-notices block gets the current figures")
    args = ap.parse_args()
    template, need = PAGES[args.page]

    new = json.loads(args.data.read_text(encoding="utf-8"))
    pub = args.out / "data.json"
    old = json.loads(pub.read_text(encoding="utf-8")) if pub.exists() else None
    problem = check(new, old, need)
    if problem:
        print(f"build_sam_page: refusing the new data: {problem}", file=sys.stderr)
        sys.exit(1)

    if args.embed:
        embed(args.embed, cui_block(new))
    page = (HERE / template).read_text(encoding="utf-8")
    for k, v in {"%%SITE%%": bp.SITE, "%%GENERATED%%": new.get("generated", ""),
                 "%%BASECSS%%": bp.CSS, "%%SAMCSS%%": (HERE / "sam.css").read_text(encoding="utf-8"),
                 "%%NAV%%": bp.render_nav(bp.read_nav(args.nav_source)), "%%NAVJS%%": bp.NAV_JS}.items():
        page = page.replace(k, v)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.data.resolve() != pub.resolve():
        shutil.copyfile(args.data, pub)
    (args.out / "index.html").write_text(page, encoding="utf-8")
    print(f"build_sam_page: {len(new['rows'])} notices, generated {new.get('generated')} -> {args.out}")


if __name__ == "__main__":
    main()
