"""Publish locally saved PNG/WebP files for the image-ledger watcher."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

import ledger

OUTPUT_ID = re.compile(r"[A-Za-z0-9_-]{1,120}\Z")
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\Z", re.I)

def plain_dir(path):
    path = Path(path).absolute()
    for node in (path, *path.parents):
        info = node.lstat()
        ledger.require(stat.S_ISDIR(info.st_mode) and
                       not getattr(info,"st_file_attributes",0) & 0x400,
                       "use an ordinary directory with no links")
    return path

def publish(root, project, panel, source, task, images, seeds=()):
    root = plain_dir(root)
    project,panel,source,task = map(ledger.ident,(project,panel,source,task))
    ledger.require(0 < len(images) <= 100,"provide 1 to 100 images")
    names = [name for name,_ in images]
    ledger.require(len(set(n.casefold() for n in names)) == len(names)
                   and all(OUTPUT_ID.fullmatch(n) and not RESERVED.fullmatch(n) for n in names),
                   "output IDs must be unique safe filenames")
    seed_map = dict(seeds)
    ledger.require(len(seed_map)==len(seeds) and seed_map.keys() <= set(names),
                   "each seed must refer to a unique output ID")
    for seed in seed_map.values():
        ledger.ident(seed)

    staging = root / ".ledger-staging"
    staging.mkdir(exist_ok=True)
    plain_dir(staging)
    with tempfile.TemporaryDirectory(prefix="stage-",dir=staging) as temp:
        bundle = Path(temp) / "bundle"
        bundle.mkdir()
        receipts=[]
        for name,path in sorted(images,key=lambda item:item[0]):
            sha,media,w,h,data=ledger.load_asset(path)
            with (bundle / (name+"."+media)).open("xb") as f:
                f.write(data)
            item=dict(id=name,format=media,width=w,height=h,sha256=sha,bytes=len(data))
            if name in seed_map:
                item["seed"]=seed_map[name]
            receipts.append(item)
        manifest = dict(schema="image-ledger-receipts/1",project=project,source=source,
                        taskId=task,panelId=panel,receipts=receipts)
        encoded=(json.dumps(manifest,sort_keys=True,ensure_ascii=True,separators=(",",":"))+"\n").encode("utf-8")
        (bundle/"receipt.json").write_bytes(encoded)
        final=root/("batch-"+hashlib.sha256(encoded).hexdigest())
        try:
            os.rename(bundle,final)
        except OSError:
            # If a concurrent publisher won, verify what is already there.
            if not final.exists():
                raise
            plain_dir(final)
            ledger.require(ledger.read_file(final/"receipt.json",ledger.MAX_JSON)==encoded,
                           "existing batch does not match")
            for item in receipts:
                ledger.load_asset(final/(item["id"]+"."+item["format"]),item["sha256"],
                                  item["bytes"],(item["width"],item["height"]))
            published=False
        else:
            published=True
        return {"manifest":str(final/"receipt.json"),"published":published,"images":len(receipts)}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("root","project","panel","source","task"):
        p.add_argument("--"+name,required=True)
    p.add_argument("--image",nargs=2,metavar=("ID","PATH"),action="append",required=True)
    p.add_argument("--seed",nargs=2,metavar=("ID","SEED"),action="append",default=[])
    a=p.parse_args()
    print(json.dumps(publish(a.root,a.project,a.panel,a.source,a.task,a.image,a.seed),ensure_ascii=True))

if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError) as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(1)
