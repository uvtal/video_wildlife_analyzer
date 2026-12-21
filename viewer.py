#!/usr/bin/env python3
"""Local browser viewer for wildlife.py results: step through clips that had an animal/person,
see their hit frames, open the video, or permanently delete video + frames.

    python viewer.py --out output            # then open http://127.0.0.1:8765
Only listens on 127.0.0.1. Reads results.csv fresh on every refresh; never rewrites it (a run may be using it).
"""
import argparse, csv, json, os, re, secrets, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import wildlife as W

DT_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})")
TOKEN = secrets.token_hex(16)
OUT: Path
THR = 0.6


def load_clips():
    hits_dir = OUT / "hits"
    byv = {}
    for r in W.load_rows(OUT):
        byv.setdefault(r["video"], []).append(r)
    clips = []
    for v, rs in byv.items():
        p = Path(v)
        if not p.exists():
            continue
        hs = [r for r in rs if W.is_hit(r, THR) and (hits_dir / r["frame_file"]).exists()]
        if not hs:
            continue
        hs.sort(key=lambda r: float(r["timestamp_s"]))
        m = DT_RE.search(p.name)                                       # recording time from the file name
        dt = f"{m.group(1)} {m.group(2).replace('-', ':')}" if m else ""
        clips.append(dict(
            id=v, dt=dt, name=p.name, folder=p.parent.name, tags=W.clip_tags(rs, THR), size=p.stat().st_size,
            mtime=p.stat().st_mtime,
            frames=[dict(file=r["frame_file"], t=r["timestamp"], conf=float(r["confidence"]), what=r["what"]) for r in hs]))
    clips.sort(key=lambda c: (c["dt"], c["name"]))
    return clips


def delete_clip(video: str):
    """Permanently delete the video and every frame of it (hits/ and leftovers in _frames/). Only paths listed in results.csv."""
    rows = [r for r in W.load_rows(OUT) if r["video"] == video]
    if not rows:
        raise ValueError("unknown clip")
    p, removed = Path(video), []
    if p.exists():
        p.unlink()
        removed.append(str(p))
    names = {r["frame_file"] for r in rows}
    cands = [OUT / "hits" / n for n in names]
    if (OUT / "_frames").exists():                                    # leftovers of flagged frames below the threshold
        cands += [f for n in names for f in (OUT / "_frames").rglob(n)]
    for f in cands:
        if f.is_file():
            f.unlink()
            removed.append(str(f))
    with open(OUT / "deleted.log", "a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\tviewer\t{video}\n")
    return removed


PAGE = r"""<!doctype html><meta charset=utf-8><title>Wildlife viewer</title>
<style>
body{font:15px system-ui,sans-serif;margin:0;background:#16181b;color:#e8e8e8}
header{display:flex;gap:10px;align-items:center;padding:8px 12px;background:#202328;position:sticky;top:0;z-index:2;flex-wrap:wrap}
input,select,button{font:inherit;padding:5px 9px;border-radius:6px;border:1px solid #444;background:#2b2f35;color:#eee}
button{cursor:pointer}button:hover{background:#3a3f47}
button.del{background:#7a2323;border-color:#a33}button.del:hover{background:#a02d2d}
main{padding:12px}
.title{font-size:17px;margin:4px 0}.tag{background:#33507a;border-radius:10px;padding:1px 9px;margin-right:6px;font-size:13px}
.frames{display:flex;flex-wrap:wrap;gap:10px;margin-top:10px}
figure{margin:0;max-width:calc(50% - 6px)}figure img{width:100%;border-radius:6px;display:block;cursor:zoom-in}
figcaption{font-size:13px;color:#bbb;padding:3px 2px}
.big{position:fixed;inset:0;background:#000d;display:none;align-items:center;justify-content:center;z-index:5}.big img{max-width:98vw;max-height:98vh}
.muted{color:#999}#msg{color:#8f8;min-width:10em}
</style>
<header>
 <button id=prev>&larr; Prev</button><button id=next>Next &rarr;</button>
 <span id=pos class=muted></span>
 <input id=q placeholder="filter: bird, jay, hedgehog, person..." size=28>
 <select id=cam><option value="">All cameras</option></select>
 Last <input id=days type=number min=1 style="width:4em"> days
 or <input id=from type=date> to <input id=to type=date>
 <button id=clr>Clear</button>
 <button id=open>Open video (O)</button><button id=copy>Copy path (C)</button>
 <button id=mark>Mark (Space)</button><button id=markall>Mark all shown</button><button id=unmark>Unmark all</button>
 <button class=del id=delm>Delete marked (0)</button>
 <button class=del id=del>Delete this one (Del)</button><span id=msg></span>
</header>
<main><div class=title id=title>Loading...</div><div id=meta class=muted></div><div class=frames id=frames></div></main>
<div class=big id=big><img id=bigimg></div>
<script>
const TOKEN="__TOKEN__";let all=[],list=[],i=0;const marked=new Set();
const $=id=>document.getElementById(id);
function say(t,bad){$("msg").textContent=t;$("msg").style.color=bad?"#f88":"#8f8"}
async function load(keepId){
  all=await (await fetch("/api/clips")).json();
  const cur=$("cam").value;
  $("cam").innerHTML='<option value="">All cameras</option>'+[...new Set(all.map(c=>c.folder))].sort().map(f=>`<option>${f}</option>`).join("");
  $("cam").value=cur;filter(keepId)}
function filter(keepId){
  const q=$("q").value.toLowerCase().trim();
  const cam=$("cam").value,d=parseInt($("days").value),fr=$("from").value,to=$("to").value;
  let lo=fr,hi=to;
  if(d>0){const t=new Date();t.setDate(t.getDate()-d);lo=t.toLocaleDateString("sv");hi=""}   // last X days, counted from today
  list=all.filter(c=>(!cam||c.folder===cam)&&(!lo||c.dt.slice(0,10)>=lo)&&(!hi||c.dt.slice(0,10)<=hi)).filter(c=>!q||(c.name+" "+c.folder+" "+c.tags.join(" ")+" "+c.frames.map(f=>f.what).join(" ")).toLowerCase().includes(q));
  const k=keepId?list.findIndex(c=>c.id===keepId):-1;i=k>=0?k:Math.min(i,Math.max(list.length-1,0));show()}
function show(){
  const c=list[i];$("pos").textContent=list.length?`${i+1} / ${list.length}`:"0 / 0";
  if(!c){$("title").textContent="No clips";$("meta").textContent="";$("frames").innerHTML="";return}
  $("delm").textContent=`Delete marked (${marked.size})`;$("mark").textContent=marked.has(c.id)?"Unmark (Space)":"Mark (Space)";
  document.body.style.boxShadow=marked.has(c.id)?"inset 0 0 0 4px #d9a400":"none";
  $("title").innerHTML=(marked.has(c.id)?"<span class=tag style='background:#d9a400;color:#000'>MARKED</span>":"")+c.tags.map(t=>`<span class=tag>${t}</span>`).join("")+c.name;
  $("meta").textContent=`${c.dt} · ${c.folder} · ${(c.size/1e6).toFixed(1)} MB · ${new Date(c.mtime*1000).toLocaleString()}`;
  $("frames").innerHTML=c.frames.map(f=>`<figure><img src="/frame/${encodeURIComponent(f.file)}"><figcaption>${f.t} · ${f.conf.toFixed(2)} · ${f.what.replace(/</g,"&lt;")}</figcaption></figure>`).join("");
  document.querySelectorAll("figure img").forEach(im=>im.onclick=()=>{$("bigimg").src=im.src;$("big").style.display="flex"});
  say("")}
async function post(path,c){
  const r=await fetch(path,{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify({id:c.id})});
  return r.ok?await r.json():{error:await r.text()}}
async function openV(){const c=list[i];if(!c)return;const r=await post("/api/open",c);say(r.error||"Opening in default player...",!!r.error)}
async function copyP(){const c=list[i];if(!c)return;const r=await post("/api/path",c);if(r.path){try{await navigator.clipboard.writeText(r.path);say("Path copied")}catch(e){prompt("Path:",r.path)}}}
async function del(){
  const c=list[i];if(!c)return;
  if(!confirm(`PERMANENTLY delete this video and its ${c.frames.length} frame(s)?\n\n${c.name}`))return;
  const r=await post("/api/delete",c);
  if(r.error){say(r.error,true);return}
  marked.delete(c.id);all=all.filter(x=>x.id!==c.id);filter();say(`Deleted (${r.removed} files)`)}
$("prev").onclick=()=>{if(i>0){i--;show()}};$("next").onclick=()=>{if(i<list.length-1){i++;show()}};
function toggleMark(){const c=list[i];if(!c)return;marked.has(c.id)?marked.delete(c.id):marked.add(c.id);show()}
async function delMarked(){
  const ids=[...marked];if(!ids.length){say("Nothing marked",true);return}
  if(!confirm(`PERMANENTLY delete ${ids.length} marked video(s) and all their frames?`))return;
  const r=await fetch("/api/delete_many",{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify({ids})});
  if(!r.ok){say(await r.text(),true);return}
  const j=await r.json();ids.forEach(x=>marked.delete(x));
  const gone=new Set(ids);all=all.filter(c=>!gone.has(c.id));filter();say(`Deleted ${j.deleted} clips (${j.files} files)`+(j.failed?`, ${j.failed} failed`:""),!!j.failed)}
$("mark").onclick=toggleMark;$("delm").onclick=delMarked;
$("markall").onclick=()=>{list.forEach(c=>marked.add(c.id));show()};$("unmark").onclick=()=>{marked.clear();show()};
$("open").onclick=openV;$("copy").onclick=copyP;$("del").onclick=del;$("q").oninput=$("cam").onchange=$("from").onchange=$("to").onchange=()=>{i=0;filter()};
$("days").oninput=()=>{if($("days").value){$("from").value=$("to").value=""}i=0;filter()};
$("from").addEventListener("change",()=>{$("days").value=""});$("to").addEventListener("change",()=>{$("days").value=""});
$("clr").onclick=()=>{$("q").value=$("cam").value=$("days").value=$("from").value=$("to").value="";i=0;filter()};
$("big").onclick=()=>$("big").style.display="none";
document.onkeydown=e=>{if(["INPUT","SELECT"].includes(e.target.tagName))return;
  if(e.key==="ArrowRight"||e.key==="d")$("next").click();else if(e.key==="ArrowLeft"||e.key==="a")$("prev").click();
  else if(e.key===" "){e.preventDefault();toggleMark();if(i<list.length-1){i++;show()}}else if(e.key==="o")openV();else if(e.key==="c")copyP();else if(e.key==="Delete")del();else if(e.key==="Escape")$("big").style.display="none"};
load();
</script>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _host_ok(self):
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "bad host", "text/plain")
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if u.path == "/api/clips":
            return self._send(200, json.dumps(load_clips()))
        if u.path.startswith("/frame/"):
            from urllib.parse import unquote
            name = Path(unquote(u.path[7:])).name                     # basename only: no path tricks
            f = OUT / "hits" / name
            if f.is_file():
                return self._send(200, f.read_bytes(), "image/jpeg")
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._send(403, "forbidden", "text/plain")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/api/delete_many":
                known = {r["video"] for r in W.load_rows(OUT)}
                ok = fail = files = 0
                for v in body.get("ids", []):
                    if v not in known:
                        fail += 1
                        continue
                    try:
                        files += len(delete_clip(v))
                        ok += 1
                    except Exception:
                        fail += 1
                return self._send(200, json.dumps({"deleted": ok, "failed": fail, "files": files}))
            vid = body.get("id", "")
            if not any(r["video"] == vid for r in W.load_rows(OUT)):      # only clips listed in results.csv
                return self._send(404, "unknown clip", "text/plain")
            if self.path == "/api/path":
                return self._send(200, json.dumps({"path": vid}))
            if self.path == "/api/open":
                if not Path(vid).exists():
                    return self._send(404, "video no longer exists", "text/plain")
                os.startfile(vid)                                          # default player on this machine
                return self._send(200, "{}")
            if self.path == "/api/delete":
                removed = delete_clip(vid)
                return self._send(200, json.dumps({"removed": len(removed)}))
        except Exception as e:
            return self._send(500, str(e), "text/plain")
        self._send(404, "not found", "text/plain")


def main():
    global OUT, THR
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="output")
    ap.add_argument("--threshold", type=float, default=0.6)
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    OUT, THR = Path(a.out), a.threshold
    if not (OUT / "results.csv").exists():
        sys.exit(f"{OUT / 'results.csv'} not found")
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    print(f"Viewer: http://127.0.0.1:{a.port}   (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
