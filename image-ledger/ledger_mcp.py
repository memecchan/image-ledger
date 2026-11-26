"""Local MCP stdio adapter. Opens one project and one owner-selected inbox."""
import argparse
import contextlib
import json
import re
import sqlite3
import stat
import sys
from pathlib import Path

import ledger

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
LIMIT = 64 * 1024
FILENAME = re.compile(r"[A-Za-z0-9_-]{1,120}\.(?:png|webp)\Z", re.I)

def schema(required, optional=()):
    return {"type":"object","required":list(required),"additionalProperties":False,
            "properties":{k:{"type":"string"} for k in (*required,*optional)}}

TOOLS = [
    {"name":"ledger_status","description":"Read expected, received and missing image counts in the connected project.",
     "inputSchema":schema(()),"annotations":{"readOnlyHint":True}},
    {"name":"ledger_candidates","description":"List candidate metadata for a panel in the connected project.",
     "inputSchema":schema(("slot",)),"annotations":{"readOnlyHint":True}},
    {"name":"ledger_receive","description":"Add a staged image to a pre-registered job in the connected project. Pass only the basename from the configured inbox. Never adopts an image.",
     "inputSchema":schema(("job","output","filename"),("seed",)),
     "annotations":{"readOnlyHint":False,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False}},
]
BY_NAME = {t["name"]:t for t in TOOLS}

class RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code

def strict_args(args, spec):
    if (not isinstance(args,dict) or not set(spec["required"]) <= args.keys()
            or not args.keys() <= spec["properties"].keys()
            or any(not isinstance(v,str) for v in args.values())):
        raise RPCError(-32602, "Invalid tool arguments")

class Server:
    def __init__(self, db, project, inbox=None):
        self.db, self.project, self.inbox = db, ledger.ident(project), inbox
        self.ready = False
        self.initialized = False
        self.tools = [t for t in TOOLS if t["name"] != "ledger_receive" or inbox is not None]

    def call(self, method, params):
        if method == "initialize":
            version = params.get("protocolVersion")
            if self.initialized or not isinstance(version,str):
                raise RPCError(-32602,"Invalid initialize")
            self.initialized = True
            return {"protocolVersion":version if version in VERSIONS else VERSIONS[0],
                    "capabilities":{"tools":{}},
                    "serverInfo":{"name":"image-ledger","version":"0.2.0"}}
        if method == "ping":
            return {}
        if not self.ready:
            raise RPCError(-32002,"Server not initialized")
        if method == "tools/list":
            return {"tools":self.tools}
        if method != "tools/call":
            raise RPCError(-32601,"Method not found")
        name = params.get("name")
        if not isinstance(name,str) or name not in {x["name"] for x in self.tools}:
            raise RPCError(-32602,"Unknown or disabled tool")
        args=params.get("arguments",{})
        strict_args(args,BY_NAME[name]["inputSchema"])
        try:
            if name == "ledger_status":
                result = {"project":self.project,"jobs":ledger.status(self.db,self.project)}
            elif name == "ledger_candidates":
                result = {"project":self.project,"slot":args["slot"],
                          "candidates":ledger.candidates(self.db,self.project,args["slot"])}
            else:
                job,output = (ledger.ident(args[k]) for k in ("job","output"))
                if not self.db.execute("SELECT 1 FROM jobs WHERE id=? AND project=?",
                                       (job,self.project)).fetchone():
                    raise ValueError("unknown job in this project")
                filename = args["filename"]
                if not FILENAME.fullmatch(filename) or re.fullmatch(
                    r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])",Path(filename).stem,re.I):
                    raise ValueError("only a PNG or WebP basename in the configured inbox is accepted")
                asset = ledger.load_asset(self.inbox / filename)
                if asset[1] != filename.rsplit(".",1)[-1].lower():
                    raise ValueError("image extension and container disagree")
                with ledger.write(self.db):
                    inserted = ledger.receive(self.db,job,output,asset,args.get("seed"))
                result = {"inserted":inserted,"sha256":asset[0],"width":asset[2],"height":asset[3]}
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc,ValueError) else (
                "staged image unavailable" if isinstance(exc,OSError) else "ledger storage operation failed")
            return {"isError":True,"content":[{"type":"text","text":error}]}
        return {"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False)}]}

    def handle(self, message):
        out={"jsonrpc":"2.0"}
        if not isinstance(message,dict) or message.get("jsonrpc")!="2.0":
            return dict(out,id=None,error={"code":-32600,"message":"Invalid request"})
        request_id=message.get("id")
        method,params=message.get("method"),message.get("params",{})
        if not isinstance(method,str) or not isinstance(params,dict) or (
                "id" in message and (type(request_id) not in (int,str))):
            return dict(out,id=None,error={"code":-32600,"message":"Invalid request"})
        if "id" not in message:
            if method=="notifications/initialized" and self.initialized:
                self.ready=True
            return None
        try:
            return dict(out,id=request_id,result=self.call(method,params))
        except RPCError as exc:
            return dict(out,id=request_id,error={"code":exc.code,"message":str(exc)})

def serve(server, inp, out):
    while True:
        data=inp.readline(LIMIT+1)
        if not data:
            return
        if len(data)>LIMIT:
            while data and not data.endswith(b"\n"):
                data=inp.readline(LIMIT+1)
            response={"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Message too large"}}
        else:
            try:
                message=json.loads(data.decode("utf-8"),object_pairs_hook=ledger.unique)
            except (ValueError, RecursionError):
                response={"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Parse error"}}
            else:
                response=server.handle(message)
        if response is not None:
            out.write(json.dumps(response,ensure_ascii=False).encode("utf-8")+b"\n")
            out.flush()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True,help="existing local ledger database")
    p.add_argument("--project",required=True,help="single visible project")
    p.add_argument("--inbox",help="staged image directory; omit for read only")
    a=p.parse_args()
    if a.db==":memory:":
        raise ValueError("use an existing database file")
    db_path=Path(a.db).absolute()
    inbox=Path(a.inbox).absolute() if a.inbox else None
    if inbox is not None:
        for node in (inbox,*inbox.parents):
            info=node.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info,"st_file_attributes",0)&0x400:
                raise ValueError("inbox must be an ordinary directory with no links")
    uri=db_path.as_uri()+("?mode=rw" if inbox else "?mode=ro")
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=20,isolation_level=None)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("SELECT 1 FROM jobs LIMIT 1")
        serve(Server(db,a.project,inbox),sys.stdin.buffer,sys.stdout.buffer)

if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError,sqlite3.Error) as exc:
        print(f"Cannot start image-ledger MCP: {exc}",file=sys.stderr)
        sys.exit(1)
