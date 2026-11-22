"""
Human verification UI for the chart benchmark (dev tool, localhost only).

Why this exists: the scoring protocol accepts only rows whose labeled_by is
`human_verified` (see run_eval.load_annotations). Editing a 49-row CSV by
hand in Excel is slow and error-prone; this tool turns verification into a
click-through: left = the figure, right = prefilled fields, one button to
verify and advance. Quantitative cards (bar/line/scatter/heatmap/table/pie)
are listed first -- they carry the benchmark's actual signal; `other` rows
are the noise the audit flagged and can be batch-verified at the end.

Usage:
    python eval/verify_ui.py            # http://127.0.0.1:8137
    python eval/verify_ui.py --csv <path> --port <n>

Safety: binds 127.0.0.1 only; each Save/Verify writes the CSV immediately
(read-modify-write of the single edited row, all other columns preserved);
a human_verified row can never be downgraded to draft through this UI.
"""

import argparse
import csv
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_CSV = BASE / "annotations.csv"
CHARTS = BASE / "charts"

FIELDS = ["id", "image", "page", "chart_type", "key_values", "conclusion",
          "prefill_caption", "page_candidates", "source", "labeled_by"]
TYPES = ["bar", "line", "scatter", "pie", "heatmap", "schematic", "table", "other"]
QUANT = {"bar", "line", "scatter", "pie", "heatmap", "table"}
ID_RE = re.compile(r"^[\w.-]+\.png$")

csv_path: Path = DEFAULT_CSV


def read_rows() -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_rows(rows: list[dict]) -> None:
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/rows":
            rows = read_rows()
            rows.sort(
                key=lambda r: (
                    r.get("labeled_by") == "human_verified",
                    0 if (r.get("chart_type") or "") in QUANT else
                    1 if (r.get("chart_type") or "") == "schematic" else 2,
                )
            )
            out = [
                {
                    "id": r["id"],
                    "file": Path(r["image"]).name,
                    "page": r.get("page", ""),
                    "chart_type": r.get("chart_type", ""),
                    "key_values": r.get("key_values", ""),
                    "conclusion": r.get("conclusion", ""),
                    "prefill_caption": r.get("prefill_caption", ""),
                    "source": r.get("source", ""),
                    "labeled_by": r.get("labeled_by", ""),
                }
                for r in rows
            ]
            self._send(200, json.dumps(out).encode(), "application/json")
        elif self.path.startswith("/img/"):
            name = self.path[len("/img/"):]
            if not ID_RE.match(name):
                self._send(400, b"bad id", "text/plain")
                return
            p = CHARTS / name
            if not p.exists():
                self._send(404, b"missing", "text/plain")
                return
            self._send(200, p.read_bytes(), "image/png")
        else:
            self._send(404, b"404", "text/plain")

    def do_POST(self):
        if self.path != "/api/update":
            self._send(404, b"404", "text/plain")
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n))
            rid = body["id"]
        except Exception:
            self._send(400, b'{"ok": false}', "application/json")
            return

        rows = read_rows()
        hit = None
        for r in rows:
            if r["id"] == rid:
                hit = r
                break
        if hit is None:
            self._send(404, b'{"ok": false}', "application/json")
            return

        for col in ("chart_type", "key_values", "conclusion"):
            if body.get(col) is not None:
                hit[col] = body[col]
        if body.get("verified"):
            hit["labeled_by"] = "human_verified"
        elif not hit.get("labeled_by"):
            hit["labeled_by"] = "model_draft"
        # never downgrade human_verified via save

        write_rows(rows)
        self._send(200, b'{"ok": true}', "application/json")


PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Chart Eval Verifier</title>
<style>
body{background:#0b1020;color:#e2e8f0;font-family:ui-sans-serif,system-ui;margin:0;padding:16px}
.wrap{display:flex;gap:20px;max-width:1200px;margin:0 auto}
.left{flex:1.2;min-width:0}.right{flex:1}
img.fig{max-width:100%;border:1px solid #334;border-radius:8px;background:#fff}
.card{background:#131a30;border:1px solid #2b3757;border-radius:10px;padding:14px;margin-bottom:12px}
h1{font-size:18px;margin:0 0 10px}
.chip{display:inline-block;padding:6px 12px;margin:3px;border:1px solid #3b4a70;border-radius:999px;cursor:pointer;font-size:13px}
.chip.sel{background:#00f3ff;color:#022;font-weight:700;border-color:#00f3ff}
input,textarea{width:100%;background:#0d1428;color:#e2e8f0;border:1px solid #334;border-radius:6px;padding:8px;box-sizing:border-box;font-family:ui-monospace,monospace}
textarea{min-height:56px}
button{width:100%;padding:12px;margin-top:8px;border-radius:8px;border:none;font-weight:700;cursor:pointer}
#verify{background:#00f3ff;color:#013}#save{background:#243050;color:#cfe}
label{font-size:12px;color:#7da2c4;display:block;margin:10px 0 4px}
.bar{height:6px;background:#1c2742;border-radius:3px;margin:6px 0 12px}.bar>i{display:block;height:6px;background:#00f3ff;border-radius:3px}
.meta{font-size:12px;color:#64748b;font-family:ui-monospace,monospace}
.verified{color:#4ade80;font-weight:700}
.count{font-size:12px;color:#9fb6d4;font-family:ui-monospace,monospace;margin-left:8px}
</style></head><body>
<div class="wrap">
<div class="left"><div class="card"><img class="fig" id="fig" alt="figure">
<div class="meta" id="meta"></div></div></div>
<div class="right"><div class="card">
<h1>VERIFY <span class="count" id="count"></span></h1>
<div class="bar"><i id="prog" style="width:0%"></i></div>
<div id="types"></div>
<label>key_values（肉眼可读数值，| 分隔；读不出留空）</label>
<input id="kv" placeholder="72.4|93.8">
<label>conclusion（一句话）</label><textarea id="concl"></textarea>
<label>prefill caption / page candidates（参考）</label>
<textarea id="ref" readonly style="min-height:44px;color:#64748b"></textarea>
<button id="verify">✓ Verify → 人工核验并下一张</button>
<button id="save">Save draft → 存草稿并下一张</button>
<div class="meta" style="margin-top:10px">← → 或按钮翻页；Verify 后该卡参与评分</div>
</div></div>
</div>
<script>
let rows=[], i=0;
const TYPES=["bar","line","scatter","pie","heatmap","schematic","table","other"];
async function load(){rows=await (await fetch('/api/rows')).json();i=0;show();}
function show(){
 const r=rows[i];if(!r)return;
 document.getElementById('fig').src='/img/'+r.file;
 document.getElementById('meta').textContent=r.id+'  p'+r.page+'  ['+r.source+']  '+(r.labeled_by==='human_verified'?'VERIFIED':'draft');
 const t=document.getElementById('types');t.innerHTML='';
 TYPES.forEach(x=>{const d=document.createElement('span');d.className='chip'+(x===r.chart_type?' sel':'');d.textContent=x;
  d.onclick=()=>{r.chart_type=x;document.querySelectorAll('.chip').forEach(c=>c.classList.toggle('sel',c.textContent===x));};t.appendChild(d);});
 document.getElementById('kv').value=r.key_values||'';
 document.getElementById('concl').value=r.conclusion||'';
 document.getElementById('ref').value=(r.prefill_caption||'')+' | cands: '+(r.page_candidates||'');
 const v=rows.filter(x=>x.labeled_by==='human_verified').length;
 document.getElementById('count').textContent='verified '+v+'/'+rows.length+'  ·  card '+(i+1)+'/'+rows.length;
 document.getElementById('prog').style.width=(100*v/rows.length)+'%';
}
async function post(verified){const r=rows[i];
 await fetch('/api/update',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({id:r.id,chart_type:r.chart_type,key_values:document.getElementById('kv').value,
  conclusion:document.getElementById('concl').value,verified})});
 r.chart_type=document.querySelector('.chip.sel')?document.querySelector('.chip.sel').textContent:r.chart_type;
 r.key_values=document.getElementById('kv').value;r.conclusion=document.getElementById('concl').value;
 if(verified){r.labeled_by='human_verified';}rows.sort((a,b)=>(a.labeled_by==='human_verified')-(b.labeled_by==='human_verified'));
 const cur=r.id;i=rows.findIndex(x=>x.id===cur)+1; if(i>=rows.length)i=rows.length-1; show();}
document.getElementById('verify').onclick=()=>post(true);
document.getElementById('save').onclick=()=>post(false);
document.addEventListener('keydown',e=>{if(e.target.tagName==='INPUT'||e.target.tagName==='TEXTAREA')return;
 if(e.key==='ArrowRight'&&i<rows.length-1){i++;show();}if(e.key==='ArrowLeft'&&i>0){i--;show();}});
load();
</script></body></html>"""


def main() -> None:
    global csv_path
    ap = argparse.ArgumentParser(description="chart-eval verification UI (localhost)")
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    ap.add_argument("--port", type=int, default=8137)
    args = ap.parse_args()
    csv_path = args.csv
    if not csv_path.exists():
        raise SystemExit(f"annotations csv not found: {csv_path}")
    print(f"verifier on http://127.0.0.1:{args.port}  (csv: {csv_path})")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
