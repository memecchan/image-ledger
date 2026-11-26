"""Exercise the local review web server against an isolated demo ledger."""
import contextlib
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import demo
import ledger

HERE = Path(__file__).resolve().parent

class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "review test.sqlite3"
        with contextlib.closing(ledger.connect(self.path)) as db:
            demo.load(db)
            self.first, self.second = ledger.candidates(db, "demo", "P01-01")
            self.other = ledger.candidates(db, "demo", "P01-02")[0]
            with ledger.write(db):
                private = ledger.register(db, "other", "P01-01", "local", "0099", 1)
                data = demo.png((9,10,11))
                self.private_sha = hashlib.sha256(data).hexdigest()
                ledger.receive(db, private, "one", (self.private_sha,"png",240,160,data))
            self.private = private

    def start(self, *args):
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "review.py"),
                                 "--db", str(self.path), "--project", "demo", "--port", "0", *args],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        return proc.stdout.readline().strip().rstrip("/")

    def stop(self, proc):
        proc.terminate()
        proc.communicate(timeout=5)

    def form(self, token, candidate, panel="P01-01"):
        r = candidate["receipts"][0]
        return dict(token=token, slot=panel, job=r["job"], output=r["output"])

    def post(self, root, form, origin=None):
        headers = {} if origin is None else {"Origin": origin}
        return urlopen(Request(root+"/adopt", urlencode(form).encode("ascii"), headers), timeout=5)

    def picked(self):
        with contextlib.closing(ledger.connect(self.path)) as db:
            return [c["sha"] for c in ledger.candidates(db,"demo","P01-01") if c["adopted"]]

    def test_read_only_default_and_original_bytes(self):
        root = self.start()
        with urlopen(root, timeout=5) as response:
            body = response.read().decode()
        self.assertIn("閲覧専用", body)
        self.assertIn("P01-02・不足 1", body)
        self.assertNotIn('action="/adopt"', body)
        with urlopen(root+"/asset/"+self.first["sha"], timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
            with contextlib.closing(ledger.connect(self.path)) as db:
                expected = db.execute("SELECT data FROM assets WHERE sha=?", (self.first["sha"],)).fetchone()[0]
            self.assertEqual(response.read(), expected)
        with self.assertRaises(HTTPError) as e:
            urlopen(root+"/asset/"+self.private_sha, timeout=5)
        self.assertEqual(e.exception.code,404)
        with self.assertRaises(HTTPError) as e:
            self.post(root, self.form("bad", self.first), root)
        self.assertEqual(e.exception.code,403)
        self.assertEqual(self.picked(),[])

    def test_adoption_same_origin_and_panel_only(self):
        root = self.start("--allow-adopt")
        with urlopen(root, timeout=5) as response:
            body = response.read().decode()
        token = re.search(r'name="token" value="([^"]+)"', body)[1]
        for form, origin, status in (
            (self.form(token,self.first), "https://elsewhere.invalid", 403),
            (self.form(token,self.first), None, 403),
            (self.form("not-the-token",self.first), root, 403),
            (self.form(token,self.other), root, 400),
            (dict(token=token,slot="P01-01",job=self.private,output="one"), root, 400),
        ):
            with self.assertRaises(HTTPError) as e:
                self.post(root, form, origin)
            self.assertEqual(e.exception.code,status)
        self.assertEqual(self.picked(),[])
        for candidate in (self.first,self.second):
            with self.post(root,self.form(token,candidate),root) as response:
                self.assertTrue(response.geturl().endswith("?slot=P01-01"))
                self.assertIn("採用中",response.read().decode())
            self.assertEqual(self.picked(),[candidate["sha"]])

if __name__ == "__main__":
    unittest.main()
