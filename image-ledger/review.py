"""Local candidate review site; optional author-only adoption in the same ledger."""
import argparse
import contextlib
import html
import re
import secrets
from collections import defaultdict
from urllib.parse import parse_qs, urlencode, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ledger

STYLE = """
*{box-sizing:border-box}body{font:16px system-ui;margin:0;background:#f5f4f0;color:#292a26}
main{max-width:1120px;margin:auto;padding:1.5rem}h1,h2,p{margin:0 0 .7rem}a{color:#245848}
.cap{font-size:.8rem;color:#4e5c51}header{padding-bottom:1.25rem;border-bottom:1px solid #d9dfd7}
.layout{display:grid;grid-template-columns:13rem 1fr;gap:1.4rem;margin-top:1rem}nav a{display:block;padding:.55rem;text-decoration:none}
nav a[aria-current]{background:#dce9e0;border-radius:.4rem;font-weight:bold}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr));gap:1rem}
figure{background:#fff;padding:.75rem;margin:0;border:1px solid #d9dfd7;border-radius:.6rem}
figure.picked{border:2px solid #35785c;padding:calc(.75rem - 1px)}img{width:100%;height:14rem;object-fit:contain;background:#f2f2ef}
figcaption{font-size:.875rem;overflow-wrap:anywhere}summary,button{cursor:pointer}details{margin:.55rem 0}
button{border:1px solid #245848;border-radius:.35rem;background:#245848;color:white;padding:.4rem .8rem;font:inherit}
@media(max-width:620px){main{padding:1rem}.layout{grid-template-columns:1fr}nav{display:flex;gap:.35rem;flex-wrap:wrap}}
"""

def render(db, project, slot=None, token=None, exporter=None):
    esc = html.escape
    panels = defaultdict(list)
    for row in ledger.status(db, project):
        panels[row["slot"]].append(row)
    if slot is not None:
        ledger.ident(slot)
    else:
        slot = next(iter(panels), None)
    nav = []
    for panel, rows in panels.items():
        link = "/?" + urlencode({"slot": panel})
        active = ' aria-current="page"' if panel == slot else ''
        missing = sum(row["missing"] for row in rows)
        tail = f"・不足 {missing}" if missing else ""
        nav.append(f'<a href="{esc(link)}"{active}>{esc(panel)}{tail}</a>')
    jobs = panels.get(slot, [])
    candidates = ledger.candidates(db, project, slot) if slot else []
    cards = []
    for c in candidates:
        first = c["receipts"][0]
        asset = '/asset/' + c["sha"]
        picked = bool(c["adopted"])
        evidence = "".join(f'<li>{esc(r["source"])} / {esc(r["task"])} / {esc(r["output"])}</li>'
                           for r in c["receipts"])
        form = ""
        if token and not picked:
            fields = {"token": token, "slot": slot, "job": first["job"], "output": first["output"]}
            hidden = "".join(f'<input type="hidden" name="{k}" value="{esc(v)}">' for k, v in fields.items())
            label = "この候補に採用を変更" if any(item["adopted"] for item in candidates) else "この候補を採用"
            form = f'<form action="/adopt" method="post">{hidden}<button>{label}</button></form>'
        badge = "・採用中" if picked else ""
        css_class = ' class="picked"' if picked else ""
        cards.append(f'<figure{css_class}><a href="{asset}" aria-label="候補の原寸画像">'
                     f'<img loading="lazy" src="{asset}" alt="{esc(slot)} の候補画像"></a>'
                     f'<figcaption>{c["width"]} × {c["height"]} px{badge}'
                     f'<details><summary>生成依頼・出力ID</summary><ul>{evidence}</ul></details>'
                     f'{form}</figcaption></figure>')
    job_info = "".join(f'<li>{esc(j["source"])} / {esc(j["task"])}：'
                       f'{j["received"]}/{j["expected"]} 枚・不足 {j["missing"]}</li>' for j in jobs)
    job_details = f'<details><summary>依頼ごとの回収状況</summary><ul>{job_info}</ul></details>' if jobs else ""
    mode = "採用操作あり" if token else "閲覧専用"
    title = esc(slot) if slot else "登録済みのコマはありません"
    grid = '<div class="grid">' + "".join(cards) + '</div>' if cards else '<p>このコマに候補はまだありません。</p>'
    pages = ""
    if exporter:
        contents = []
        for page in exporter.pages:
            if not any(p["slot"] == slot for p in exporter.pages[page]["panels"]):
                continue
            try:
                stamp, _, missing, _ = exporter.snapshot(db,page)
            except ValueError as exc:
                contents.append(f'<p>{esc(str(exc))}</p>')
                continue
            if missing:
                contents.append(f'<p>{page} 未採用: {esc(", ".join(missing))}</p>')
            else:
                contents.append(f'<form action="/confirm-clip" method="post">'
                    f'<input type="hidden" name="token" value="{esc(token)}">'
                    f'<input type="hidden" name="page" value="{page}">'
                    f'<input type="hidden" name="snapshot" value="{stamp}">'
                    f'<button>{page} を確定して .clip を出力</button></form>')
                if exporter.destination(page,stamp).is_file():
                    contents.append(f'<a href="/clip/{page}/{stamp}">出力済み .clip を取得</a>')
        pages = "".join(contents)
    return (f'<!doctype html><html lang="ja"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>生成画像レビュー</title><style>{STYLE}</style><main>'
            f'<header><p class="cap">ローカル台帳 / {mode}</p><h1>生成画像レビュー</h1>'
            f'<p>作品：{esc(project)} · 画像クリックで原寸表示</p></header>'
            f'<div class="layout"><nav aria-label="コマ一覧">{"".join(nav)}</nav>'
            f'<section><h2>{title}</h2>{job_details}{pages}{grid}</section></div></main></html>').encode("utf-8")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True)
    p.add_argument("--project",required=True)
    p.add_argument("--port",type=int,default=8765)
    p.add_argument("--allow-adopt",action="store_true",help="enable human adoption via the local browser")
    p.add_argument("--clip-layout",help="local JSON for confirmed page placement")
    p.add_argument("--clip-template",help="local blank native CLIP frame template")
    p.add_argument("--clip-out",help="local export directory")
    a=p.parse_args()
    exporter=None
    if any((a.clip_layout,a.clip_template,a.clip_out)):
        if not a.allow_adopt or not all((a.clip_layout,a.clip_template,a.clip_out)):
            p.error("CLIP export requires --allow-adopt, --clip-layout, --clip-template and --clip-out")
        try:
            from clip_export import Export
            from PIL import Image
            import numpy
            exporter=Export(a.clip_layout,a.clip_template,a.clip_out,a.project)
        except (ValueError,OSError,ImportError) as exc:
            p.error(f"Cannot enable CLIP export: {exc}")
    ledger.ident(a.project)
    db_path=ledger.Path(a.db).resolve()
    if not db_path.is_file():
        p.error("ledger database not found; create it with demo.py or the ledger CLI first")
    db_uri=db_path.as_uri()+"?mode=ro"
    write_uri=db_path.as_uri()+"?mode=rw"
    token=secrets.token_urlsafe(32) if a.allow_adopt else None
    class Handler(BaseHTTPRequestHandler):
        def result(self,status,media,body=b"",filename=None):
            self.send_response(status)
            self.send_header("Content-Type",media)
            self.send_header("Content-Length",str(len(body)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Cross-Origin-Resource-Policy","same-origin")
            self.send_header("Content-Security-Policy","default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            if filename:
                self.send_header("Content-Disposition",f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.result(403,"text/plain")
            u=urlsplit(self.path)
            try:
                with contextlib.closing(ledger.sqlite3.connect(db_uri,uri=True)) as db:
                    db.row_factory=ledger.sqlite3.Row
                    if u.path=="/":
                        db.execute("BEGIN")  # One consistent view of candidates and the confirmation stamp.
                        slot=parse_qs(u.query,max_num_fields=2).get("slot",[None])[0]
                        return self.result(200,"text/html; charset=utf-8",render(db,a.project,slot,token,exporter))
                    clip=re.fullmatch(r"/clip/(P[0-9]{1,5})/([0-9a-f]{64})",u.path)
                    if clip and exporter and clip[1] in exporter.pages:
                        path=exporter.destination(*clip.groups())
                        if path.is_file():
                            return self.result(200,"application/octet-stream",path.read_bytes(),filename=path.name)
                    match=re.fullmatch(r"/asset/([0-9a-f]{64})",u.path)
                    if match:
                        row=db.execute("""SELECT media,data FROM assets a WHERE a.sha=? AND EXISTS
                          (SELECT 1 FROM receipts r JOIN jobs j ON j.id=r.job WHERE r.sha=a.sha AND j.project=?)""",
                          (match[1],a.project)).fetchone()
                        if row:
                            return self.result(200,"image/"+row["media"],row["data"])
            except ValueError:
                return self.result(400,"text/plain")
            except ledger.sqlite3.Error:
                return self.result(503,"text/plain",b"Ledger unavailable. Create it with the CLI first.")
            self.result(404,"text/plain")
        def do_POST(self):
            # Reject cross-origin requests, including native forms from unrelated sites.
            # The per-process token is only rendered by this same-origin review page.
            host=f"127.0.0.1:{self.server.server_port}"
            if (not token or self.path not in ("/adopt","/confirm-clip") or self.headers.get("Host") != host
                    or self.headers.get("Origin") != "http://" + host):
                return self.result(403,"text/plain")
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                return self.result(415,"text/plain")
            try:
                length=int(self.headers.get("Content-Length",""))
                if not 0 < length <= 4096 or self.headers.get("Transfer-Encoding"):
                    return self.result(400,"text/plain")
                form=parse_qs(self.rfile.read(length).decode("ascii"),strict_parsing=True,
                              max_num_fields=4,errors="strict")
                confirm=self.path=="/confirm-clip"
                fields={"token","page","snapshot"} if confirm else {"token","slot","job","output"}
                if set(form) != fields or any(len(v)!=1 for v in form.values()):
                    return self.result(400,"text/plain")
                if not form["token"][0].isascii() or not secrets.compare_digest(token,form["token"][0]):
                    return self.result(403,"text/plain")
                if confirm:
                    if exporter is None:
                        return self.result(403,"text/plain")
                    page,stamp=(form[k][0] for k in ("page","snapshot"))
                    if not re.fullmatch(r"[0-9a-f]{64}",stamp):
                        return self.result(400,"text/plain")
                    try:
                        with contextlib.closing(ledger.sqlite3.connect(db_uri,uri=True,timeout=5,isolation_level=None)) as db:
                            dest=exporter.confirm(db,page,stamp)
                    except ValueError as exc:
                        return self.result(409,"text/plain; charset=utf-8",str(exc).encode("utf-8"))
                    except OSError:
                        return self.result(500,"text/plain",b"CLIP export failed; check output folder and source images.")
                    self.send_response(303)
                    self.send_header("Location",f"/clip/{page}/{stamp}")
                    self.send_header("Cache-Control","no-store")
                    self.send_header("Content-Length","0")
                    self.end_headers()
                    return
                slot,job,output=(form[k][0] for k in ("slot","job","output"))
                with contextlib.closing(ledger.sqlite3.connect(write_uri,uri=True,timeout=5,isolation_level=None)) as db:
                    db.execute("PRAGMA foreign_keys=ON")
                    with ledger.write(db):
                        ledger.adopt(db,a.project,slot,job,output)
            except ValueError:
                return self.result(400,"text/plain",b"Candidate does not belong to this project or panel.")
            except ledger.sqlite3.Error:
                return self.result(503,"text/plain",b"Ledger unavailable; check the DB path and retry.")
            self.send_response(303)
            self.send_header("Location","/?"+urlencode({"slot":slot}))
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Length","0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1",a.port),Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}/",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__=="__main__":
    main()
