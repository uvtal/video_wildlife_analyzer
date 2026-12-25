#!/usr/bin/env python3
"""One detection session: scan new clips -> delete empty ones -> tag animal clips -> build a report -> publish it.

Meant to be run daily by Windows Task Scheduler (see schedule_task.bat). Everything it does is resumable and safe to
re-run. The report holds counts only (no file names, frames or paths) and is published to a GitHub Pages repo via the
GitHub contents API; set GITHUB_REPORT_TOKEN (fine-grained token, Contents: read/write on that one repo) to enable it.
Without the token the report is only saved to output/reports/.
"""
import base64, collections, json, os, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path

import wildlife as W

HERE = Path(__file__).resolve().parent
OUT = HERE / "output"
VIDEOS = os.environ.get("WILDLIFE_VIDEOS", r"C:\Program Files\Agent\Media\WebServerRoot\Media\video")
KEY_ENV = os.environ.get("WILDLIFE_KEY_ENV", "GEMINI_API_KEY_PAID")
REPO = os.environ.get("WILDLIFE_REPORT_REPO", "uvtal/wildlife-reports")
THR = 0.6
MAX_SESSIONS = 400


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)


def wl(*args):
    """Run a wildlife.py subcommand; returns its exit code."""
    return subprocess.run([sys.executable, "-u", str(HERE / "wildlife.py"), *args], cwd=HERE).returncode


def split_tag(tag):
    t, _, sp = tag.partition(".")
    return t, sp


def build_report(rows, start, end, errors=()):
    """Counts per clip from the rows added during this session."""
    byv = collections.defaultdict(list)
    for r in rows:
        byv[r["video"]].append(r)
    types = collections.defaultdict(lambda: {"clips": 0, "species": collections.Counter()})
    animal = empty = deleted = 0
    for v, rs in byv.items():
        tags = W.clip_tags(rs, THR)
        if tags:
            animal += 1
            for tag in tags:
                t, sp = split_tag(tag)
                types[t]["clips"] += 1
                if sp:
                    types[t]["species"][sp] += 1
        elif not any(W.is_hit(r, 0.0) for r in rs):               # no animal flag at any confidence
            empty += 1
            if not Path(v).exists():
                deleted += 1
    return dict(start=start, end=end, scanned=len(byv), animal_clips=animal, empty_clips=empty, deleted=deleted,
                types={t: {"clips": d["clips"], "species": dict(d["species"].most_common())} for t, d in
                       sorted(types.items(), key=lambda kv: -kv[1]["clips"])},
                errors=list(errors))


def api(path, token, method="GET", body=None):
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/contents/{path}",
                                 data=None if body is None else json.dumps(body).encode(), method=method,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "User-Agent": "wildlife-session"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def publish(report, token, path="data.json"):
    """Prepend the report to data.json in the Pages repo (creates it if missing)."""
    sha, data = None, {"sessions": []}
    try:
        cur = api(path, token)
        sha = cur["sha"]
        data = json.loads(base64.b64decode(cur["content"]))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    data["sessions"] = ([report] + data.get("sessions", []))[:MAX_SESSIONS]
    body = {"message": f"session {report['start']}",
            "content": base64.b64encode(json.dumps(data, indent=1).encode()).decode()}
    if sha:
        body["sha"] = sha
    api(path, token, "PUT", body)


def main():
    OUT.mkdir(exist_ok=True)
    if W.run_active():
        log("a 'run' is already active - skipping this session")
        return
    start = time.strftime("%Y-%m-%d %H:%M")
    n_before = len(W.load_rows(OUT)) if (OUT / "results.csv").exists() else 0
    errors = []
    log("scanning new clips")
    rc = wl("run", "--videos", VIDEOS, "--subfolders", "--out", "output", "--key-env", KEY_ENV, "--rpm", "30", "--yes")
    if rc:
        errors.append(f"scan exited with code {rc}")
    log("deleting clips with no animal")
    if wl("prune", "--out", "output", "--delete", "--yes"):
        errors.append("prune failed")
    log("tagging animal clips")
    if wl("tag", "--out", "output", "--apply"):
        errors.append("tag failed")
    rows = W.load_rows(OUT)[n_before:]
    report = build_report(rows, start, time.strftime("%Y-%m-%d %H:%M"), errors)
    rdir = OUT / "reports"
    rdir.mkdir(exist_ok=True)
    (rdir / (time.strftime("%Y-%m-%d_%H%M") + ".json")).write_text(json.dumps(report, indent=1), encoding="utf-8")
    log(f"report: {report['scanned']} clips scanned, {report['animal_clips']} with animals, {report['deleted']} deleted")
    token = os.environ.get("GITHUB_REPORT_TOKEN")
    if not token:
        log("GITHUB_REPORT_TOKEN not set - report saved locally only")
        return
    try:
        publish(report, token)
        log(f"published to https://{REPO.split('/')[0]}.github.io/{REPO.split('/')[1]}/")
    except Exception as e:
        log(f"publish failed: {type(e).__name__}: {e}")                      # never print the token


if __name__ == "__main__":
    main()
