"""Experimental native-frame .clip writer using a user-created frame template.

Preserves template-owned structure and shared brushes. Takes generic layout IR.
Never imports upstream code and never changes template or PNG inputs.
"""
from __future__ import annotations
import argparse
import io
import json
import math
from pathlib import Path
import struct
import uuid

from PIL import Image, ImageDraw
import numpy as np
from clip_pipeline import (ClipContainer, FormatError, Reader, audit_clip,
    decode_rgba_blocks, encode_rgba_blocks, external_id, named, parse_attribute,
    quote, raster_attribute_from_template, require, sha, table_rows, u32, u64,
    vector_objects)


class TemplateEditor:
    def __init__(self, path):
        self.template_path = Path(path)
        self.container = ClipContainer.open(path)
        self.db = self.container.database()
        self.external = dict(self.container.external)
        self.tables = [r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        self.source_rows = {t: table_rows(self.db, t) for t in self.tables}
        self.layer_owned = [t for t in self.tables if any(r[1] == "LayerId" for r in
                          self.db.execute("PRAGMA table_info(" + quote(t) + ")"))]
        self.links = {(r["TableName"], r["LabelName"]): r["LinkTable"]
                      for r in self.source_rows["ParamScheme"] if r.get("LinkTable")}
        self.external_columns = {(r["TableName"], r["ColumnName"])
                                 for r in self.source_rows["ExternalTableAndColumnName"]}
        self.maps = []
        self.clone_origins = {}

    def row(self, table, main_id):
        result = self.db.execute("SELECT * FROM " + quote(table) + " WHERE MainId=?", (main_id,)).fetchone()
        require(result is not None, f"Missing {table} {main_id}")
        return dict(result)

    def update(self, table, main_id, **values):
        sql = "UPDATE " + quote(table) + " SET " + ",".join(quote(k) + "=?" for k in values) + " WHERE MainId=?"
        require(self.db.execute(sql, (*values.values(), main_id)).rowcount == 1, "Update target missing")

    def allocate(self, table):
        row = self.db.execute("SELECT MaxIndex FROM ElemScheme WHERE TableName=?", (table,)).fetchone()
        require(row is not None, "Unregistered table " + table)
        largest = self.db.execute("SELECT coalesce(max(MainId),0) FROM " + quote(table)).fetchone()[0]
        new_id = max(row[0] or 0, largest) + 1
        self.db.execute("UPDATE ElemScheme SET MaxIndex=? WHERE TableName=?", (new_id, table))
        return new_id

    def clone_layers(self, layer_ids):
        """Clone an in-file owned subgraph. Shared brush tables remain in place."""
        selected = {"Layer": [r for r in self.source_rows["Layer"] if r["MainId"] in layer_ids]}
        for table in self.layer_owned:
            selected[table] = [r for r in self.source_rows[table] if r.get("LayerId") in layer_ids]
        mapping = {(table, row["MainId"]): self.allocate(table)
                   for table, rows in selected.items() for row in rows}
        for old_id in layer_ids:
            self.clone_origins[mapping["Layer", old_id]] = old_id
        ext_mapping = {}
        for table, rows in selected.items():
            for original in rows:
                row = {k: v for k, v in original.items() if k != "_PW_ID"}
                row["MainId"] = mapping[table, original["MainId"]]
                for column, value in list(row.items()):
                    if column == "MainId":
                        continue
                    target = self.links.get((table, column))
                    if column == "LayerId":
                        target = "Layer"
                    elif table == "Layer" and column in ("LayerNextIndex", "LayerFirstChildIndex"):
                        target = "Layer"
                    elif column == "NextIndex" and table == "MipmapInfo":
                        target = "MipmapInfo"
                    if target and value not in (0, None) and (target, value) in mapping:
                        row[column] = mapping[target, value]
                    elif table == "Layer" and column in ("LayerNextIndex", "LayerFirstChildIndex"):
                        row[column] = 0
                    if (table, column) in self.external_columns and external_id(value):
                        old_id = external_id(value)
                        if old_id not in ext_mapping:
                            new_id = "extrnlid" + uuid.uuid4().hex.upper()
                            ext_mapping[old_id] = new_id
                            if old_id in self.external:
                                self.external[new_id] = self.external[old_id]
                        row[column] = ext_mapping[old_id].encode("ascii")
                    if column == "LayerUuid":
                        row[column] = str(uuid.uuid4())
                columns = list(row)
                self.db.execute("INSERT INTO " + quote(table) + " (" + ",".join(map(quote, columns))
                                + ") VALUES (" + ",".join("?" for _ in columns) + ")", list(row.values()))
        self.maps.append({"layers": {str(i): mapping["Layer", i] for i in layer_ids},
                          "rows_cloned": len(mapping), "external_ids_allocated": len(ext_mapping)})
        return {i: mapping["Layer", i] for i in layer_ids}

    def drop_original_layers(self, layer_ids):
        marks = ",".join("?" for _ in layer_ids)
        for table in self.layer_owned:
            self.db.execute("DELETE FROM " + quote(table) + " WHERE LayerId IN (" + marks + ")", layer_ids)
        self.db.execute("DELETE FROM Layer WHERE MainId IN (" + marks + ")", layer_ids)

    def set_external(self, table, row_id, column, data):
        row = self.row(table, row_id)
        eid = external_id(row.get(column))
        if not eid:
            eid = "extrnlid" + uuid.uuid4().hex.upper()
            self.update(table, row_id, **{column: eid.encode("ascii")})
        self.external[eid] = data

    def clear_frame_cache(self, layer_id):
        for row in table_rows(self.db, "Offscreen"):
            if row["LayerId"] != layer_id:
                continue
            eid = external_id(row["BlockData"])
            self.external.pop(eid, None)
            sections = parse_attribute(row["Attribute"])
            parameter = sections["Parameter"]
            count = parameter[2] * parameter[3]
            sections["BlockSize"] = [12, count, 4] + [104] * count
            payloads = [named(label) + u32(*sections[label]) for label in ("Parameter", "InitColor", "BlockSize")]
            attr = u32(16, *(len(p) for p in payloads)) + b"".join(payloads)
            self.update("Offscreen", row["MainId"], Attribute=attr)

    def set_raster(self, layer_id, image, offset, name, visible=True):
        layer = self.row("Layer", layer_id)
        require(layer["LayerType"] == 1 and not layer["LayerFolder"], "Raster donor must be a plain color raster")
        self.update("Layer", layer_id, LayerName=name, LayerVisibility=1 if visible else 0,
                    LayerSelect=0, LayerOffsetX=offset[0], LayerOffsetY=offset[1],
                    LayerRenderOffscrOffsetX=0, LayerRenderOffscrOffsetY=0,
                    LayerNextIndex=0, LayerFirstChildIndex=0)
        mipmap = self.row("Mipmap", layer["LayerRenderMipmap"])
        node, current = mipmap["BaseMipmapInfo"], image.copy()
        seen = []
        while node:
            require(node not in seen, "Mipmap cycle")
            seen.append(node)
            info = self.row("MipmapInfo", node)
            off = self.row("Offscreen", info["Offscreen"])
            payload, sizes = encode_rgba_blocks(current)
            attr = raster_attribute_from_template(off["Attribute"], *current.size, sizes)
            self.update("Offscreen", off["MainId"], Attribute=attr)
            self.set_external("Offscreen", off["MainId"], "BlockData", payload)
            node = info["NextIndex"]
            if node:
                # Derived display cache only. Original base RGBA remains exact.
                next_size = (max(1, current.width // 2), max(1, current.height // 2))
                current = current.convert("RGBa").resize(next_size, Image.Resampling.BOX).convert("RGBA")
        require(len(seen) == mipmap["MipmapCount"], "Mipmap level count mismatch")
        thumbnail = self.row("LayerThumbnail", layer["LayerRenderThumbnail"])
        off = self.row("Offscreen", thumbnail["ThumbnailOffscreen"])
        # A cache image with the original canvas placement, not artwork editing.
        canvas = table_rows(self.db, "Canvas")[0]
        page = Image.new("RGBA", (round(canvas["CanvasWidth"]), round(canvas["CanvasHeight"])))
        page.paste(image, tuple(offset))
        page.thumbnail((512, 512), Image.Resampling.BOX)
        thumb = Image.new("RGBA", (512, 512))
        thumb.paste(page, ((512-page.width)//2, (512-page.height)//2))
        payload, sizes = encode_rgba_blocks(thumb)
        self.update("Offscreen", off["MainId"], Attribute=raster_attribute_from_template(off["Attribute"], 512, 512, sizes))
        self.set_external("Offscreen", off["MainId"], "BlockData", payload)
        refresh = {k: (v or 0) + 1 for k, v in thumbnail.items() if "NeedRefresh" in k}
        refresh.update(ThumbnailFixMode=-1, ThumbnailDrewMode=0)
        self.update("LayerThumbnail", thumbnail["MainId"], **refresh)

    def set_frame_polygon(self, layer_id, polygon, width_px=2.0):
        layer = self.row("Layer", layer_id)
        vector = self.row("VectorObjectList", layer["VectorNormalBalloonIndex"])
        eid = external_id(vector["VectorData"])
        data = self.external[eid]
        objects = vector_objects(data)
        require(len(objects) == 1 and objects[0]["shape_kind"] == 0x410, "Need a single native frame donor")
        obj = objects[0]
        require(obj["header_size"] in (96, 100) and obj["point_size"] == 88,
                "Unsupported frame donor variant")
        require(obj["flags"] == 0x1118, "Only straight closed native frame paths are supported")
        require(len(polygon) == len(obj["points"]) == 4, "This writer supports four-corner frames")
        require(all(len(p) == 2 and all(math.isfinite(v) for v in p) for p in polygon), "Invalid frame coordinates")
        for i in range(4):
            p, q, r = polygon[i], polygon[(i+1)%4], polygon[(i+2)%4]
            require((q[0]-p[0])*(r[1]-q[1])-(q[1]-p[1])*(r[0]-q[0]) > 0,
                    "Only strictly convex clockwise quadrilaterals are supported")
        require(0 < width_px <= 100, "Invalid frame line width")
        area = sum(polygon[i][0]*polygon[(i+1)%4][1] - polygon[(i+1)%4][0]*polygon[i][1] for i in range(4))
        require(area > 0, "Expected clockwise polygon in page y-down coordinates")
        radius = width_px / 2
        normals = []
        for i, point in enumerate(polygon):
            other = polygon[(i+1)%4]
            dx, dy = other[0]-point[0], other[1]-point[1]
            length = math.hypot(dx, dy)
            require(length > 0, "Zero length frame edge")
            normals.append((dy/length, -dx/length))
        miter = []
        for i in range(4):
            nx, ny = normals[i-1][0]+normals[i][0], normals[i-1][1]+normals[i][1]
            norm = math.hypot(nx, ny)
            require(norm > 0, "Degenerate frame corner")
            nx, ny = nx/norm, ny/norm
            divisor = nx*normals[i][0]+ny*normals[i][1]
            require(divisor > .1, "Sharp or concave frame unsupported")
            miter.append((radius/divisor, nx, ny))
        # Preserve unknown header fields, including the iPad sample's +72 word.
        header_size = obj["header_size"]
        header = bytearray(data[8:8+header_size])
        width_offset = 88 if header_size == 100 else 84
        struct.pack_into(">d", header, width_offset, radius)
        xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
        margin = max(m[0] for m in miter) + 2
        bounds = (math.floor(min(xs)-margin), math.floor(min(ys)-margin),
                  math.ceil(max(xs)+margin), math.ceil(max(ys)+margin))
        struct.pack_into(">4i", header, 24, *bounds)
        points = []
        for i, point in enumerate(polygon):
            raw = bytearray(data[8+header_size+i*88:8+header_size+(i+1)*88])
            struct.pack_into(">dd", raw, 0, *point)
            # Conservative culling bounds, with the exact path in x/y unchanged.
            struct.pack_into(">4i", raw, 16, *bounds)
            struct.pack_into(">3f", raw, 64, *miter[i])
            points.append(bytes(raw))
        body = bytes(header) + b"".join(points)
        self.external[eid] = u32(0, len(body)) + body
        self.clear_frame_cache(layer_id)

    def update_last_state(self):
        """Refresh the sample's 32-byte LayerComp snapshot, preserving flags.

        Observed in this template: u32(8,count), records of size32 containing
        a 16-byte UUID, a layer-kind state flag and a trailing zero word.
        No other LayerComp binary layout is accepted.
        """
        rows = table_rows(self.db, "LayerComp")
        require(len(rows) <= 1, "Multi-comp templates are out of scope")
        if not rows:
            return
        old = rows[0]["CompLayerInfo"]
        reader = Reader(old)
        require(reader.integer() == 8, "Unknown LayerComp header")
        count = reader.integer()
        require(len(old) == 8 + count*32, "Unknown LayerComp size")
        states = {}
        for _ in range(count):
            require(reader.integer() == 32 and reader.integer() == 16, "Unknown LayerComp record")
            identity = reader.take(16)
            states[identity] = (reader.integer(), reader.integer())
        original_layers = {r["MainId"]: r for r in self.source_rows["Layer"]}
        folder_state = None
        for row in original_layers.values():
            identity = bytes.fromhex(row["LayerUuid"].replace("-", ""))
            if row["LayerType"] != 256 and row["LayerFolder"] & 1 and identity in states:
                folder_state = states[identity]
        records = []
        for layer in table_rows(self.db, "Layer"):
            if layer["LayerType"] == 256:
                continue
            origin = original_layers[self.clone_origins.get(layer["MainId"], layer["MainId"])]
            original_identity = bytes.fromhex(origin["LayerUuid"].replace("-", ""))
            state = states.get(original_identity, folder_state if layer["LayerFolder"] & 1 else None)
            require(state is not None, "No LayerComp state donor for cloned layer")
            flags, trailing_word = state
            if not layer["LayerVisibility"] & 1:
                flags &= ~1
            identity = bytes.fromhex(layer["LayerUuid"].replace("-", ""))
            require(len(identity) == 16, "Invalid layer UUID")
            records.append(u32(32, 16) + identity + u32(flags, trailing_word))
        self.update("LayerComp", rows[0]["MainId"], CompLayerInfo=u32(8, len(records)) + b"".join(records),
                    CompUuid=uuid.uuid4().bytes)

    def emit(self):
        # Keep only payloads still referenced, including shared brush resources.
        referenced = set()
        for table, column in self.external_columns:
            if table not in self.tables:
                continue
            for row in table_rows(self.db, table):
                eid = external_id(row.get(column))
                if eid:
                    referenced.add(eid)
        external = {k: v for k, v in self.external.items() if k in referenced}
        self.db.execute("DELETE FROM ExternalChunk")
        self.db.execute("DELETE FROM RemovedExternal")
        chunks = [(b"CHNKHead", b"\0"*40)]
        position = 80
        for eid, payload in external.items():
            self.db.execute("INSERT INTO ExternalChunk (ExternalID,Offset) VALUES (?,?)", (eid, position))
            chunk = u64(40) + eid.encode("ascii") + payload
            chunks.append((b"CHNKExta", chunk))
            position += 16 + len(chunk)
        # This first writer only accepts the known simple template container.
        require(all(tag in (b"CHNKHead", b"CHNKExta", b"CHNKSQLi", b"CHNKFoot")
                    for tag, _, _ in self.container.chunks), "Unknown container chunks need review")
        sql_position = position
        self.db.commit()
        chunks.extend([(b"CHNKSQLi", self.db.serialize()), (b"CHNKFoot", b"")])
        chunks[0] = (b"CHNKHead", u64(256, sql_position, 16) + uuid.uuid4().bytes)
        body = b"".join(tag + u64(len(payload)) + payload for tag, payload in chunks)
        return b"CSFCHUNK" + u64(24+len(body), 24) + body


def load_asset(ir_dir, asset):
    require(asset.get("opacity_u8",255) == 255 and asset.get("visible",True),
            "Only fully opaque, visible source layers are supported; pixel alpha remains unchanged")
    require(asset.get("blend_mode","normal") == "normal", "Only normal compositing is supported")
    path = (ir_dir / asset["file"]).resolve()
    require(sha(path.read_bytes()) == asset["png_sha256"], "Input PNG changed")
    with Image.open(path) as opened:
        require(opened.mode == "RGBA", "RGBA assets required")
        image = opened.copy()
    require(list(image.size) == asset["size"] and sha(image.tobytes()) == asset["rgba_sha256"], "Input RGBA changed")
    return image


def polygon_mask(points, size):
    """Pixel-center fill for the no-antialias donor; a rendering approximation."""
    xx, yy = np.meshgrid(np.arange(size[0], dtype=float) + .5,
                         np.arange(size[1], dtype=float) + .5)
    inside = np.zeros((size[1], size[0]), dtype=bool)
    for i, (x0, y0) in enumerate(points):
        x1, y1 = points[(i + 1) % len(points)]
        if y1 != y0:
            inside ^= ((y0 > yy) != (y1 > yy)) & (xx < (x1-x0)*(yy-y0)/(y1-y0)+x0)
    return inside


def native_render_proxy(ir, images):
    """Approximate CSP's visible tree, never used to alter stored source pixels."""
    size = (ir["canvas"]["width"], ir["canvas"]["height"])
    output = Image.new("RGBA", size)
    frames = {f["id"]: f for f in ir["native_frames"]}
    for item in ir["root_layers_bottom_first"]:
        page = Image.new("RGBA", size)
        if item not in frames:
            page.paste(images[item], tuple(ir["assets"][item]["offset"]))
        else:
            frame = frames[item]
            name = frame["art_asset"]
            page.paste(images[name], tuple(ir["assets"][name]["offset"]))
            polygon = frame["polygon_page_px"]
            pixels = np.array(page)
            pixels[:, :, 3] *= polygon_mask(polygon, size).astype(np.uint8)
            page = Image.fromarray(pixels)
            requested_width = frame.get("native_border", {}).get("width_px")
            radius = (2.0 if requested_width is None else requested_width) / 2
            normals = []
            for i, p in enumerate(polygon):
                q = polygon[(i+1)%len(polygon)]
                dx, dy = q[0]-p[0], q[1]-p[1]
                length = math.hypot(dx,dy)
                normals.append((dy/length,-dx/length))
            outer, inner = [], []
            for i, p in enumerate(polygon):
                nx, ny = normals[i-1][0]+normals[i][0], normals[i-1][1]+normals[i][1]
                divisor = nx*normals[i][0]+ny*normals[i][1]
                mx, my = radius*nx/divisor, radius*ny/divisor
                outer.append([p[0]+mx,p[1]+my]); inner.append([p[0]-mx,p[1]-my])
            stroke = polygon_mask(outer,size) & ~polygon_mask(inner,size)
            border = np.zeros((size[1],size[0],4),dtype=np.uint8)
            border[:,:,3] = stroke.astype(np.uint8)*255
            page = Image.alpha_composite(page,Image.fromarray(border))
        output = Image.alpha_composite(output,page)
    return output


def build(template_path, ir_path, output_path):
    template_path, ir_path, output_path = map(lambda p: Path(p).resolve(), (template_path, ir_path, output_path))
    require(output_path != template_path and not output_path.exists(), "Output must be a new file")
    source_audit = audit_clip(template_path)
    require(not source_audit["errors"] and not source_audit["warnings"], "Template audit has unresolved issues")
    donor = next((f for f in source_audit["native_frames"] if f["structurally_eligible_donor"]), None)
    require(donor is not None and len(source_audit["native_frames"]) == 1, "Need exactly one real native frame donor")
    ir = json.loads(ir_path.read_text())
    require(ir["generation_policy"] == "no_redraw", "Only no_redraw is implemented")
    frame_names = [f["id"] for f in ir["native_frames"]]
    root_names = ir["root_layers_bottom_first"]
    require(len(set(frame_names)) == len(frame_names) and len(set(root_names)) == len(root_names), "Duplicate layout identifiers")
    require(set(frame_names) <= set(root_names) and not set(frame_names) & set(ir["assets"]), "Frame/root identifiers conflict")
    mentioned_assets = [f[key] for f in ir["native_frames"] for key in ("art_asset","raster_border_backup")]
    mentioned_assets += [name for name in root_names if name not in frame_names]
    require(len(set(mentioned_assets)) == len(mentioned_assets) and set(mentioned_assets) == set(ir["assets"]), "Assets must each have exactly one layout placement")
    editor = TemplateEditor(template_path)
    canvas = table_rows(editor.db, "Canvas")[0]
    require(canvas["CanvasUnit"] == 0 and [canvas["CanvasWidth"],canvas["CanvasHeight"],canvas["CanvasResolution"]]
            == [ir["canvas"]["width"],ir["canvas"]["height"],ir["canvas"]["dpi"]], "Template canvas differs from layout")
    root_id, frame_id = canvas["CanvasRootFolder"], donor["layer_id"]
    source_layers = {r["MainId"]: r for r in editor.source_rows["Layer"]}
    descendants = []
    child = source_layers[frame_id]["LayerFirstChildIndex"]
    while child:
        require(child not in descendants, "Template child cycle")
        descendants.append(child)
        require(not source_layers[child]["LayerFirstChildIndex"], "Nested template children not supported")
        child = source_layers[child]["LayerNextIndex"]
    rasters = [i for i in descendants if source_layers[i]["LayerType"] == 1]
    require(len(rasters) == 1, "Need one raster inside donor frame")
    raster_id = rasters[0]
    frame_row = source_layers[frame_id]
    require(frame_row["LayerComposite"] == 0 and frame_row["LayerOpacity"] == 256,
            "Frame donor must use normal compositing at 100 percent")
    frame_vector = editor.row("VectorObjectList",frame_row["VectorNormalBalloonIndex"])
    frame_bytes = editor.external[external_id(frame_vector["VectorData"])]
    header_size = donor["native_objects"][0]["header_size"]
    shift = 4 if header_size == 100 else 0
    require(struct.unpack_from(">3I",frame_bytes,8+40) == (0,0,0), "Proxy supports black native borders only")
    brush_id = struct.unpack_from(">I",frame_bytes,8+76+shift)[0]
    brush = editor.row("BrushStyle",brush_id)
    require(brush["AntiAlias"] == 0 and not brush["PatternStyle"] and not brush["TexturePattern"],
            "Proxy currently requires a simple no-antialias native frame brush")
    source_subtree = [frame_id] + descendants
    require(set(source_layers) == {root_id, *source_subtree}, "Template has unrelated layers; do not discard them")
    assets = ir["assets"]
    images = {name: load_asset(ir_path.parent, asset) for name, asset in assets.items()}
    asset_layers, frame_layers = {}, {}
    # Root is an ordinary folder prototype when LayerType is changed to zero.
    archive_id = editor.clone_layers([root_id])[root_id]
    editor.update("Layer", archive_id, LayerType=0, LayerName="Original raster borders (hidden)",
                  LayerVisibility=0, LayerSelect=0, LayerFirstChildIndex=0, LayerNextIndex=0)
    archive_children = []
    for frame in ir["native_frames"]:
        copied = editor.clone_layers(source_subtree)
        native_id, art_id = copied[frame_id], copied[raster_id]
        frame_layers[frame["id"]] = native_id
        editor.update("Layer", native_id, LayerName=frame["id"] + " native frame", LayerSelect=0,
                      LayerVisibility=3, LayerNextIndex=0,LayerOffsetX=0,LayerOffsetY=0,
                      LayerRenderOffscrOffsetX=0,LayerRenderOffscrOffsetY=0,
                      LayerMaskOffsetX=0,LayerMaskOffsetY=0,LayerMaskOffscrOffsetX=0,LayerMaskOffscrOffsetY=0)
        # Retain native background fill child from CSP, but hide it so only the
        # user's ART plus root paper determine original artwork appearance.
        for old_id in descendants:
            if old_id != raster_id:
                editor.update("Layer", copied[old_id], LayerVisibility=0, LayerSelect=0)
        name = frame["art_asset"]
        editor.set_raster(art_id, images[name], assets[name]["offset"], name)
        # Reconnect retained children after the raster setter resets sibling.
        for i, old_id in enumerate(descendants):
            editor.update("Layer", copied[old_id], LayerNextIndex=copied[descendants[i+1]] if i+1<len(descendants) else 0)
        editor.update("Layer", native_id, LayerFirstChildIndex=copied[descendants[0]])
        requested_width = frame.get("native_border", {}).get("width_px")
        width = 2.0 if requested_width is None else requested_width
        editor.set_frame_polygon(native_id, frame["polygon_page_px"], width)
        asset_layers[name] = art_id
        backup_name = frame["raster_border_backup"]
        backup_id = editor.clone_layers([raster_id])[raster_id]
        editor.set_raster(backup_id, images[backup_name], assets[backup_name]["offset"], backup_name, False)
        asset_layers[backup_name] = backup_id
        archive_children.append(backup_id)
    for i, child_id in enumerate(archive_children):
        editor.update("Layer", child_id, LayerNextIndex=archive_children[i+1] if i+1<len(archive_children) else 0)
    editor.update("Layer", archive_id, LayerFirstChildIndex=archive_children[0] if archive_children else 0)
    root_order = [archive_id]
    for name in ir["root_layers_bottom_first"]:
        if name in frame_layers:
            root_order.append(frame_layers[name])
        else:
            require(name in assets, "Unknown root layer asset")
            layer_id = editor.clone_layers([raster_id])[raster_id]
            editor.set_raster(layer_id, images[name], assets[name]["offset"], name)
            asset_layers[name] = layer_id
            root_order.append(layer_id)
    editor.drop_original_layers(source_subtree)
    for i, layer_id in enumerate(root_order):
        editor.update("Layer", layer_id, LayerNextIndex=root_order[i+1] if i+1<len(root_order) else 0)
    editor.update("Layer", root_id, LayerFirstChildIndex=root_order[0])
    editor.update("Canvas", canvas["MainId"], CanvasCurrentLayer=root_order[-1])
    editor.db.execute("UPDATE Project SET ProjectName=?", (ir.get("page", "native_page"),))
    editor.update_last_state()
    # Build an honest predicted native preview, not a source-picture facade.
    # It remains an approximation until CSP itself renders the file.
    preview = Image.new("RGBA", (ir["canvas"]["width"], ir["canvas"]["height"]))
    for asset in sorted(assets.values(), key=lambda a:a["z"]):
        source = images[asset["name"]]
        layer_page = Image.new("RGBA", preview.size)
        layer_page.paste(source, tuple(asset["offset"]))
        preview = Image.alpha_composite(preview, layer_page)
    original_preview = preview
    preview = native_render_proxy(ir, images)
    png = io.BytesIO(); preview.save(png, format="PNG")
    p = table_rows(editor.db, "CanvasPreview")[0]
    editor.update("CanvasPreview", p["MainId"], ImageWidth=preview.width, ImageHeight=preview.height, ImageData=png.getvalue())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(output_path.with_suffix(".native_proxy.png"))
    original_preview.save(output_path.with_suffix(".source_srgb.png"))
    before, after = np.array(original_preview).astype(np.int16), np.array(preview).astype(np.int16)
    delta = np.abs(after-before)
    changed = np.any(delta != 0, axis=2)
    ys, xs = np.nonzero(changed)
    diff = np.zeros((*changed.shape,4),dtype=np.uint8)
    diff[:,:,0] = np.minimum(255,delta.max(axis=2)*5).astype(np.uint8)
    diff[:,:,3] = 255
    Image.fromarray(diff).save(output_path.with_suffix(".proxy_diff.png"))
    render_qa = {"status":"proxy_not_CSP_render", "changed_pixels":int(changed.sum()),
                 "max_channel_difference":int(delta.max()),
                 "mean_absolute_channel_difference":float(delta.mean()),
                 "changed_bbox_xyxy_exclusive": [int(xs.min()),int(ys.min()),int(xs.max()+1),int(ys.max()+1)] if len(xs) else None,
                 "causes":"Candidate native border geometry/width and live mask replacing raster border; stored ART RGBA is unchanged."}
    data = editor.emit()
    temporary_path = output_path.with_name(output_path.name + ".pending")
    with temporary_path.open("xb") as handle:
        handle.write(data)
    audit = audit_clip(temporary_path)
    audit["path"] = str(output_path)
    require(not audit["errors"] and not audit["warnings"], "Output static audit failed")
    require(len(audit["native_frames"]) == len(ir["native_frames"]) and all(f["structurally_eligible_donor"] for f in audit["native_frames"]),
            "Output missing native frame structures")
    rebuilt = ClipContainer(data)
    db = rebuilt.database()
    pixel_qa = []
    for name, layer_id in asset_layers.items():
        row = dict(db.execute("SELECT * FROM Layer WHERE MainId=?", (layer_id,)).fetchone())
        mip = dict(db.execute("SELECT * FROM Mipmap WHERE MainId=?", (row["LayerRenderMipmap"],)).fetchone())
        info = dict(db.execute("SELECT * FROM MipmapInfo WHERE MainId=?", (mip["BaseMipmapInfo"],)).fetchone())
        off = dict(db.execute("SELECT * FROM Offscreen WHERE MainId=?", (info["Offscreen"],)).fetchone())
        dims = parse_attribute(off["Attribute"])["Parameter"][:2]
        decoded, _ = decode_rgba_blocks(rebuilt.external[external_id(off["BlockData"])], *dims)
        same = decoded.tobytes() == images[name].tobytes()
        require(same and dims == assets[name]["size"], "Injected RGBA mismatch")
        require([row["LayerOffsetX"],row["LayerOffsetY"]] == assets[name]["offset"], "Injected offset mismatch")
        pixel_qa.append({"asset":name,"layer_id":layer_id,"dimensions":dims,"offset":assets[name]["offset"],
                         "rgba_sha256":sha(decoded.tobytes()),"exact":same})
    report = {"status":"experimental_native_clip_static_pass", "output":str(output_path),
              "sha256":sha(data),"bytes":len(data),"template_sha256":sha(editor.container.raw),
              "template_unchanged":sha(template_path.read_bytes())==sha(editor.container.raw),
              "native_frame_count":len(frame_layers),"asset_layers":asset_layers,
              "archive_folder_id":archive_id,"frame_layers":frame_layers,"pixel_roundtrip":pixel_qa,
              "structural_audit":audit,"csp_open_and_edit_verified":False,
              "render_preview_is_native_proxy":True,"render_proxy_qa":render_qa,
              "limitations":["Native line width defaults to 2 px; edges can differ from raster originals.",
                              "Native clipping can hide stored source pixels outside the candidate frame geometry.",
                              "Sample's 100-byte frame header extra word is retained, not semantically decoded.",
                              "CSP Object editing, live mask following, save/reopen and actual rendering require iPad testing."]}
    require(not output_path.exists(), "Output appeared during build; refusing overwrite")
    temporary_path.rename(output_path)
    output_path.with_suffix(".audit.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n")
    return report


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template",required=True)
    parser.add_argument("--layout",required=True)
    parser.add_argument("--output",required=True)
    args=parser.parse_args()
    result=build(args.template,args.layout,args.output)
    print(json.dumps({k:v for k,v in result.items() if k not in ("structural_audit","pixel_roundtrip")},ensure_ascii=False,indent=2))
