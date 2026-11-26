import contextlib
import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import ledger

# Fixture bytes only; this test checks the container-header contract, not decoding.
def image(width, height):
    return (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            + width.to_bytes(4,"big") + height.to_bytes(4,"big")
            + b"\x00" * 9 + b"\x00\x00\x00\x00IEND\xaeB\x60\x82")

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db=ledger.connect(":memory:")
        self.addCleanup(self.db.close)
        self.data=image(30,40)
        self.sha=hashlib.sha256(self.data).hexdigest()

    def job(self, slot, task, n=2):
        with ledger.write(self.db):
            return ledger.register(self.db,"demo",slot,"source",task,n)

    def test_reverse_order_retry_and_partial(self):
        a=self.job("P02-01","000123")
        b=self.job("P01-01","90071992547409931")
        asset=(self.sha,"png",30,40,self.data)
        with ledger.write(self.db):
            self.assertTrue(ledger.receive(self.db,b,"b1",asset))
            self.assertTrue(ledger.receive(self.db,a,"a1",asset))
            self.assertFalse(ledger.receive(self.db,a,"a1",asset))
            self.assertTrue(ledger.receive(self.db,a,"a2",asset))
        first,second=ledger.status(self.db,"demo")
        self.assertEqual(first["task"],"90071992547409931")
        self.assertEqual((first["received"],first["missing"]),(1,1))
        self.assertEqual((second["received"],second["candidates"]),(2,1))
        self.assertEqual(len(ledger.candidates(self.db,"demo","P02-01")),1)

    def test_binding_and_owner_pick(self):
        a=self.job("P01-01","taskA")
        b=self.job("P01-02","taskB")
        asset=(self.sha,"png",30,40,self.data)
        with ledger.write(self.db):
            ledger.receive(self.db,a,"a1",asset)
            ledger.receive(self.db,b,"b1",asset)
            ledger.adopt(self.db,"demo","P01-01",a,"a1")
            ledger.receive(self.db,a,"a2",asset)
        with self.assertRaisesRegex(ValueError,"does not belong"):
            with ledger.write(self.db):
                ledger.adopt(self.db,"demo","P01-01",b,"b1")
        with self.assertRaisesRegex(ValueError,"conflicts"):
            self.job("P99-01","taskA")
        self.assertEqual(ledger.candidates(self.db,"demo","P01-01")[0]["adopted"],1)

    def test_atomic_receipt_and_unknown_job(self):
        receipt=dict(id="img1",format="png",width=30,height=40,sha256=self.sha,
                     bytes=len(self.data),seed="0001")
        doc=dict(schema="image-ledger-receipts/1",source="source",taskId="one",
                 panelId="P01-01",receipts=[receipt])
        def file(path,limit):
            if Path(path).name=="receipt.json":
                return json.dumps(doc).encode()
            if Path(path).name=="img1.png":
                return self.data
            raise FileNotFoundError()
        with patch.object(ledger,"read_file",file):
            with self.assertRaisesRegex(ValueError,"intended count"):
                ledger.import_archive(self.db,"demo","receipt.json")
            doc["receipts"].append(dict(receipt,id="missing"))
            with self.assertRaises(FileNotFoundError):
                ledger.import_archive(self.db,"demo","receipt.json",2)
            self.assertEqual(ledger.status(self.db,"demo"),[])
            doc["receipts"].pop()
            self.assertEqual(ledger.import_archive(self.db,"demo","receipt.json",2)["inserted"],1)
            self.assertEqual(ledger.import_archive(self.db,"demo","receipt.json")["inserted"],0)
            self.assertEqual(ledger.candidates(self.db,"demo","P01-01")[0]["receipts"][0]["seed"],"0001")

    def test_conflicting_same_output(self):
        a=self.job("P01-01","a")
        asset=(self.sha,"png",30,40,self.data)
        with ledger.write(self.db):
            ledger.receive(self.db,a,"x",asset)
        with self.assertRaisesRegex(ValueError,"output conflicts"):
            with ledger.write(self.db):
                ledger.receive(self.db,a,"x",asset,"6")

    def test_cli_status_and_register(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ledger.run(["--db",":memory:","status","demo"]),0)
            self.assertEqual(ledger.run(["--db",":memory:","register","demo","P01-01","source","task","2"]),0)
        lines=out.getvalue().splitlines()
        self.assertEqual(json.loads(lines[0]),[])
        self.assertEqual(len(json.loads(lines[1])["job"]),64)

if __name__=="__main__":
    unittest.main()
