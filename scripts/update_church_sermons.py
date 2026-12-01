#!/usr/local/bin/python3
"""
update_church_sermons.py — Refresh the "Recent Sermons" list on sovgracekc.org.

Pulls the most recent Providence Community Church sermons from Supabase, writes
them to the church site's data file (src/data/recent-sermons.json), and — only if
something actually changed — rebuilds and deploys the static Astro site to
Cloudflare Pages. Idempotent: a run with no new sermons deploys nothing.

Each listed sermon also gets a plain-paragraph transcript (no Sermon Steward
analysis headings) for the collapsed "Read the transcript" block on /sermons/.
Unit content is preferred because it already has readable paragraph breaks.
If units are missing, we fall back to raw_transcript with [Preached on]/[Title:]
headers stripped. The Father's Joy (2026-09-13) has an empty raw_transcript but
does have units, so it is covered by the preferred path.

Runs weekly via launchd (org.sovgracekc.churchsermons, Mondays ~noon), but is
safe to run by hand any time:  /usr/local/bin/python3 update_church_sermons.py

Flags:
  --dry-run     Compare and print what would change; write and deploy nothing.
  --no-deploy   Write recent-sermons.json if it changed; do not build or deploy.
  --site-dir P  Use this site root instead of the Studio default (for local
                writes). Never pointed at a tree you don't mean to deploy.
"""
import os
import re
import sys
import json
import subprocess
import datetime
import pathlib

from dotenv import load_dotenv

PIPELINE_DIR = pathlib.Path(__file__).resolve().parent
# Studio tree (has public/members/). Override with --site-dir or SITE_DIR.
_DEFAULT_SITE_DIR = pathlib.Path.home() / "shepherds-guild" / "imac-jobs" / "sovgracekc-site"
COUNT = 6                                   # how many "Recent Sermons" to show
CDN_MATCH = "providence-community-church"   # identifies Providence sermons
PAGE_BASE = "https://sermonsteward.com/ProvidenceLenexa/sermons/"
DEPLOY_ENV = dict(os.environ, PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")  # node/npx live in /opt/homebrew/bin on the Studio
# Bracket-only source headers sometimes prepended to raw_transcript.
_RAW_HEADER_LINE = re.compile(r"^\[(?:Preached on|Title:)[^\]]*\]\s*$", re.I)


def parse_args(argv):
    dry_run = False
    no_deploy = False
    site_dir = pathlib.Path(os.environ.get("SITE_DIR") or _DEFAULT_SITE_DIR)
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--dry-run":
            dry_run = True
        elif a == "--no-deploy":
            no_deploy = True
        elif a == "--site-dir":
            i += 1
            if i >= len(argv):
                sys.exit("ERROR: --site-dir requires a path")
            site_dir = pathlib.Path(argv[i]).expanduser().resolve()
        elif a.startswith("--site-dir="):
            site_dir = pathlib.Path(a.split("=", 1)[1]).expanduser().resolve()
        else:
            rest.append(a)
        i += 1
    if rest:
        sys.exit(f"ERROR: unknown argument(s): {' '.join(rest)}")
    return dry_run, no_deploy, site_dir


DRY_RUN, NO_DEPLOY, SITE_DIR = parse_args(sys.argv[1:])
DATA_FILE = SITE_DIR / "src" / "data" / "recent-sermons.json"


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def paragraphs_from_units(rows):
    """Plain paragraphs from unit content only — never unit summaries/headings."""
    paras = []
    for u in rows:
        text = (u.get("content") or "").strip()
        if not text:
            continue
        for part in re.split(r"\n\s*\n", text):
            part = part.strip()
            if part:
                paras.append(part)
    return paras


def paragraphs_from_raw(raw_transcript):
    """Fallback when a sermon has no units. Strips source metadata lines."""
    raw = (raw_transcript or "").strip()
    if not raw:
        return []
    lines = raw.splitlines()
    i = 0
    while i < len(lines) and (not lines[i].strip() or _RAW_HEADER_LINE.match(lines[i].strip())):
        i += 1
    raw = "\n".join(lines[i:]).strip()
    if not raw:
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
    return paras


def fetch_unit_paragraphs(sb, sermon_ids):
    """Map sermon_id -> paragraphs, preserving unit_index order."""
    if not sermon_ids:
        return {}
    res = (sb.table("units")
             .select("sermon_id,unit_index,content")
             .in_("sermon_id", sermon_ids)
             .order("unit_index")
             .execute())
    by_id = {}
    for u in (res.data or []):
        by_id.setdefault(u.get("sermon_id"), []).append(u)
    # rows for one sermon may not be grouped in order if the API interleaves;
    # sort each group by unit_index to be safe.
    out = {}
    for sid, rows in by_id.items():
        rows.sort(key=lambda r: r.get("unit_index") if r.get("unit_index") is not None else 0)
        paras = paragraphs_from_units(rows)
        if paras:
            out[sid] = paras
    return out


def fetch_recent():
    from supabase import create_client
    load_dotenv(dotenv_path=PIPELINE_DIR / ".env", override=True)
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        log("ERROR: SUPABASE_URL / SUPABASE_KEY missing in env")
        sys.exit(1)
    sb = create_client(url, key)
    res = (sb.table("sermons")
             .select("title,date,primary_text,main_thesis,slug,hosted_audio_url,id,raw_transcript")
             .ilike("hosted_audio_url", f"%{CDN_MATCH}%")
             .order("date", desc=True)
             .limit(40)
             .execute())
    rows = res.data or []
    # Deterministic order (date desc, then id asc) so same-date duplicate rows
    # never thrash the output between runs.
    rows.sort(key=lambda r: str(r.get("id") or ""))
    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)

    seen, picked = set(), []
    for r in rows:
        slug = (r.get("slug") or "").strip()
        audio = (r.get("hosted_audio_url") or "").strip()
        thesis = (r.get("main_thesis") or "").strip()
        passage = (r.get("primary_text") or "").strip()
        title = (r.get("title") or "").strip()
        d = r.get("date")
        if not (slug and audio and thesis and title and d):
            continue
        if slug in seen:
            continue
        seen.add(slug)
        try:
            dt = datetime.date.fromisoformat(str(d))
            date_str = f"{dt.strftime('%B')} {dt.day}, {dt.year}"  # "August 2, 2026"
        except Exception:
            date_str = str(d)
        picked.append({
            "id": r.get("id"),
            "title": title,
            "date": date_str,
            "passage": passage,
            "audio": audio,
            "page": PAGE_BASE + slug,
            "thesis": thesis,
            "raw_transcript": r.get("raw_transcript"),
        })
        if len(picked) >= COUNT:
            break

    unit_map = fetch_unit_paragraphs(sb, [p["id"] for p in picked if p.get("id")])
    out = []
    for p in picked:
        paras = unit_map.get(p["id"]) or paragraphs_from_raw(p.get("raw_transcript"))
        item = {
            "title": p["title"],
            "date": p["date"],
            "passage": p["passage"],
            "audio": p["audio"],
            "page": p["page"],
            "thesis": p["thesis"],
        }
        if paras:
            item["transcript"] = paras
        else:
            log(f"WARNING: no transcript for '{p['title']}' ({p['date']}); listing it without one.")
        out.append(item)
    return out


def regenerate_members_wiki():
    """Regenerate the git-ignored members wiki into public/members/ before building,
    so a deploy can never ship without it (the gated /members/ pages would 404).
    Best-effort: if it fails (e.g. the Obsidian vault isn't here), we keep any
    existing public/members/ and let the members-wiki-guard in astro.config.mjs
    block the build if the wiki is genuinely missing."""
    gen = PIPELINE_DIR / "generate_members_wiki.py"
    try:
        subprocess.run([sys.executable, str(gen)], cwd=SITE_DIR, env=DEPLOY_ENV, check=True)
        log("Regenerated members wiki (public/members/).")
    except Exception as e:
        log(f"WARNING: could not regenerate members wiki ({e}); "
            "relying on existing public/members/ + the build guard.")


def deploy():
    regenerate_members_wiki()
    subprocess.run(["npm", "run", "build"], cwd=SITE_DIR, env=DEPLOY_ENV, check=True)
    # npx wrangler from the site folder, using the Studio's existing `wrangler login`.
    subprocess.run(["npx", "--yes", "wrangler", "pages", "deploy", "dist",
                    "--project-name=sovgracekc", "--branch=main", "--commit-dirty=true"],
                   cwd=SITE_DIR, env=DEPLOY_ENV, check=True)


def notify(sermons):
    """Best-effort email so Chris knows the site refreshed. Never fails the job."""
    try:
        import requests
        key = os.environ.get("RESEND_API_KEY")
        frm = os.environ.get("RESEND_FROM")
        if not key or not frm:
            return
        top = sermons[0]
        listing = "".join(f"<li>{s['title']} &mdash; {s['date']}</li>" for s in sermons)
        html = (
            "<p>The Providence sermons page was just refreshed automatically.</p>"
            f"<p><b>Newest:</b> {top['title']} &mdash; {top['date']} ({top['passage']})</p>"
            f"<p>Now showing:</p><ul>{listing}</ul>"
            "<p>Live at <a href='https://sovgracekc.org/sermons/'>sovgracekc.org/sermons</a>.</p>"
        )
        requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"from": frm, "to": ["chris@sovgracekc.org"],
                  "subject": f"Sermons page updated — {top['title']}", "html": html},
            timeout=20,
        )
        log("Notification email sent.")
    except Exception as e:
        log(f"(notify skipped: {e})")


def main():
    sermons = fetch_recent()
    if not sermons:
        log("ERROR: no Providence sermons returned; leaving site unchanged.")
        sys.exit(1)

    new_json = json.dumps(sermons, indent=2, ensure_ascii=False) + "\n"
    old_json = DATA_FILE.read_text(encoding="utf-8") if DATA_FILE.exists() else ""

    if new_json == old_json:
        log(f"No change — newest is '{sermons[0]['title']}' ({sermons[0]['date']}). Nothing to deploy.")
        return

    if DRY_RUN:
        old_top = (json.loads(old_json)[0] if old_json.strip() else {})
        log(f"DRY RUN: data WOULD change — newest would be '{sermons[0]['title']}' ({sermons[0]['date']}); "
            f"currently '{old_top.get('title')}' ({old_top.get('date')}). Nothing written or deployed.")
        return

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(new_json, encoding="utf-8")
    n_with = sum(1 for s in sermons if s.get("transcript"))
    log(f"Data updated — newest is '{sermons[0]['title']}' ({sermons[0]['date']}); "
        f"{n_with}/{len(sermons)} have transcripts.")
    if NO_DEPLOY:
        log("--no-deploy: wrote recent-sermons.json only. No build or deploy.")
        return
    log("Building + deploying…")
    try:
        deploy()
    except Exception as e:
        # Put the old data back so the next run sees the change again and retries.
        DATA_FILE.write_text(old_json, encoding="utf-8")
        log(f"ERROR: build/deploy failed ({e}); restored previous recent-sermons.json so the next run retries.")
        sys.exit(1)
    log("Deploy complete.")
    notify(sermons)


if __name__ == "__main__":
    main()
