"""Populate a ledger with synthetic examples; does not generate art or access a network."""
import argparse
import contextlib
import hashlib
import struct
import zlib
import ledger

def png(rgb, width=240, height=160):
    def chunk(kind, data):
        return (struct.pack(">I",len(data)) + kind + data
                + struct.pack(">I",zlib.crc32(kind+data)))
    raw = b"".join(b"\0" + b"".join(bytes(rgb if (x // 40 + y // 40) % 2
                                           else (240,235,225)) for x in range(width))
                   for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,2,0,0,0))
            + chunk(b"IDAT",zlib.compress(raw)) + chunk(b"IEND",b""))

def load(db):
    with ledger.write(db):
        one=ledger.register(db,"demo","P01-01","synthetic","0001",2)
        two=ledger.register(db,"demo","P01-02","synthetic","0002",2)
        for job,output,color in ((two,"one",(66,124,121)),(one,"one",(121,83,102)),
                                 (one,"two",(90,106,151))):
            data=png(color)
            ledger.receive(db,job,output,(hashlib.sha256(data).hexdigest(),"png",240,160,data))
    return ledger.status(db,"demo")

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True)
    with contextlib.closing(ledger.connect(parser.parse_args().db)) as connection:
        print(ledger.json.dumps(load(connection),indent=2))
