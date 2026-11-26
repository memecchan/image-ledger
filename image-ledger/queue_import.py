"""Register jobs from a prompt queue snapshot, without sending any generation."""
import argparse
import contextlib
import json
import sqlite3
import sys
import ledger

def read_queue(filename):
    doc=json.loads(ledger.read_file(filename,ledger.MAX_JSON).decode("utf-8-sig"),
                   object_pairs_hook=ledger.unique)
    ledger.require(isinstance(doc,dict) and doc.get("schema")=="image-ledger-queue/1",
                   "expected image-ledger-queue/1")
    project=ledger.ident(doc.get("project"))
    items=doc.get("items")
    ledger.require(isinstance(items,list) and 0 < len(items) <= 5000,
                   "provide 1 to 5000 queue items")
    rows,seen=[],set()
    for item in items:
        ledger.require(isinstance(item,dict),"invalid queue item")
        source,panel,request=(ledger.ident(item.get(k)) for k in ("source","panel","request_id"))
        expected=ledger.count(item.get("expected"))
        ledger.require((source,request) not in seen,"duplicate queue request")
        seen.add((source,request))
        rows.append((source,panel,request,expected))
    return project,rows

def import_queue(db, project, rows):
    with ledger.write(db):
        result=[]
        for source,panel,request,expected in rows:
            job=ledger.register(db,project,panel,source,request,expected)
            result.append(dict(job=job,panel=panel,source=source,request_id=request,expected=expected))
    return dict(project=project,jobs=result)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True)
    p.add_argument("queue")
    a=p.parse_args()
    project,rows=read_queue(a.queue)
    with contextlib.closing(ledger.connect(a.db)) as db:
        print(json.dumps(import_queue(db,project,rows),ensure_ascii=True))

if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError,sqlite3.Error) as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(1)
