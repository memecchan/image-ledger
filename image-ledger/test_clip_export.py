"""Run native HTTP integration with IMAGE_LEDGER_CLIP_TEMPLATE (1056x1489, 300 dpi)."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import ledger
import demo

TEMPLATE=os.getenv("IMAGE_LEDGER_CLIP_TEMPLATE")

@unittest.skipUnless(TEMPLATE,"requires a local CLIP template")
class ClipReviewTest(unittest.TestCase):
    def test_confirm_real_native_roundtrip(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            db_path=root/"test.db"
            layout=root/"pages.json"
            output=root/"outputs"
            template=Path(TEMPLATE).resolve()
            template_sha=hashlib.sha256(template.read_bytes()).hexdigest()
            with contextlib.closing(ledger.connect(db_path)) as db:
                demo.load(db)
            layout.write_text(json.dumps({"schema":"image-ledger-clip/1","project":"demo",
                "pages":{"P01":{"canvas":{"width":1056,"height":1489,"dpi":300},"panels":[
                    {"slot":"P01-01","polygon":[[110,120],[390,125],[380,320],[100,310]],
                     "offset":[100,116],"size":[300,200]},
                    {"slot":"P01-02","polygon":None,"offset":[200,460]}]}}}))
            p=subprocess.Popen([sys.executable,"-B",str(Path(__file__).with_name("review.py")),
                "--db",str(db_path),"--project","demo","--port","0","--allow-adopt",
                "--clip-layout",str(layout),"--clip-template",str(template),"--clip-out",str(output)],
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                url=p.stdout.readline().strip().rstrip("/")
                if not url:
                    self.fail(p.communicate(timeout=10)[1])
                def body():
                    with urlopen(url,timeout=10) as r:
                        return r.read().decode("utf8")
                def form(s):
                    return dict(token=re.search('name="token" value="([^"]+)"',s)[1],
                        page="P01",snapshot=re.search('name="snapshot" value="([^"]+)"',s)[1])
                def post(fields, origin):
                    return urlopen(Request(url+"/confirm-clip",urlencode(fields).encode(),
                        {"Origin":origin}),timeout=45)
                with contextlib.closing(ledger.connect(db_path)) as db:
                    rows=ledger.candidates(db,"demo","P01-01")
                    def pick(slot,c):
                        rec=c["receipts"][0]
                        ledger.adopt(db,"demo",slot,rec["job"],rec["output"])
                    self.assertNotIn('action="/confirm-clip"',body())
                    pick("P01-01",rows[0])
                    self.assertNotIn('action="/confirm-clip"',body())
                    pick("P01-02",ledger.candidates(db,"demo","P01-02")[0])
                    old=form(body())
                    pick("P01-01",rows[1])
                    current=form(body())
                    for fields,origin,code in [(current,"https://elsewhere.invalid",403),(old,url,409)]:
                        with self.assertRaises(HTTPError) as e:
                            post(fields,origin)
                        self.assertEqual(e.exception.code,code)
                    self.assertFalse(output.exists())
                    with post(current,url) as result:
                        content=result.read()
                        self.assertTrue(content.startswith(b"CSFCHUNK"))
                        self.assertIn('filename="P01.clip"',result.headers["Content-Disposition"])
                    f,=output.rglob("*.clip")
                    self.assertEqual(f.read_bytes(),content)
                    conf=json.loads(f.with_name("confirmation.json").read_bytes())
                    self.assertEqual(conf["selections"][0][1],rows[1]["sha"])
                    self.assertEqual(conf["native_frames"],1)
                    audit=json.loads(f.with_suffix(".audit.json").read_bytes())
                    self.assertEqual(audit["structural_audit"]["errors"],[])
                    by_name={x["asset"]:x for x in audit["pixel_roundtrip"]}
                    self.assertEqual(by_name["Panel-01-art"]["offset"],[100,116])
                    self.assertFalse(by_name["Panel-01-original"]["visible"])
                    self.assertTrue(by_name["Panel-02-art"]["exact_prepared_rgba"])
                    self.assertEqual(hashlib.sha256(template.read_bytes()).hexdigest(),template_sha)
                    with post(current,url) as result:
                        self.assertEqual(result.read(),content)
                    self.assertEqual(list(output.rglob("*.clip")),[f])
            finally:
                p.terminate()
                p.communicate(timeout=5)

