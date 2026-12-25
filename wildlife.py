#!/usr/bin/env python
"""Garden-camera wildlife finder.

Frames are extracted LOCALLY with ffmpeg; only small JPEG frames are sent to the
Gemini API. Original videos are only ever read, never modified or deleted.

Commands:
  dry-run   estimate frames, tokens, cost and time (needs GEMINI_API_KEY for the real token sample)
  test      run on a small labelled test folder and report misses / false alarms
  run       full run over video folders (asks for confirmation)
"""
import collections, argparse, csv, hashlib, json, math, os, random, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

MODEL = "gemini-3.5-flash-lite"          # stable Flash-Lite per the official models page
PRICE_IN, PRICE_OUT = 0.30, 2.50          # USD per 1M tokens, paid Standard tier (official pricing page); free tier = $0
DEFAULT_TIMES = [2, 5, 9]               # earlier frames catch animals near the motion trigger
FFMPEG = os.environ.get("FFMPEG") or (shutil.which("ffmpeg") or r"C:\Program Files\Agent\dlls\x64\ffmpeg.exe")
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov"}
FIELDS = ["video", "timestamp_s", "timestamp", "frame_file", "animal", "confidence", "what", "tokens_in", "tokens_out"]
RES_CHOICES = ["default", "low", "medium", "high"]


class DailyQuota(Exception):
    pass


REQUESTS = 0   # successful API calls in this process (to learn the real daily limit)


# ----------------------------------------------------------------------------- prompt
def build_prompt(include_people: bool) -> str:
    who = "a person" if include_people else None
    people_rule = ("A person counts as a hit." if include_people
                   else "A person does NOT count; answer animal=false if only a person is visible.")
    return (
        "This is one frame from a garden security camera (daytime colour, or night infrared grayscale). "
        "Question: is there a REAL, LIVE animal visible in this frame"
        + (" (or a person)" if who else "")
        + "? Animals that matter: birds, snakes, lizards and other reptiles, amphibians, hedgehogs, foxes, "
        "mice and other mammals. They can be very small (a 5 cm lizard) or camouflaged against soil, so "
        "look carefully at the whole frame. Do NOT count: grass or leaves moved by wind, shadows, light "
        "changes, reflections, rocks, sticks, cables or hoses, water-bowl contents, or any object that "
        "only looks animal-shaped. " + people_rule + " "
        "Reply as JSON: animal (true/false), confidence (0.0-1.0 that your animal answer is right), "
        "what (a few words: when an animal is visible, start with its most specific common species name "
        "if you can identify it with reasonable confidence, e.g. 'red-vented bulbul', 'house sparrow', "
        "'European hedgehog'; otherwise the broader kind, e.g. 'small bird', 'lizard', 'snake'; then where "
        "in the frame. If nothing is visible, say what you saw instead). Never guess a species you cannot see clearly."
    )


# ----------------------------------------------------------------------------- video helpers
def find_videos(paths, recursive=False, subfolders=False):
    out = []
    for p in map(Path, paths):
        if p.is_file():
            out.append(p)
            continue
        roots = [d for d in sorted(p.iterdir()) if d.is_dir()] if subfolders else [p]
        for r in roots:
            it = r.rglob("*") if recursive else r.glob("*")
            out += [f for f in it if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
    now = time.time()
    return sorted(f for f in out if now - f.stat().st_mtime > 120 and f.stat().st_size > 1000)   # skip files still being recorded and 0-byte failed recordings


def duration(video: Path):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def scale_filter(max_side):
    return (f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'")


def fmt_ts(t):
    t = int(t)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def is_gray(jpg: Path, tol=12, limit=0.5):
    """True for the gray decode-artifact frames at the start of these HEVC clips (>50% of pixels ~ mid-gray).
    Measured on 72 real clips: clean frames ~5% mid-gray pixels, broken frames ~98%."""
    from PIL import Image
    with Image.open(jpg) as im:
        px = list(im.convert("RGB").resize((96, 54)).getdata())
    near = sum(1 for r, g, b in px if abs(r - 128) <= tol and abs(g - 128) <= tol and abs(b - 128) <= tol)
    return near / len(px) > limit


def extract(video: Path, outdir: Path, interval, max_side, offset=1.0):
    """One JPEG every `interval` s, resized in the same ffmpeg pass. Returns [(t_seconds, path)]."""
    outdir.mkdir(parents=True, exist_ok=True)
    for old in outdir.glob("_x_*.jpg"):
        old.unlink()
    vf = f"fps=1/{interval},{scale_filter(max_side)}"
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(offset), "-i", str(video), "-an",
                        "-vf", vf, "-q:v", "3", str(outdir / "_x_%05d.jpg")], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ffmpeg failed on {video.name}: {r.stderr.strip()[:200]}")
    frames = []
    for i, f in enumerate(sorted(outdir.glob("_x_*.jpg"))):
        t = offset + i * interval          # the first ~second of these HEVC clips decodes as a gray artifact
        dst = outdir / f"{video.stem}__t{int(t):05d}.jpg"
        if dst.exists():
            dst.unlink()
        f.rename(dst)
        if is_gray(dst):
            dst.unlink()                        # never upload decode-artifact frames
            continue
        frames.append((t, dst))
    return frames


def extract_times(video: Path, outdir: Path, times, max_side):
    """Frames at fixed whole seconds (e.g. 3, 5, 10). One sequential decode of the first seconds (no seeking)."""
    outdir.mkdir(parents=True, exist_ok=True)
    for old in outdir.glob("_x_*.jpg"):
        old.unlink()
    last = int(max(times))
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-t", str(last + 4), "-i", str(video),
                        "-an", "-vf", f"fps=1,{scale_filter(max_side)}", "-q:v", "3", "-start_number", "0",
                        str(outdir / "_x_%05d.jpg")], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ffmpeg failed on {video.name}: {r.stderr.strip()[:200]}")
    avail = {int(f.stem.split("_")[-1]): f for f in outdir.glob("_x_*.jpg")}
    gray_cache, used, chosen = {}, set(), []
    for want in sorted({int(x) for x in times}):
        for t in range(want, want + 4):          # wanted second, else the next clean one (max +3 s)
            if t in avail and t not in used:
                if t not in gray_cache:
                    gray_cache[t] = is_gray(avail[t])
                if not gray_cache[t]:
                    used.add(t)
                    chosen.append(t)
                    break
    frames = []
    for t in chosen:
        dst = outdir / f"{video.stem}__t{t:05d}.jpg"
        if dst.exists():
            dst.unlink()
        avail[t].rename(dst)
        frames.append((t, dst))
    for old in outdir.glob("_x_*.jpg"):
        old.unlink()
    return frames


def get_frames(video, outdir, a):
    if a.times:
        return extract_times(video, outdir, a.times, a.max_side)
    return extract(video, outdir, a.interval, a.max_side, a.offset)


def extract_one(video: Path, t, dst: Path, max_side):
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(t), "-i", str(video), "-an",
                    "-frames:v", "1", "-vf", scale_filter(max_side), "-q:v", "3", str(dst)], capture_output=True)
    return dst.exists()


# ----------------------------------------------------------------------------- Gemini
def make_client(env_name="GEMINI_API_KEY"):
    key = os.environ.get(env_name)
    if not key:
        return None
    from google import genai
    from google.genai import types
    # 60 s per request: a request that hangs (dropped connection) must fail and be retried, not block forever
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=60_000))


class Limiter:
    def __init__(self, rpm):
        self.gap = 60.0 / rpm if rpm else 0.0
        self.next = 0.0

    def wait(self):
        now = time.monotonic()
        if now < self.next:
            time.sleep(self.next - now)
        self.next = max(now, self.next) + self.gap


def classify(client, jpg: Path, prompt, res, limiter):
    """Returns (dict(animal, confidence, what), usage dict). Waits/retries on 429."""
    from google.genai import types, errors
    from pydantic import BaseModel

    class Verdict(BaseModel):
        animal: bool
        confidence: float
        what: str

    cfg = dict(temperature=0, response_mime_type="application/json", response_schema=Verdict)
    if res != "default":
        cfg["media_resolution"] = getattr(types.MediaResolution, f"MEDIA_RESOLUTION_{res.upper()}")
    config = types.GenerateContentConfig(**cfg)
    part = types.Part.from_bytes(data=jpg.read_bytes(), mime_type="image/jpeg")
    for attempt in range(8):
        limiter.wait()
        try:
            resp = client.models.generate_content(model=MODEL, contents=[part, prompt], config=config)
            v = resp.parsed.model_dump() if resp.parsed is not None else json.loads(resp.text)
            u = resp.usage_metadata
            global REQUESTS
            REQUESTS += 1
            usage = dict(inp=u.prompt_token_count or 0,
                         out=(u.candidates_token_count or 0) + (getattr(u, "thoughts_token_count", 0) or 0),
                         thoughts=getattr(u, "thoughts_token_count", 0) or 0)
            return v, usage
        except errors.APIError as e:
            code = getattr(e, "code", None)
            msg = str(e)
            if code == 429:
                if re.search(r"per ?day|daily|PerDay", msg, re.I):
                    raise DailyQuota(msg[:300])
                m = re.search(r"retry in ([\d.]+)s", msg, re.I)
                wait = float(m[1]) + 1 if m else min(5 * 2 ** attempt, 120)
                print(f"  429 rate limit, waiting {wait:.0f}s ...")
                time.sleep(wait)
            elif code in (500, 502, 503, 504):
                time.sleep(min(5 * 2 ** attempt, 60))
            else:
                raise
        except Exception as e:                                  # timeouts / dropped connections: wait and retry
            print(f"  network/API error ({type(e).__name__}), retrying ...")
            time.sleep(min(5 * 2 ** attempt, 60))
    raise RuntimeError("gave up after repeated API errors")


# ----------------------------------------------------------------------------- results store (resumable)
class Results:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rows = {}
        new = not self.path.exists() or self.path.stat().st_size == 0
        if not new:
            with open(self.path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    self.rows[r["frame_file"]] = r
        self.f = open(self.path, "a", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.f, FIELDS)
        if new:
            self.w.writeheader()

    def add(self, row):
        self.w.writerow(row)
        self.f.flush()
        self.rows[row["frame_file"]] = row


def process_video(client, video, frames, res_store, prompt, res, limiter):
    """Classify every frame of one video that isn't already in the CSV."""
    for t, path in frames:
        if path.name in res_store.rows:
            continue
        v, u = classify(client, path, prompt, res, limiter)
        res_store.add(dict(video=str(video), timestamp_s=t, timestamp=fmt_ts(t), frame_file=path.name,
                           animal=bool(v["animal"]), confidence=round(float(v["confidence"]), 3),
                           what=str(v["what"]).replace("\n", " "), tokens_in=u["inp"], tokens_out=u["out"]))


def is_hit(row, thr):
    return str(row["animal"]) in ("True", "true", "1") and float(row["confidence"]) >= thr


# ----------------------------------------------------------------------------- dry-run
def cmd_dry(a):
    vids = find_videos(a.videos, a.recursive, a.subfolders)
    if not vids:
        sys.exit("No videos found.")
    n = len(vids)
    total_gb = sum(v.stat().st_size for v in vids) / 1e9
    step = max(1, n // a.probe)
    probed = vids[::step][: a.probe]
    durs = [d for d in (duration(v) for v in probed) if d]
    avg = sum(durs) / len(durs)
    print(f"\nVideos: {n} ({total_gb:.1f} GB). Probed {len(durs)} of them: average {avg:.1f}s "
          f"(min {min(durs):.0f}s, max {max(durs):.0f}s). Estimated total footage: {avg * n / 3600:.1f} h")
    print("\nFrames if sampled every N seconds:")
    for iv in sorted({1, 3, 6, 10, a.interval}):
        fr = sum(math.floor(d / iv) + 1 for d in durs) / len(durs) * n
        print(f"  every {iv:>2}s -> {fr:>10,.0f} frames" + ("   <- selected" if iv == a.interval else ""))
    frames_total = sum(math.floor(d / a.interval) + 1 for d in durs) / len(durs) * n
    if a.times:
        frames_total = sum(sum(1 for t in a.times if t < d) for d in durs) / len(durs) * n
        print(f"\nFixed times {a.times}: {frames_total:,.0f} frames total ({frames_total / n:.2f} per clip)")

    client = make_client(a.key_env)
    if client is None:
        print(f"\n{a.key_env} is not set, so the REAL token usage cannot be measured. "
              "Set it and re-run dry-run.")
        return
    print(f"\nSampling {a.sample} frames and calling {MODEL} (max side {a.max_side}px, media_resolution={a.res}) ...")
    prompt = build_prompt(not a.no_people)
    limiter = Limiter(a.rpm)
    rnd = random.Random(1)
    toks_in, toks_out, got = [], [], 0
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(a.sample):
            v = rnd.choice(probed)
            d = duration(v) or 1
            dst = Path(tmp) / f"s{i}.jpg"
            if not extract_one(v, rnd.uniform(0, max(d - 1, 0)), dst, a.max_side):
                continue
            try:
                verdict, u = classify(client, dst, prompt, a.res, limiter)
            except DailyQuota as e:
                print("Daily quota reached during the sample:", e)
                break
            toks_in.append(u["inp"]); toks_out.append(u["out"]); got += 1
            print(f"  sample {got}: in={u['inp']} out={u['out']} (thinking={u['thoughts']}) animal={verdict['animal']} {verdict['what'][:50]}")
    if not got:
        sys.exit("No successful samples.")
    ai, ao = sum(toks_in) / got, sum(toks_out) / got
    ti, to = ai * frames_total, ao * frames_total
    cost = ti * PRICE_IN / 1e6 + to * PRICE_OUT / 1e6
    print(f"\nMeasured average per frame: {ai:.0f} input tokens, {ao:.0f} output tokens (from usage_metadata)")
    print(f"Estimated total ({"times " + str(a.times) if a.times else "interval " + str(a.interval) + "s"}): {frames_total:,.0f} frames, {ti / 1e6:.1f}M input + {to / 1e6:.1f}M output tokens")
    print(f"  Free tier cost: $0 (but free-tier limits apply, and free-tier content may be used by Google to improve products)")
    print(f"  Paid tier cost: ${cost:,.2f}   (in ${PRICE_IN}/M, out ${PRICE_OUT}/M - official Standard pricing)")
    mins = frames_total / a.rpm
    print(f"  Time at {a.rpm} requests/min: {mins / 60:.1f} h ({mins / 60 / 24:.1f} days nonstop)")
    if a.rpd:
        print(f"  At {a.rpd} requests/day: {frames_total / a.rpd:.1f} days")
    print("\nYour real limits: https://aistudio.google.com/rate-limit  (pass them as --rpm / --rpd)")


# ----------------------------------------------------------------------------- run
def cmd_run(a):
    client = make_client(a.key_env)
    if client is None:
        sys.exit(f"{a.key_env} is not set.")
    vids = find_videos(a.videos, a.recursive, a.subfolders)
    out = Path(a.out)
    done_file = out / "done_videos.txt"
    done = set(done_file.read_text(encoding="utf-8").splitlines()) if done_file.exists() else set()
    todo = [v for v in vids if str(v) not in done]
    if a.shuffle:
        random.Random(1).shuffle(todo)
    if a.max_videos:
        todo = todo[: a.max_videos]
    print(f"{len(vids)} videos found, {len(vids) - len(todo) if not a.max_videos else len(done)} already done, {len(todo)} to process.")
    if not todo:
        return
    if not a.yes:
        if input(f"Run the full job on {len(todo)} videos? Type 'yes' to continue: ").strip().lower() != "yes":
            sys.exit("Cancelled.")
    store = Results(out / "results.csv")
    hits_dir, tmp_root = out / "hits", out / "_frames"
    hits_dir.mkdir(parents=True, exist_ok=True)
    prompt, limiter = build_prompt(not a.no_people), Limiter(a.rpm)
    n_hits = 0
    try:
        for i, v in enumerate(todo, 1):
            fdir = tmp_root / v.stem
            frames = get_frames(v, fdir, a)
            process_video(client, v, frames, store, prompt, a.res, limiter)
            for t, p in frames:
                row = store.rows[p.name]
                if is_hit(row, a.threshold):
                    shutil.copy2(p, hits_dir / p.name)
                    n_hits += 1
                if not (str(row["animal"]) in ("True", "true", "1")) and not a.keep_frames:
                    p.unlink(missing_ok=True)       # keep only frames the model flagged (allows re-thresholding)
            with open(done_file, "a", encoding="utf-8") as f:
                f.write(str(v) + "\n")
            print(f"[{i}/{len(todo)}] {v.name}: {len(frames)} frames, hits so far {n_hits}")
    except DailyQuota as e:
        print(f"\nDaily quota reached after {REQUESTS} successful requests in this run. Progress is saved - re-run the same command after the quota resets (midnight Pacific time) to resume.\n", e)
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved - re-run the same command to resume.")


# ----------------------------------------------------------------------------- prune / review
def load_rows(out):
    with open(Path(out) / "results.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def classify_clips(rows, min_frames, done=None):
    """Split analysed clips into: with an animal (kept), deletable (no animal in ANY frame, enough frames),
    too little evidence (kept), and already gone. Shared by prune and review so they always agree."""
    byv = {}
    for r in rows:
        byv.setdefault(r["video"], []).append(r)
    animal, cand, few, gone = [], [], [], []
    for v in sorted(byv):
        rs, p = byv[v], Path(v)
        if not p.exists():
            gone.append(p)
        elif any(r["animal"] == "True" for r in rs):          # ANY animal flag, any confidence -> keep
            animal.append((p, rs))
        elif done is not None and v not in done:              # a run may still be classifying this clip -> keep
            few.append(p)
        elif len(rs) < min_frames:                            # too little evidence -> keep
            few.append(p)
        elif p.suffix.lower() in VIDEO_EXTS:
            cand.append((p, rs))
    return animal, cand, few, gone


def cmd_prune(a):
    """List (default) or delete videos that were fully analysed and showed NO animal in any frame."""
    out = Path(a.out)
    df = out / "done_videos.txt"
    done = set(df.read_text(encoding="utf-8").splitlines()) if df.exists() else set()
    animal, cand_rows, few, gone = classify_clips(load_rows(out), a.min_frames, done)   # only fully finished clips can be deleted
    cand = [p for p, _ in cand_rows]
    size = sum(p.stat().st_size for p in cand)
    print(f"{len(animal) + len(cand) + len(few) + len(gone)} analysed clips: {len(cand)} with no animal in any frame "
          f"({size / 1e9:.2f} GB) | kept: {len(animal)} with an animal, {len(few)} with fewer than {a.min_frames} "
          f"classified frames | {len(gone)} already gone")
    if not a.delete:
        print("Preview only. Nothing deleted. Add --delete to remove these files.")
        return
    if not a.yes and input(f"Permanently delete {len(cand)} video files? Type 'delete' to confirm: ").strip() != "delete":
        sys.exit("Cancelled.")
    with open(out / "deleted.log", "a", encoding="utf-8") as log:
        for p in cand:
            p.unlink()
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{p}\n")
    print(f"Deleted {len(cand)} files ({size / 1e9:.2f} GB). Listed in {out / 'deleted.log'}")


def _safe(text, n):
    return re.sub(r"[^\w\-. ]", "_", text)[:n].strip(" ._") or "x"


def make_shortcuts(pairs, tmp_dir: Path):
    """pairs: [(lnk_path, target_path)]. One PowerShell process creates them all (WScript.Shell, no extra libs)."""
    q = lambda x: "'" + str(x).replace("'", "''") + "'"
    lines = ["$w = New-Object -ComObject WScript.Shell"]
    for lnk, target in pairs:
        lines.append(f"$s = $w.CreateShortcut({q(lnk)}); $s.TargetPath = {q(target)}; $s.Save()")
    ps1 = tmp_dir / "_mk_shortcuts.ps1"
    ps1.write_text("\n".join(lines), encoding="utf-8-sig")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
                       capture_output=True, text=True)
    ps1.unlink(missing_ok=True)
    if r.returncode != 0:
        sys.exit(f"Creating shortcuts failed: {r.stderr.strip()[:300]}")


def cmd_review(a):
    """Folders of shortcuts to eyeball results: every clip with an animal, plus a random sample of 'empty' clips."""
    out = Path(a.out)
    animal, cand, few, gone = classify_clips(load_rows(out), a.min_frames)
    sample = random.Random(a.seed).sample(cand, min(a.sample, len(cand)))
    rev = out / "review"
    shutil.rmtree(rev, ignore_errors=True)               # only ever contains shortcuts, never videos
    (rev / "animal").mkdir(parents=True)
    (rev / "no_animal_sample").mkdir()
    pairs = []
    for p, rs in animal:
        first = min((r for r in rs if r["animal"] == "True"), key=lambda r: float(r["timestamp_s"]))
        name = f"{p.parent.name}__{p.stem}__t{int(float(first['timestamp_s'])):03d}__{_safe(first['what'], 30)}.lnk"
        pairs.append((rev / "animal" / name, p))
    for p, rs in sample:
        pairs.append((rev / "no_animal_sample" / f"{p.parent.name}__{p.stem}.lnk", p))
    if pairs:
        make_shortcuts(pairs, rev)
    print(f"{len(animal)} animal clips -> {rev / 'animal'}")
    print(f"{len(sample)} of {len(cand)} no-animal clips (random sample, seed {a.seed}) -> {rev / 'no_animal_sample'}")
    print("Filename 't007' = second of the first animal frame (scrub to about there). Nothing was deleted.")


# ----------------------------------------------------------------------------- tag (rename clips with animals)
BIRD_RE = re.compile(r"\b(bird|dove|pigeon|bulbul|sparrow|hoopoe|owl|crow|finch|robin|starling|swallow|chicken|hen|duck|"
                     r"parrot|myna|thrush|warbler|wagtail|sunbird|weaver|francolin|guineafowl|hornbill|heron|kingfisher|jay|magpie|tit|blackbird|"
                     r"quail|raven|eagle|falcon|hawk|kite|swift|bunting|lark|oriole|babbler|dove)s?\b")
LIZARD_RE = re.compile(r"\b(lizard|gecko|skink|chameleon|agama|anole)s?\b")
PERSON_RE = re.compile(r"\b(person|people|man|woman|human|child|boy|girl|gardener)\b")
TAG_ORDER = ["bird", "lizard", "person", "animal"]


def tag_for(what: str) -> str:
    w = what.lower()
    if BIRD_RE.search(w):
        return "bird"
    if LIZARD_RE.search(w):
        return "lizard"
    if PERSON_RE.search(w):
        return "person"
    return "animal"


_NAME_STOP = {"in", "on", "at", "near", "by", "with", "under", "behind", "above", "beside", "next", "from", "of", "and",
              "perched", "flying", "standing", "sitting", "walking", "resting", "moving", "visible", "partially", "partly"}
_NAME_SKIP = {"a", "an", "the", "one", "two", "three", "some", "small", "large", "big", "tiny", "little", "dark", "light"}
_GENERIC = {"bird", "birds", "lizard", "lizards", "animal", "animals", "mammal", "reptile", "creature", "object", "shape",
            "something", "thing", "person", "people", "man", "woman", "human", "child", "boy", "girl", "figure"}


_NOISE = {"bath", "dish", "part", "flight", "container", "water", "eye", "off", "foreground", "black", "back", "edge", "top", "ground", "leg", "persons", "feeder", "cage", "food", "trap", "tail", "paw", "lens", "branch", "branche", "right", "left", "side", "wing", "head",
          "ground", "tree", "bowl", "bush", "wall", "fence", "grass", "plant", "pot", "leaf", "frame", "image", "camera",
          "insect", "fly", "flie", "bug", "moth", "spider", "butterfly", "bee", "ant", "dust", "reflection", "shadow"}


def species_for(what: str):
    """Species word from the model's 'what' text ('red-vented bulbul on branch' -> 'bulbul'), or None if only generic."""
    words = []
    for raw in what.lower().replace("-", " ").split():
        w = re.sub(r"[^a-z]", "", raw)
        if not w:
            continue
        if w in _NAME_STOP:
            break
        if w not in _NAME_SKIP or words:
            words.append(w)
        if raw[-1] in ",;:.)":
            break
    if not words:
        return None
    last = words[-1]
    if len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
        last = last[:-1]                                  # bats -> bat
    if last in _GENERIC or last in _NOISE or last.endswith("ing") or len(last) < 3:
        return None
    return last


def clip_tags(rs, thr):
    """Tags like 'bird.jay' (type + species) or just 'bird'. Species = most common named one across the clip's hit frames."""
    per = collections.defaultdict(collections.Counter)
    for r in rs:
        if is_hit(r, thr):
            per[tag_for(r["what"])][species_for(r["what"])] += 1
    if len(per) > 1:
        per.pop("animal", None)
    out = []
    for t in TAG_ORDER:
        if t in per:
            named = [(n, s) for s, n in per[t].items() if s]
            if t != "person" and named:
                out.append(f"{t}.{max(named)[1]}")
            else:
                out.append(t)
    return out


def run_active():
    """True if a 'wildlife.py run' process (other than this one) is alive."""
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'wildlife\\.py.* run( |$)' "
                        f"-and $_.ProcessId -ne {os.getpid()} }} | Measure-Object | Select-Object -ExpandProperty Count"],
                       capture_output=True, text=True)
    return r.stdout.strip() not in ("", "0")


def rewrite_paths(out: Path, mapping):
    """Point results.csv and done_videos.txt at the renamed files (so resume/review/prune keep working)."""
    rows = load_rows(out)
    tmp = out / "results.csv.tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        for r in rows:
            r["video"] = mapping.get(r["video"], r["video"])
            w.writerow({k: r[k] for k in FIELDS})
    os.replace(tmp, out / "results.csv")
    df = out / "done_videos.txt"
    if df.exists():
        lines = df.read_text(encoding="utf-8").splitlines()
        df.write_text("\n".join(mapping.get(x, x) for x in lines) + "\n", encoding="utf-8")


def cmd_tag(a):
    """Add .bird / .lizard / .person / .animal before the extension of clips with a detected animal. Preview by default."""
    out = Path(a.out)
    log = out / "renames.csv"
    if a.undo:
        if run_active():
            sys.exit("A 'run' is still active. Wait for it to finish (or stop it) before renaming files.")
        pairs = [(r["old"], r["new"]) for r in csv.DictReader(open(log, newline="", encoding="utf-8"))] if log.exists() else []
        todo = [(o, n) for o, n in pairs if Path(n).exists() and not Path(o).exists()]
        print(f"Undo: {len(todo)} of {len(pairs)} logged renames can be reverted.")
        if not a.apply:
            print("Preview only. Add --apply to revert.")
            return
        done = {}
        for o, n in todo:
            os.rename(n, o)
            done[n] = o
        rewrite_paths(out, done)
        print(f"Reverted {len(done)} files.")
        return
    animal, _, _, _ = classify_clips(load_rows(out), a.min_frames)
    now, plan, skipped = time.time(), [], collections.Counter()
    for p, rs in animal:
        tags = clip_tags(rs, a.threshold)
        if not tags:
            skipped["below threshold"] += 1
            continue
        parts = p.name.split(".")                        # e.g. ['3_2026-..._291', 'cat', 'mkv']
        if set(parts[1:-1]) & set(TAG_ORDER):
            skipped["already tagged"] += 1
            continue
        if now - p.stat().st_mtime < 120:
            skipped["still being written"] += 1
            continue
        new = p.with_name(".".join(parts[:-1] + tags + [parts[-1]]))
        if new.exists():
            skipped["target exists"] += 1
            continue
        plan.append((p, new, tags))
    if a.limit:
        plan = plan[: a.limit]
    kinds = collections.Counter(".".join(t) for _, _, t in plan)
    print(f"{len(plan)} clips to rename {dict(kinds)} | skipped: {dict(skipped)}")
    for p, n, _ in plan[:8]:
        print(f"  {p.name}  ->  {n.name}")
    if not a.apply:
        print("Preview only. Nothing renamed. Add --apply (optionally --limit 1 to test on a single clip).")
        return
    if run_active():
        sys.exit("A 'run' is still active. Wait for it to finish (or stop it) before renaming files.")
    mapping, new_log = {}, not log.exists()
    with open(log, "a", newline="", encoding="utf-8") as lf:
        w = csv.writer(lf)
        if new_log:
            w.writerow(["old", "new", "time"])
        for p, n, _ in plan:
            try:
                os.rename(p, n)
            except OSError as e:
                print(f"  could not rename {p.name}: {e}")
                continue
            mapping[str(p)] = str(n)
            w.writerow([p, n, time.strftime("%Y-%m-%d %H:%M:%S")])
    rewrite_paths(out, mapping)
    print(f"Renamed {len(mapping)} files. Log: {log}  (undo with: tag --out {a.out} --undo --apply). Re-run 'review' to refresh shortcuts.")


# ----------------------------------------------------------------------------- test
def parse_time(s):
    s = s.strip()
    if ":" in s:
        p = [float(x) for x in s.split(":")]
        return sum(x * 60 ** i for i, x in enumerate(reversed(p)))
    return float(s)


def cmd_test(a):
    client = make_client(a.key_env)
    if client is None:
        sys.exit(f"{a.key_env} is not set.")
    root = Path(a.folder)
    labels = {}
    lf = root / "labels.csv"
    if lf.exists():
        with open(lf, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                s = parse_time(r["start"]); e = parse_time(r["end"]) if r.get("end", "").strip() else s
                labels.setdefault(r["video"].strip(), []).append((s, e))
    prompt = a.prompt_file and Path(a.prompt_file).read_text(encoding="utf-8") or build_prompt(False)
    tag = f"ms{a.max_side}_{a.res}_" + (("t" + "-".join(map(str, a.times))) if a.times else f"i{a.interval}_o{a.offset}") + "_{hashlib.md5(prompt.encode()).hexdigest()[:6]}"
    work = root / "_results" / tag
    store = Results(work / "results.csv")
    limiter = Limiter(a.rpm)
    vids = [v for v in sorted(root.rglob("*")) if v.suffix.lower() in VIDEO_EXTS and "_results" not in v.parts
            and v.parent.name.lower() not in {x.lower() for x in a.skip}]
    truth = {}                                   # frame_file -> True/False/None(unknown)
    kind = {}
    for v in vids:
        k = "animal" if v.parent.name.lower() == "animal" else "empty"   # every other folder (empty/, flies/, ...) = no animal expected
        kind[v.name] = k
        frames = get_frames(v, work / "frames" / v.stem, a)
        try:
            process_video(client, v, frames, store, prompt, a.res, limiter)
        except DailyQuota as e:
            sys.exit(f"Daily quota reached: {e}")
        for idx, (t, p) in enumerate(frames):
            if k == "empty":
                truth[p.name] = False
            elif v.name in labels:
                pad = a.interval / 2 + 0.5
                truth[p.name] = any(s - pad <= t <= e + pad for s, e in labels[v.name])
            else:
                truth[p.name] = None if k == "animal" else False   # unlabeled animal/ clips: frame-level truth unknown (see per-clip hit list)
        print(f"  {v.name}: {len(frames)} frames done")

    print(f"\n=== Test results  [{tag}]  prompt: {'custom' if a.prompt_file else 'default (people ignored)'} ===")
    print(f"{len(store.rows)} frames classified. Frame-level truth comes from empty/ videos and labels.csv.")
    print(f"{'thr':>5} {'TP':>4} {'FN(missed)':>11} {'FP(false)':>10} {'TN':>5}   animal videos found   empty videos with false alarm")
    for thr in (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
        tp = fn = fp = tn = 0
        found, fa = set(), set()
        for r in store.rows.values():
            t = truth.get(r["frame_file"]); h = is_hit(r, thr)
            vname = Path(r["video"]).name
            if h and kind.get(vname) == "animal":
                found.add(vname)
            if h and kind.get(vname) == "empty":
                fa.add(vname)
            if t is None:
                continue
            tp += t and h; fn += t and not h; fp += (not t) and h; tn += (not t) and not h
        na = sum(1 for k in kind.values() if k == "animal"); ne = sum(1 for k in kind.values() if k == "empty")
        print(f"{thr:>5} {tp:>4} {fn:>11} {fp:>10} {tn:>5}   {len(found)}/{na}                  {len(fa)}/{ne}")
    thr = a.threshold
    print(f"\nFlagged timestamps in animal/ clips at threshold {thr}:")
    for v in vids:
        if kind[v.name] == "animal":
            hs = [r for r in store.rows.values() if Path(r["video"]).name == v.name and is_hit(r, thr)]
            print(f"  {v.name}: " + (", ".join(f"{fmt_ts(float(r['timestamp_s']))[3:]} {r['what'][:35]}" for r in hs) or "NOTHING FLAGGED"))
    print(f"\nDetails at threshold {thr}:")
    for r in store.rows.values():
        t = truth.get(r["frame_file"]); h = is_hit(r, thr)
        if t is True and not h:
            print(f"  MISSED      {r['frame_file']}  (model: animal={r['animal']} conf={r['confidence']} '{r['what']}')")
        if t is False and h:
            print(f"  FALSE ALARM {r['frame_file']}  (model: conf={r['confidence']} '{r['what']}')")
    print(f"\nFrames and CSV: {work}")


# ----------------------------------------------------------------------------- CLI
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--interval", type=float, default=None, help="take a frame every N seconds instead of the fixed --times")
        p.add_argument("--times", type=int, nargs="+", help=f"frames at these whole seconds (default {DEFAULT_TIMES}); a gray decode-artifact frame is replaced by the next clean second")
        p.add_argument("--key-env", default="GEMINI_API_KEY", help="name of the environment variable holding the API key (use a second one for a paid key)")
        p.add_argument("--offset", type=float, default=1.0, help="seconds to skip at the start of each clip (default 1; frame 0 is often a decode artifact)")
        p.add_argument("--max-side", type=int, default=1280, help="longest side in px of extracted frames (default 1280)")
        p.add_argument("--res", choices=RES_CHOICES, default="default", help="Gemini media_resolution (token cost per image)")
        p.add_argument("--rpm", type=float, default=10, help="requests per minute to send (set to your real limit)")
        p.add_argument("--threshold", type=float, default=0.6, help="confidence threshold for a hit")
        p.add_argument("--no-people", action="store_true", help="ignore people (default: a person counts as a hit)")

    def sources(p):
        p.add_argument("--videos", nargs="+", required=True, help="video file(s) or folder(s)")
        p.add_argument("--recursive", action="store_true", help="include subfolders of each folder")
        p.add_argument("--subfolders", action="store_true", help="treat each given folder's immediate subfolders as camera folders")

    d = sub.add_parser("dry-run"); sources(d); common(d)
    d.add_argument("--probe", type=int, default=150, help="videos to measure for duration")
    d.add_argument("--sample", type=int, default=20, help="frames to send to measure real tokens")
    d.add_argument("--rpd", type=int, default=0, help="your requests-per-day limit, if known")
    d.set_defaults(fn=cmd_dry)

    r = sub.add_parser("run"); sources(r); common(r)
    r.add_argument("--out", required=True, help="output folder (results.csv, hits/, resume state)")
    r.add_argument("--max-videos", type=int, default=0, help="only process the next N unprocessed videos")
    r.add_argument("--shuffle", action="store_true", help="process videos in random order (use for pilots so every camera is sampled)")
    r.add_argument("--keep-frames", action="store_true", help="keep all extracted frames (uses lots of disk)")
    r.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    r.set_defaults(fn=cmd_run)

    pr = sub.add_parser("prune"); pr.add_argument("--out", required=True)
    pr.add_argument("--min-frames", type=int, default=2, help="keep clips with fewer classified frames than this (default 2)")
    pr.add_argument("--delete", action="store_true", help="actually delete (default: preview only)")
    pr.add_argument("--yes", action="store_true", help="skip the typed confirmation")
    pr.set_defaults(fn=cmd_prune)

    tg = sub.add_parser("tag"); tg.add_argument("--out", required=True)
    tg.add_argument("--threshold", type=float, default=0.6, help="only tag clips with a hit at/above this confidence")
    tg.add_argument("--min-frames", type=int, default=2)
    tg.add_argument("--limit", type=int, default=0, help="rename at most N clips (use 1 to test)")
    tg.add_argument("--apply", action="store_true", help="actually rename (default: preview only)")
    tg.add_argument("--undo", action="store_true", help="revert renames listed in renames.csv (add --apply to do it)")
    tg.set_defaults(fn=cmd_tag)

    rv = sub.add_parser("review"); rv.add_argument("--out", required=True)
    rv.add_argument("--sample", type=int, default=30, help="how many no-animal clips to include (default 30)")
    rv.add_argument("--seed", type=int, default=1, help="change for a different random sample")
    rv.add_argument("--min-frames", type=int, default=2)
    rv.set_defaults(fn=cmd_review)

    t = sub.add_parser("test"); common(t)
    t.add_argument("--folder", required=True, help="test folder with animal/ and empty/ subfolders and optional labels.csv")
    t.add_argument("--prompt-file", help="text file with an alternative prompt")
    t.add_argument("--skip", nargs="*", default=[], help="test subfolders to ignore, e.g. --skip flies")
    t.set_defaults(fn=cmd_test)

    a = ap.parse_args(argv)
    if hasattr(a, "interval"):                 # dry-run / run / test
        if a.times is None and a.interval is None:
            a.times = list(DEFAULT_TIMES)
        if a.interval is None:
            a.interval = 3
    return a


def main():
    a = parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
