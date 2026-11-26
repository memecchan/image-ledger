import contextlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import demo
import drop
import ledger
import queue_import

HERE=Path(__file__).resolve().parent

class DropTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.inbox=self.base/"inbox"
        self.inbox.mkdir()
        self.dbfile=self.base/"example.db"
        self.pic=self.base/"sample.png"
        self.pic.write_bytes(demo.png((20,100,180)))
        self.args=["--root",str(self.inbox),"--project","demo","--panel","P01-02",
                   "--source","local","--task","0001","--image","out1",str(self.pic),
                   "--seed","out1","0007"]
        self.queue=self.base/"queue.json"
        self.item=dict(request_id="0001",panel="P01-02",source="local",expected=2,prompt="not sent")
        for project in ("demo","other"):
            self.write_queue(project,[self.item])
            cmd=[sys.executable,"-B",str(HERE/"queue_import.py"),"--db",str(self.dbfile),str(self.queue)]
            output=subprocess.check_output(cmd,encoding="utf-8",timeout=10)
            self.assertEqual(json.loads(output)["jobs"][0]["panel"],"P01-02")

    def write_queue(self,project,items):
        self.queue.write_text(json.dumps(dict(schema="image-ledger-queue/1",project=project,items=items)),
                              encoding="utf-8")

    def test_queue_idempotency_and_atomic_conflict(self):
        with contextlib.closing(ledger.connect(self.dbfile)) as db:
            self.write_queue("demo",[self.item])
            first=queue_import.import_queue(db,*queue_import.read_queue(self.queue))
            second=queue_import.import_queue(db,*queue_import.read_queue(self.queue))
            self.assertEqual(first,second)
            self.assertNotIn("prompt",first["jobs"][0])
            self.write_queue("demo",[dict(self.item,request_id="0002"),dict(self.item,panel="P04-06")])
            with self.assertRaisesRegex(ValueError,"conflicts"):
                queue_import.import_queue(db,*queue_import.read_queue(self.queue))
            self.assertEqual([row["task"] for row in ledger.status(db,"demo")],["0001"])

    def cli(self,*args):
        p=subprocess.run([sys.executable,"-B",str(HERE/"drop.py"),*args],
                         capture_output=True,text=True,encoding="utf-8",check=True,timeout=10)
        return json.loads(p.stdout)

    def test_producer_watcher_and_repeat(self):
        cmd=[sys.executable,"-B",str(HERE/"ledger.py"),"--db",str(self.dbfile),
             "watch-archives","demo",str(self.inbox),"--interval","0.5"]
        worker=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            first=self.cli(*self.args)
            second=self.cli(*self.args)
            self.assertTrue(first["published"])
            self.assertFalse(second["published"])
            self.assertEqual(first["manifest"],second["manifest"])
            self.assertEqual(len(list(self.inbox.glob("*/receipt.json"))),1)
            self.assertEqual(list((self.inbox/".ledger-staging").iterdir()),[])
            with contextlib.closing(ledger.connect(self.dbfile)) as db:
                deadline=time.monotonic()+8
                while ledger.status(db,"demo")[0]["received"]==0 and time.monotonic()<deadline:
                    time.sleep(0.12)
                row=ledger.status(db,"demo")[0]
                self.assertEqual((row["received"],row["missing"],row["candidates"]),(1,1,1))
                self.assertEqual(ledger.candidates(db,"demo","P01-02")[0]["receipts"][0]["seed"],"0007")
        finally:
            worker.terminate()
            worker.communicate(timeout=5)

    def test_project_binding_and_bad_input(self):
        first=self.cli(*self.args)
        with contextlib.closing(ledger.connect(self.dbfile)) as db:
            with self.assertRaisesRegex(ValueError,"another project"):
                ledger.import_archive(db,"other",first["manifest"])
            self.assertEqual(ledger.status(db,"other")[0]["received"],0)
        with self.assertRaises(OSError):
            drop.publish(self.inbox,"demo","P01-02","local","0001",
                         [("a",self.pic),("b",self.base/"missing.png")])
        self.assertEqual(len(list(self.inbox.glob("*/receipt.json"))),1)
        self.assertEqual(self.pic.read_bytes(),demo.png((20,100,180)))

if __name__=="__main__":
    unittest.main()
