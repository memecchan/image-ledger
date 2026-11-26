"""Local, deterministic candidate ledger. Python 3.10+; no AI or network calls."""
import argparse
import contextlib
import hashlib
import json
import re
import sqlite3
import stat
import struct
import sys
import time
from pathlib import Path, PureWindowsPath

MAX_IMAGE = 64 * 1024 * 1024
MAX_JSON = 4 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, project TEXT NOT NULL, slot TEXT NOT NULL,
 source TEXT NOT NULL, task TEXT NOT NULL, expected INTEGER NOT NULL CHECK(expected>0),
 UNIQUE(project, source, task)
);
CREATE TABLE IF NOT EXISTS assets (
 sha TEXT PRIMARY KEY, media TEXT NOT NULL, width INTEGER NOT NULL,
 height INTEGER NOT NULL, data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
 job TEXT NOT NULL REFERENCES jobs(id), output TEXT NOT NULL,
 sha TEXT NOT NULL REFERENCES assets(sha), seed TEXT,
 PRIMARY KEY(job,output)
);
CREATE TABLE IF NOT EXISTS inbox (
 sha TEXT PRIMARY KEY REFERENCES assets(sha)
);
CREATE TABLE IF NOT EXISTS picks (
 project TEXT NOT NULL, slot TEXT NOT NULL, job TEXT NOT NULL, output TEXT NOT NULL,
 PRIMARY KEY(project,slot), FOREIGN KEY(job,output) REFERENCES receipts(job,output)
);
"""

def require(condition, reason):
    if not condition:
        raise ValueError(reason)

def ident(value):
    require(isinstance(value,str) and ID.fullmatch(value), "invalid identifier (use an exact string)")
    return value

def count(value):
    require(type(value) is int and 1 <= value <= 1000, "invalid expected count")
    return value

def unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, "duplicate JSON key")
        out[key] = value
    return out

def read_file(path, limit):
    path = Path(path)
    for node in (path, *path.parents):
        info = node.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not
                (getattr(info, "st_file_attributes", 0) & 0x400), "links not accepted")
    require(stat.S_ISREG(path.stat().st_mode), "regular file required")
    with path.open("rb") as f:
        before = path.stat()
        require(before.st_size <= limit, "file exceeds size limit")
        data = f.read(limit + 1)
        after = path.stat()
    require(len(data) == before.st_size <= limit and
            (before.st_mtime_ns, before.st_size, before.st_ino) ==
            (after.st_mtime_ns, after.st_size, after.st_ino), "file changed while reading")
    return data

def image_info(data):
    # Container/header check. This is not a full decoder or visual QA.
    if (len(data) >= 45 and data[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            and data[-12:] == b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        w,h = struct.unpack_from(">II",data,16)
        media = "png"
    elif len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        require(int.from_bytes(data[4:8],"little") + 8 == len(data), "WebP length mismatch")
        kind = data[12:16]
        if kind == b"VP8X":
            require(data[16:20] == b"\x0a\0\0\0", "bad VP8X header")
            w = int.from_bytes(data[24:27],"little") + 1
            h = int.from_bytes(data[27:30],"little") + 1
        elif kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w,h = (n & 16383 for n in struct.unpack_from("<HH",data,26))
        elif kind == b"VP8L" and data[20] == 47:
            n = int.from_bytes(data[21:25],"little")
            w,h = (n & 16383) + 1, ((n >> 14) & 16383) + 1
        else:
            raise ValueError("unsupported WebP header")
        media = "webp"
    else:
        raise ValueError("supported image containers: PNG, WebP")
    require(0 < w <= 32768 and 0 < h <= 32768, "invalid dimensions")
    return media,w,h

def load_asset(path, expected_sha=None, expected_size=None, dimensions=None):
    data = read_file(path, MAX_IMAGE)
    sha = hashlib.sha256(data).hexdigest()
    if expected_sha is not None:
        require(isinstance(expected_sha,str) and SHA.fullmatch(expected_sha) and sha == expected_sha, "image SHA mismatch")
    if expected_size is not None:
        require(type(expected_size) is int and len(data) == expected_size, "image byte count mismatch")
    media,w,h = image_info(data)
    if dimensions is not None:
        require(all(type(n) is int for n in dimensions) and (w,h) == dimensions, "image dimensions mismatch")
    return sha,media,w,h,data

def connect(path):
    db = sqlite3.connect(path, timeout=20, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db

@contextlib.contextmanager
def write(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise

def register(db, project, slot, source, task, expected):
    project,slot,source,task = map(ident,(project,slot,source,task))
    count(expected)
    key = hashlib.sha256(json.dumps([project,source,task],separators=(",",":")).encode()).hexdigest()
    db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
               (key,project,slot,source,task,expected))
    old = db.execute("SELECT slot,expected FROM jobs WHERE id=?",(key,)).fetchone()
    require(tuple(old) == (slot,expected), "existing job binding or count conflicts")
    return key

def receive(db, job, output, asset, seed=None):
    ident(job)
    ident(output)
    if seed is not None:
        ident(seed)
    require(db.execute("SELECT 1 FROM jobs WHERE id=?",(job,)).fetchone(), "unknown job")
    sha = asset[0]
    old = db.execute("SELECT sha,seed FROM receipts WHERE job=? AND output=?",(job,output)).fetchone()
    if old:
        require(tuple(old) == (sha,seed), "existing output conflicts")
        return False
    db.execute("INSERT INTO assets VALUES(?,?,?,?,?) ON CONFLICT(sha) DO NOTHING",asset)
    db.execute("INSERT INTO receipts VALUES(?,?,?,?)",(job,output,sha,seed))
    return True

def status(db, project):
    rows = db.execute("""
        SELECT j.id,j.slot,j.source,j.task,j.expected,COUNT(r.output) AS received,
          COUNT(DISTINCT r.sha) AS candidates
        FROM jobs j LEFT JOIN receipts r ON r.job=j.id WHERE j.project=?
        GROUP BY j.id ORDER BY j.slot,j.source,j.task
    """,(ident(project),))
    return [dict(r, missing=max(0,r["expected"]-r["received"]),
                 extra=max(0,r["received"]-r["expected"])) for r in rows]

def candidates(db, project, slot):
    rows = db.execute("""
         SELECT r.job,r.output,r.seed,j.source,j.task,a.sha,a.media,a.width,a.height,
                EXISTS(SELECT 1 FROM picks p JOIN receipts s ON s.job=p.job AND s.output=p.output
                       WHERE p.project=j.project AND p.slot=j.slot AND s.sha=a.sha) AS adopted
         FROM receipts r JOIN jobs j ON r.job=j.id JOIN assets a ON a.sha=r.sha
         WHERE j.project=? AND j.slot=? ORDER BY a.sha,j.source,j.task,r.output
    """,(ident(project),ident(slot)))
    found = {}
    for r in rows:
        item = found.setdefault(r["sha"],dict((k,r[k]) for k in ("sha","media","width","height","adopted")))
        item.setdefault("receipts",[]).append(dict((k,r[k]) for k in ("job","output","seed","source","task")))
    return list(found.values())

def adopt(db, project, slot, job, output):
    q = db.execute("""SELECT 1 FROM receipts r JOIN jobs j ON j.id=r.job
                      WHERE j.project=? AND j.slot=? AND r.job=? AND r.output=?""",
                   tuple(map(ident,(project,slot,job,output))))
    require(q.fetchone(), "candidate does not belong to this slot")
    db.execute("""INSERT INTO picks VALUES(?,?,?,?) ON CONFLICT(project,slot) DO UPDATE
                  SET job=excluded.job, output=excluded.output""",(project,slot,job,output))

def import_archive(db, project, path, expected=None):
    """Verify a ready manifest and its sibling images in one transaction."""
    path = Path(path).absolute()
    doc = json.loads(read_file(path, MAX_JSON).decode("utf-8-sig"),object_pairs_hook=unique)
    require(isinstance(doc,dict) and doc.get("schema") in
            ("contest-original-archive/1","image-ledger-receipts/1"),"unknown archive schema")
    legacy = doc["schema"] == "contest-original-archive/1"
    source = "pixai" if legacy else ident(doc.get("source"))
    if not legacy and "project" in doc:
        require(ident(doc["project"]) == ident(project), "receipt belongs to another project")
    items = doc.get("receipts")
    require(isinstance(items,list) and 0 < len(items) <= 100,"invalid archive receipts")
    task,slot = map(ident,(doc.get("taskId"),doc.get("panelId")))
    # The legacy snapshot does not declare the intended batch size.
    # Require a separately registered job or an explicit operator count.
    with write(db):
        if expected is None:
            prior = db.execute("SELECT expected FROM jobs WHERE project=? AND source=? AND task=?",
                               (ident(project),source,task)).fetchone()
            require(prior,"register intended count first or pass --expected")
            expected = prior[0]
        job = register(db,project,slot,source,task,expected)
        inserted,seen = 0,set()
        for r in items:
            require(isinstance(r,dict),"invalid receipt")
            output = ident(r.get("id"))
            require(output not in seen,"ambiguous duplicate receipt ID")
            seen.add(output)
            media = r.get("format")
            require(media in ("png","webp"),"invalid archive media")
            require(re.fullmatch(r"[A-Za-z0-9_-]+",output) and not
                    re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])",output,re.I),
                    "unsafe output filename")
            name = output + "." + media
            if legacy:
                require(isinstance(r.get("path"),str) and PureWindowsPath(r["path"]).name == name,
                        "archive ID/filename mismatch")
            require(isinstance(r.get("sha256"),str) and type(r.get("bytes")) is int,"missing archive integrity fields")
            asset = load_asset(path.parent / name,r["sha256"],r["bytes"],(r.get("width"),r.get("height")))
            require(asset[1] == media,"archive media mismatch")
            inserted += receive(db,job,output,asset,r.get("seed") if not legacy else None)
        return {"job":job,"received":len(items),"inserted":inserted}

def run(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",default="ledger.sqlite3",help="Keep this outside the repository")
    cmds = p.add_subparsers(dest="cmd",required=True)
    def cmd(name, *args):
        c=cmds.add_parser(name)
        for name in args: c.add_argument(name)
        return c
    cmd("register","project","slot","source","task").add_argument("expected",type=int)
    cmd("ingest","job","output","file").add_argument("--seed")
    cmd("inbox-add","file")
    cmd("inbox-list")
    cmd("status","project")
    cmd("candidates","project","slot")
    cmd("adopt","project","slot","job","output")
    cmd("extract","sha","destination")
    cmd("import-archive","project","manifest").add_argument("--expected",type=int)
    watcher=cmd("watch-archives","project","directory")
    watcher.add_argument("--interval",type=float,default=5)
    a=p.parse_args(argv)
    db=connect(a.db)
    with contextlib.closing(db):
        if a.cmd == "status": result=status(db,a.project)
        elif a.cmd == "candidates": result=candidates(db,a.project,a.slot)
        elif a.cmd == "inbox-list":
            result=[dict(r) for r in db.execute("SELECT a.sha,a.media,a.width,a.height FROM inbox i JOIN assets a ON a.sha=i.sha ORDER BY a.sha")]
        elif a.cmd == "import-archive": result=import_archive(db,a.project,a.manifest,a.expected)
        elif a.cmd == "watch-archives":
            require(0.5 <= a.interval <= 3600,"invalid polling interval")
            root=Path(a.directory)
            require(root.is_dir(),"directory required")
            complete, failures = {}, {}
            while True:
                for f in sorted([*root.glob("*/archive-observation.json"), *root.glob("*/receipt.json")]):
                    try:
                        st=f.stat()
                        stamp=(st.st_mtime_ns,st.st_size)
                        if complete.get(f)==stamp: continue
                        receipt=import_archive(db,a.project,f)
                        complete[f]=stamp
                        failures.pop(f,None)
                        print(json.dumps({"status":"registered",**receipt}),flush=True)
                    except (OSError,ValueError,sqlite3.Error) as exc:
                        message=type(exc).__name__ if isinstance(exc,OSError) else str(exc)
                        if failures.get(f)!=message:
                            failures[f]=message
                            print(json.dumps({"status":"waiting","archive":f.parent.name,"reason":message}),flush=True)
                time.sleep(a.interval)
        elif a.cmd == "extract":
            require(SHA.fullmatch(a.sha),"invalid SHA")
            row=db.execute("SELECT data FROM assets WHERE sha=?",(a.sha,)).fetchone()
            require(row,"unknown image")
            with Path(a.destination).open("xb") as f: f.write(row[0])
            result={"sha":a.sha}
        else:
            with write(db):
                if a.cmd == "register":
                    result={"job":register(db,a.project,a.slot,a.source,a.task,a.expected)}
                elif a.cmd == "ingest":
                    result={"inserted":receive(db,a.job,a.output,load_asset(a.file),a.seed)}
                elif a.cmd == "inbox-add":
                    asset=load_asset(a.file)
                    db.execute("INSERT INTO assets VALUES(?,?,?,?,?) ON CONFLICT(sha) DO NOTHING",asset)
                    db.execute("INSERT INTO inbox VALUES(?) ON CONFLICT(sha) DO NOTHING",(asset[0],))
                    result={"unassigned":asset[0]}
                else:
                    adopt(db,a.project,a.slot,a.job,a.output)
                    result={"adopted":a.output}
    print(json.dumps(result,ensure_ascii=True))
    return 0

if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(1)
