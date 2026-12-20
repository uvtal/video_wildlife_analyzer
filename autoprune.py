"""Every few hours: delete clips the full run has finished and judged empty (same rules as `wildlife.py prune`).
Stops after one final prune once the full run is no longer active. Log: output\\autoprune.log"""
import csv, subprocess, sys, time
from pathlib import Path
import wildlife as w

OUT, EVERY, RECENT = Path("output"), 3 * 3600, 300


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def recent_clips_with_animal():
    done = (OUT / "done_videos.txt").read_text(encoding="utf-8").splitlines()
    last = set(done[-RECENT:])
    if len(done) < RECENT:
        return None                                   # not enough data for the sanity check yet
    animal = {r["video"] for r in w.load_rows(OUT) if r["animal"] == "True" and r["video"] in last}
    return len(animal)


log(f"autoprune started (every {EVERY // 3600} h)")
while True:
    active = w.run_active()
    n = recent_clips_with_animal()
    if n == 0:
        log(f"SKIPPED: none of the last {RECENT} finished clips had an animal - not deleting, please check the run")
    else:
        r = subprocess.run([sys.executable, "wildlife.py", "prune", "--out", "output", "--delete", "--yes"],
                           capture_output=True, text=True)
        log((r.stdout.strip().splitlines() or ["(no output)"])[0] + (" | " + r.stderr.strip()[-200:] if r.returncode else ""))
    if not active:
        log("full run is no longer active; final prune done. autoprune stopping.")
        break
    time.sleep(EVERY)
