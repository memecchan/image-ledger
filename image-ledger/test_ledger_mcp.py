import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import demo
import ledger

class MCPTest(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root=Path(root.name)
        self.dbfile=self.root/"test.db"
        self.inbox=self.root/"staged"
        self.inbox.mkdir()
        db=ledger.connect(self.dbfile)
        try:
            self.one=ledger.register(db,"my-project","P02-01","fixture","task1",2)
            self.other=ledger.register(db,"other","P02-01","fixture","task1",2)
        finally:
            db.close()
        (self.inbox/"asset.png").write_bytes(demo.png((6,70,150)))

    def exchange(self,*items, write=True):
        args=[sys.executable,"-B",str(Path(__file__).with_name("ledger_mcp.py")),
              "--db",str(self.dbfile),"--project","my-project"]
        if write:
            args.extend(("--inbox",str(self.inbox)))
        messages=[
            dict(jsonrpc="2.0",id=1,method="initialize",
                 params={"protocolVersion":"2025-11-25","capabilities":{},
                         "clientInfo":{"name":"test","version":"1"}}),
            dict(jsonrpc="2.0",method="notifications/initialized"),
        ]
        for i,(method,params) in enumerate(items,2):
            messages.append(dict(jsonrpc="2.0",id=i,method=method,params=params))
        p=subprocess.run(args,input="".join(json.dumps(x)+"\n" for x in messages),
                         capture_output=True,text=True,encoding="utf-8",timeout=10,check=True)
        self.assertEqual(p.stderr,"")
        result=[json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual([r["id"] for r in result],list(range(1,len(items)+2)))
        self.assertEqual(result[0]["result"]["protocolVersion"],"2025-11-25")
        return result[1:]

    def test_end_to_end_candidate_ingestion(self):
        put=("tools/call",{"name":"ledger_receive","arguments":{
            "job":self.one,"output":"out1","filename":"asset.png","seed":"0005"}})
        first,second,status,candidates=self.exchange(
            put,put,("tools/call",{"name":"ledger_status"}),
            ("tools/call",{"name":"ledger_candidates","arguments":{"slot":"P02-01"}}))
        def value(row):
            return json.loads(row["result"]["content"][0]["text"])
        self.assertIs(value(first)["inserted"],True)
        self.assertIs(value(second)["inserted"],False)
        jobs=value(status)["jobs"]
        self.assertEqual(len(jobs),1)
        self.assertEqual((jobs[0]["received"],jobs[0]["missing"]),(1,1))
        self.assertEqual(value(candidates)["candidates"][0]["adopted"],0)

    def test_wrong_project_and_path_do_not_insert(self):
        for job,filename in ((self.other,"asset.png"),(self.one,"../asset.png")):
            r,=self.exchange(("tools/call",{"name":"ledger_receive","arguments":{
                "job":job,"output":"out1","filename":filename}}))
            self.assertTrue(r["result"]["isError"])
        db=ledger.connect(self.dbfile)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0],0)
        finally:
            db.close()

    def test_read_only_tools_and_no_adoption(self):
        listing,put,adopt=self.exchange(("tools/list",{}),
            ("tools/call",{"name":"ledger_receive"}),
            ("tools/call",{"name":"adopt"}),write=False)
        self.assertEqual({t["name"] for t in listing["result"]["tools"]},
                         {"ledger_status","ledger_candidates"})
        self.assertEqual(put["error"]["code"],-32602)
        self.assertEqual(adopt["error"]["code"],-32602)

if __name__=="__main__":
    unittest.main()
