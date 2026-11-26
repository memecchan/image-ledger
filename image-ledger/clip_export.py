"""Local page confirmation to native CLIP STUDIO format."""
import hashlib
import io
import json
import re
import tempfile
import threading
from pathlib import Path

import ledger

def require(ok, why):
    if not ok:
        raise ValueError(why)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def serial(value):
    return json.dumps(value, sort_keys=True, separators=(",",":"), ensure_ascii=True).encode("ascii")

def keys(item, required, optional=()):
    require(isinstance(item, dict) and set(required)<=item.keys()<=set(required)|set(optional),
            "Unsupported or missing layout fields; see CLIP-SETUP.md")

def size(v):
    return isinstance(v,list) and len(v)==2 and all(type(x) is int and 1<=x<=8192 for x in v) and v[0]*v[1]<=25_000_000

class Export:
    def __init__(self, layout, template, out, project):
        self.project=project
        self.template=Path(template).absolute()
        self.out=Path(out).absolute()
        self.lock=threading.Lock()
        self.template_sha=digest(ledger.read_file(self.template,64*1024*1024))
        data=json.loads(ledger.read_file(Path(layout).absolute(),ledger.MAX_JSON).decode("utf-8"),object_pairs_hook=ledger.unique)
        keys(data,("schema","project","pages"))
        require(data["schema"]=="image-ledger-clip/1" and data["project"]==project,
                "CLIP layout schema or project differs")
        require(isinstance(data["pages"],dict) and data["pages"], "No pages configured")
        self.pages=data["pages"]
        for page,spec in self.pages.items():
            require(re.fullmatch(r"P[0-9]{1,5}",page) and int(page[1:])>0,"Invalid page ID")
            self.validate(spec)

    def validate(self,spec):
        keys(spec,("canvas","panels"),("base",))
        c=spec["canvas"]
        keys(c,("width","height","dpi"))
        require(size([c["width"],c["height"]]) and type(c["dpi"]) is int and 1<=c["dpi"]<=2400,"Invalid canvas")
        require(spec.get("base","white") in ("white","black"),"Invalid page base")
        require(isinstance(spec["panels"],list) and 1<=len(spec["panels"])<=32,"Invalid panel list")
        used=set()
        framed=False
        for p in spec["panels"]:
            keys(p,("slot","polygon","offset"),("size","border_px"))
            slot=ledger.ident(p["slot"])
            require(slot not in used,"Duplicate panel")
            used.add(slot)
            require(isinstance(p["offset"],list) and len(p["offset"])==2 and
                    all(type(x) is int and abs(x)<=16384 for x in p["offset"]),"Invalid artwork offset")
            if "size" in p:
                require(size(p["size"]),"Invalid artwork display size")
            poly=p["polygon"]
            if poly is None:
                require("border_px" not in p,"Frameless panel cannot have a border")
                continue
            framed=True
            require(isinstance(poly,list) and len(poly)==4 and all(
                isinstance(q,list) and len(q)==2 and all(type(x) is int and abs(x)<=16384 for x in q)
                for q in poly),"Expected four frame corners")
            for i in range(4):
                a,b,c=poly[i],poly[(i+1)%4],poly[(i+2)%4]
                require((b[0]-a[0])*(c[1]-b[1])-(b[1]-a[1])*(c[0]-b[0])>0,
                        "Frame must be a clockwise convex quadrilateral")
            border=p.get("border_px",4)
            require(type(border) is int and 1<=border<=100,"Invalid border width")
        require(framed,"At least one native frame is required")

    def snapshot(self,db,page,assets=False):
        require(page in self.pages,"Unknown page")
        spec=self.pages[page]
        records=[]
        data=[]
        total=0
        pixels=0
        for p in spec["panels"]:
            fields="a.sha,a.width,a.height,length(a.data),j.id,r.output"
            if assets:
                fields+=",a.data"
            row=db.execute(f"""SELECT {fields} FROM picks k JOIN jobs j
                ON k.job=j.id AND k.project=j.project AND k.slot=j.slot
                JOIN receipts r ON r.job=k.job AND r.output=k.output
                JOIN assets a ON a.sha=r.sha WHERE k.project=? AND k.slot=?""",
                (self.project,p["slot"])).fetchone()
            if row is None:
                records.append([p["slot"],None])
                continue
            require(size([row[1],row[2]]) and 0<row[3]<=ledger.MAX_IMAGE,"Selected image is too large")
            total+=row[3]
            pixels+=row[1]*row[2]+(p['size'][0]*p['size'][1] if 'size' in p else 0)
            require(pixels<=72_000_000, "Selected page has too many pixels")
            require(total<=192*1024*1024,"Selected page assets are too large")
            records.append([p["slot"],row[0],row[4],row[5]])
            if assets:
                require(digest(row[6])==row[0],"Selected image checksum differs")
                data.append(row[6])
        stamp=digest(serial([self.project,page,spec,self.template_sha,records]))
        missing=[r[0] for r in records if r[1] is None]
        return stamp,records,missing,data

    def destination(self,page,stamp):
        # Include the full digest to make published revisions independent.
        return self.out / ('project-'+digest(self.project.encode())[:16]) / (page+"-"+stamp) / (page+".clip")

    def confirm(self,db,page,expected):
        db.execute("BEGIN")
        try:
            stamp,records,missing,data=self.snapshot(db,page,assets=True)
        finally:
            db.rollback()
        require(not missing,"Missing selections: "+", ".join(missing))
        require(stamp==expected,"Selections changed. Reload and confirm again.")
        dest=self.destination(page,stamp)
        with self.lock:
            if dest.is_file():
                return dest
            self.build(page,stamp,records,data,dest)
        return dest

    def build(self,page,stamp,records,data,dest):
        from PIL import Image
        from layered_writer import build
        spec=self.pages[page]
        canvas=spec["canvas"]
        dest.parent.parent.mkdir(parents=True,exist_ok=True)
        # All outputs are staged together. An incomplete build never becomes a revision.
        with tempfile.TemporaryDirectory(prefix=".clip-stage-",dir=dest.parent.parent) as tmp:
            stage=Path(tmp)
            out=stage/"ready"
            out.mkdir()
            template=stage/"template.clip"
            raw=ledger.read_file(self.template,64*1024*1024)
            require(digest(raw)==self.template_sha,"Template changed; restart the reviewer")
            template.write_bytes(raw)
            ir={"schema":"ss1p-layered/1","generation_policy":"no_redraw","page":page,
                "canvas":canvas,"assets":{},"native_frames":[],"root_layers_bottom_first":[],
                "archive_assets_bottom_first":[]}
            def add(name,img,offset,visible=True):
                fn=name+".png"
                target=stage/fn
                img.save(target)
                ir["assets"][name]={"name":name,"file":fn,"size":list(img.size),"offset":offset,
                    "visible":visible,"png_sha256":digest(target.read_bytes()),"rgba_sha256":digest(img.tobytes())}
            def base(name,wh,offset,color):
                add(name,Image.new("RGBA",wh,color),offset)
            order=ir["root_layers_bottom_first"]
            base("Page-base",[canvas["width"],canvas["height"]],[0,0],spec.get("base","white"))
            order.append("Page-base")
            under,frames=[],[]
            for i,(p,raw) in enumerate(zip(spec["panels"],data),1):
                name="Panel-%02d"%i
                with Image.open(io.BytesIO(raw)) as src:
                    require(getattr(src,"n_frames",1)==1 and size(list(src.size)),"Unsupported image")
                    art=src.convert("RGBA")
                off=p["offset"]
                if "size" in p and p["size"]!=list(art.size):
                    add(name+"-original",art,[0,0],False)
                    ir["archive_assets_bottom_first"].append(name+"-original")
                    art=art.resize(p["size"],Image.Resampling.LANCZOS)
                add(name+"-art",art,off)
                poly=p["polygon"]
                if poly is None:
                    under.append(name+"-art")
                    continue
                x0,x1=min(q[0] for q in poly),max(q[0] for q in poly)
                y0,y1=min(q[1] for q in poly),max(q[1] for q in poly)
                require(size([x1-x0,y1-y0]),"Panel is too large")
                base(name+"-white",[x1-x0,y1-y0],[x0,y0],"white")
                frames.append(name)
                ir["native_frames"].append({"id":name,"polygon_page_px":poly,
                    "native_border":{"width_px":p.get("border_px",4)},
                    "children_bottom_first":[name+"-white",name+"-art"]})
            order.extend(under+frames)
            layout=stage/"writer-layout.json"
            layout.write_bytes(serial(ir))
            report=build(template,layout,out/dest.name)
            require(report["native_frame_count"]==len(frames),"Frame count differs")
            # Keep the receipt path portable and do not copy the donor/Input PNGs.
            audit=out/(page+".audit.json")
            (out/"confirmation.json").write_bytes(serial({"schema":"image-ledger-clip-confirmation/1",
                "snapshot":stamp,"project":self.project,"page":page,"layout":spec,
                "selections":records,"clip_sha256":report["sha256"],"native_frames":len(frames)}))
            report["output"]=dest.name
            report["structural_audit"]["path"]=dest.name
            audit.write_bytes(serial(report))
            out.rename(dest.parent)

