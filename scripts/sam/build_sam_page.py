"""Build /fedramp-solicitations/ and /cui-solicitations/ from the SAM.gov tracker's data.

The data comes from khanssen/sam-fedramp-tracker (docs/data.json and docs/cui.json), which refreshes weekly
from SAM.gov's public Contract Opportunities bulk files. This script wraps the page template (page.html, or
cui_page.html with --page cui) in the site's navigation and styles, and checks the data before it replaces
the published copy.

  python scripts/sam/build_sam_page.py --data NEW.json --nav-source index.html --out fedramp-solicitations
  python scripts/sam/build_sam_page.py --page cui --data NEW.json --nav-source index.html --out cui-solicitations

Refuses (exit 1, nothing written) if the new data lacks the fields the page reads, or has far fewer rows
than the published copy: a broken download should not replace a good page.
"""
import argparse
import json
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


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--page", choices=PAGES, default="fedramp", help="which page to build")
    ap.add_argument("--data", required=True, type=Path, help="the tracker's data.json or cui.json")
    ap.add_argument("--nav-source", type=Path, help="page whose navigation is copied (the homepage)")
    ap.add_argument("--out", required=True, type=Path, help="output folder")
    args = ap.parse_args()
    template, need = PAGES[args.page]

    new = json.loads(args.data.read_text(encoding="utf-8"))
    pub = args.out / "data.json"
    old = json.loads(pub.read_text(encoding="utf-8")) if pub.exists() else None
    problem = check(new, old, need)
    if problem:
        print(f"build_sam_page: refusing the new data: {problem}", file=sys.stderr)
        sys.exit(1)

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
