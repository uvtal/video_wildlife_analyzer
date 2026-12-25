# video_wildlife_analyzer

Finds real animals (and people) in garden-camera clips (AgentDVR `.mkv`) and deletes the empty ones.
Extracts a few frames per clip with ffmpeg, asks Gemini Flash-Lite "is there a real live animal here?"
(structured JSON, temperature 0), and records the answers in a resumable CSV.

The API key is read **only from an environment variable** (`GEMINI_API_KEY` by default, or `--key-env NAME`). Never put it in a file.

## Commands (`python wildlife.py <command> --help`)
| Command | What it does |
|---|---|
| `dry-run` | Samples a few frames, measures real token use, prints a cost estimate. Needs a key. |
| `run` | Full job: frames at 2, 5, 9 s (`--times`), gray decode-artifact frames skipped; writes `output/results.csv`, `output/hits/`. Resumable. |
| `prune` | Previews (default) or `--delete`s clips with no animal in any frame. Only fully finished clips. |
| `review` | Builds `.lnk` shortcut folders: all animal clips + a random sample of "empty" ones, for spot checks. |
| `tag` | Renames animal clips, e.g. `clip.bird.jay.mkv`, `clip.animal.hedgehog.mkv`, `clip.person.mkv`. Preview by default; `--apply`, `--undo`. |
| `test` | Scores the model on a folder of labelled example clips. |

`autoprune.py` repeats `prune --delete` every 3 h while a run is active.

## Viewer
`python viewer.py --out output` then open http://127.0.0.1:8765. Steps through clips with hits (frames, species, confidence),
opens the video in the default player, copies its path, and permanently deletes video + frames (with a confirm; logged to `output/deleted.log`).
Keys: arrows/A/D move, O open, C copy path, Del delete. Listens on localhost only.

## Setup
Python 3.12, `pip install -r requirements.txt`, ffmpeg available (uses `ffmpeg` on PATH, else AgentDVR's bundled one; override with the `FFMPEG` env var).

## Daily session + public report
`session.py` = scan new clips, delete empty ones, tag animal clips, build a counts-only report and publish it
(GitHub contents API, `GITHUB_REPORT_TOKEN`) to a GitHub Pages repo (`WILDLIFE_REPORT_REPO`, default `uvtal/wildlife-reports`).
`schedule_task.bat` creates the daily 07:00 Windows task. Needs a normal (python.org) Python: the Microsoft Store Python
cannot be started from Task Scheduler.
