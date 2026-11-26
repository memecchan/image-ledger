"""Independent no-redraw .clip preparation and read-only structural auditing.

Written from the referenced format descriptions, not a port of external code.
This module intentionally does not synthesize undocumented CSP frame records.
The container writer is a building block, not proof that CSP accepts an edit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import uuid
import zlib

from PIL import Image


class FormatError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise FormatError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def u32(*values):
    return struct.pack(">" + "I" * len(values), *values)


def u64(*values):
    return struct.pack(">" + "Q" * len(values), *values)


def named(label):
    value = label.encode("utf-16-be")
    return u32(len(value) // 2) + value


def quote(name):
    return '"' + name.replace('"', '""') + '"'


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, length):
        require(0 <= length <= len(self.data) - self.pos, "Truncated or oversized record")
        result = self.data[self.pos:self.pos + length]
        self.pos += length
        return result

    def integer(self, length=4, endian="big"):
        return int.from_bytes(self.take(length), endian)

    def label(self, expected):
        count = self.integer()
        require(count <= 128, "Oversized section label")
        require(self.take(count * 2).decode("utf-16-be") == expected, "Unexpected section label")


class ClipContainer:
    """Preserve every chunk, including unknown chunks, in its original order."""

    def __init__(self, data):
        require(len(data) <= 512 * 1024 * 1024, "Input exceeds 512 MiB audit limit")
        reader = Reader(data)
        require(reader.take(8) == b"CSFCHUNK", "Not a CSFCHUNK file")
        require(reader.integer(8) == len(data), "Header file length mismatch")
        require(reader.integer(8) == 24, "Unsupported initial chunk position")
        self.raw = data
        self.chunks = []
        self.external = {}
        self.external_offsets = {}
        while reader.pos < len(data):
            offset = reader.pos
            tag, size = reader.take(8), reader.integer(8)
            payload = reader.take(size)
            self.chunks.append((tag, payload, offset))
            if tag == b"CHNKExta":
                er = Reader(payload)
                require(er.integer(8) == 40, "Unexpected external ID length")
                external_id = er.take(40).decode("ascii")
                require(external_id.startswith("extrnlid") and len(external_id) == 40,
                        "Invalid external ID")
                require(external_id not in self.external, "Duplicate external ID")
                self.external[external_id] = er.take(len(payload) - er.pos)
                self.external_offsets[external_id] = offset
        tags = [entry[0] for entry in self.chunks]
        require(tags.count(b"CHNKHead") == tags.count(b"CHNKSQLi") == 1,
                "Need exactly one Head and SQLite chunk")
        require(tags[0] == b"CHNKHead" and tags[-1] == b"CHNKFoot",
                "Missing initial Head or final Foot")
        require(tags.count(b"CHNKFoot") == 1 and self.chunks[-1][1] == b"",
                "Invalid footer")
        head = self.chunks[0][1]
        require(len(head) == 40, "Unexpected Head size")
        version, sql_offset, id_len = struct.unpack_from(">QQQ", head)
        require(version == 256 and id_len == 16, "Unsupported Head version")
        sql_entry = next(entry for entry in self.chunks if entry[0] == b"CHNKSQLi")
        require(sql_offset == sql_entry[2], "Head SQLite pointer mismatch")
        require(sql_entry[1].startswith(b"SQLite format 3\0"), "Invalid SQLite signature")
        self.db_bytes = sql_entry[1]

    @classmethod
    def open(cls, path):
        return cls(Path(path).read_bytes())

    def database(self):
        db = sqlite3.connect(":memory:")
        db.deserialize(self.db_bytes)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.enable_load_extension(False)
        return db

    def repack(self, database=None, external_replacements=None):
        """No-op is byte-identical. Modified copies receive a new file UUID.

        This supports existing external IDs only. New graph construction is
        deliberately separate; all offset rows are reconciled before emission.
        """
        replacements = external_replacements or {}
        if database is None and not replacements:
            return self.raw
        require(set(replacements) <= set(self.external), "Adding external IDs is not implemented")
        db = database if database is not None else self.database()
        entries = []
        position = 24
        sql_position = None
        for tag, payload, _ in self.chunks:
            if tag == b"CHNKExta":
                external_id = payload[8:48].decode("ascii")
                if external_id in replacements:
                    payload = u64(40) + external_id.encode("ascii") + replacements[external_id]
                count = db.execute('UPDATE ExternalChunk SET "Offset"=? WHERE ExternalID=?',
                                   (position, external_id)).rowcount
                require(count == 1, "ExternalChunk ID missing or duplicate")
            if tag == b"CHNKSQLi":
                sql_position = position
                db.commit()
                payload = db.serialize()
            entries.append((tag, payload))
            position += 16 + len(payload)
        require(sql_position is not None, "SQLite chunk missing")
        # An external chunk after SQLite would make the serialized offsets stale.
        require(not any(tag == b"CHNKExta" for tag, _, offset in self.chunks
                        if offset > next(c[2] for c in self.chunks if c[0] == b"CHNKSQLi")),
                "Unsupported external chunks after SQLite")
        entries[0] = (b"CHNKHead", u64(256, sql_position, 16) + uuid.uuid4().bytes)
        body = b"".join(tag + u64(len(payload)) + payload for tag, payload in entries)
        return b"CSFCHUNK" + u64(24 + len(body), 24) + body


def table_rows(db, table):
    found = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return [dict(row) for row in db.execute("SELECT * FROM " + quote(table))] if found else []


def external_id(value):
    if isinstance(value, bytes):
        return value.decode("ascii") if value.startswith(b"extrnlid") else None
    return value if isinstance(value, str) and value.startswith("extrnlid") else None


def vector_objects(data):
    reader = Reader(data)
    require(reader.integer() == 0, "Unknown vector stream header")
    require(reader.integer() == len(data) - 8, "Vector stream length mismatch")
    result = []
    while reader.pos < len(data):
        start = reader.pos
        size = reader.integer()
        require(size in (76, 88, 92, 96, 100), "Unsupported vector header size")
        reader.pos = start
        header = reader.take(size)
        point_size = struct.unpack_from(">I", header, 8)[0]
        count, flags = struct.unpack_from(">II", header, 16)
        require(point_size in (88, 104, 120), "Unsupported vector point size")
        require(count <= 1000000, "Too many vector points")
        points = []
        for _ in range(count):
            point = reader.take(point_size)
            x, y = struct.unpack_from(">dd", point)
            require(math.isfinite(x) and math.isfinite(y), "Nonfinite vector point")
            points.append([x, y])
        # User's real iPad sample has a 100-byte header, base-header marker 76,
        # and one additional preserved u32 before the shape kind at offset 76.
        kind_offset = 76 if size == 100 else 72
        if size == 100:
            require(struct.unpack_from(">I", header, 4)[0] == 76, "Unknown 100-byte vector variant")
        kind = struct.unpack_from(">I", header, kind_offset)[0] if size in (96, 100) else None
        result.append({"header_size": size, "point_size": point_size, "flags": flags,
                       "shape_kind": kind, "points": points,
                       "bbox": list(struct.unpack_from(">4i", header, 24))})
    return result


def audit_clip(path):
    container = ClipContainer.open(path)
    db = container.database()
    checks = [row[0] for row in db.execute("PRAGMA integrity_check")]
    require(checks == ["ok"], "SQLite integrity check failed")
    errors, warnings = [], []
    rows = table_rows(db, "ExternalChunk")
    for row in rows:
        eid = row.get("ExternalID")
        if not isinstance(eid, str):
            errors.append("ExternalChunk.ExternalID must be TEXT, not BLOB")
        if eid not in container.external_offsets:
            errors.append(f"Registered external chunk missing: {eid}")
        elif row.get("Offset") != container.external_offsets[eid]:
            errors.append(f"External chunk offset mismatch: {eid}")
    if set(container.external) != {r.get("ExternalID") for r in rows}:
        errors.append("External chunk registration set differs from container")
    layers = {r["MainId"]: r for r in table_rows(db, "Layer")}
    canvases = table_rows(db, "Canvas")
    visited, parent, order = set(), {}, []

    def walk(index, parent_id=None):
        while index:
            if index in visited or index not in layers:
                errors.append(f"Layer cycle, duplicate parent, or missing ID {index}")
                return
            visited.add(index)
            parent[index] = parent_id
            row = layers[index]
            order.append(index)
            if row.get("LayerFirstChildIndex"):
                walk(row["LayerFirstChildIndex"], index)
            index = row.get("LayerNextIndex") or 0

    for canvas in canvases:
        walk(canvas.get("CanvasRootFolder"))
    if visited != set(layers):
        errors.append("Orphan layers exist")
    vectors = {r["MainId"]: r for r in table_rows(db, "VectorObjectList")}
    mipmaps = {r["MainId"]: r for r in table_rows(db, "Mipmap")}
    frames, layer_report = [], []
    for index in order:
        row = layers[index]
        record = {key: row.get(key) for key in ("MainId", "LayerName", "LayerType", "LayerFolder",
                  "LayerVisibility", "LayerLayerMaskMipmap", "ComicFrameLineMipmap", "VectorNormalBalloonIndex")}
        record["parent_id"] = parent[index]
        layer_report.append(record)
        if (row.get("LayerFolder") or 0) & 1 and row.get("ComicFrameLineMipmap"):
            faults = []
            if not (row.get("LayerVisibility") or 0) & 2:
                faults.append("Native frame mask is not enabled")
            for key in ("ComicFrameLineMipmap", "LayerLayerMaskMipmap"):
                if row.get(key) not in mipmaps:
                    faults.append(f"Missing {key} mipmap")
            vector = vectors.get(row.get("VectorNormalBalloonIndex"))
            objects = []
            if not vector or vector.get("LayerId") != index:
                faults.append("Missing owned balloon/frame VectorObjectList")
            else:
                eid = external_id(vector.get("VectorData"))
                if eid not in container.external:
                    faults.append("Missing native frame vector payload")
                else:
                    try:
                        objects = vector_objects(container.external[eid])
                    except FormatError as exc:
                        faults.append(str(exc))
            native = [obj for obj in objects if obj["shape_kind"] == 0x410
                      and obj["flags"] & 0x1000 and len(obj["points"]) >= 3]
            if not native:
                faults.append("No closed native 0x410 frame object")
            frames.append({"layer_id": index, "name": row.get("LayerName"),
                           "native_objects": native, "errors": faults,
                           "structurally_eligible_donor": not faults})
    # Broader registered table links, allowing CSP's conventional null/zero sentinels.
    tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cached = {}
    for link in table_rows(db, "ParamScheme"):
        source, column, target = link.get("TableName"), link.get("LabelName"), link.get("LinkTable")
        if not target or source not in tables:
            continue
        cols = {r["name"] for r in db.execute("PRAGMA table_info(" + quote(source) + ")")}
        if column not in cols:
            continue
        if target not in cached:
            cached[target] = {r.get("MainId") for r in table_rows(db, target)}
        for entry in table_rows(db, source):
            value = entry.get(column)
            if value not in (None, 0) and value not in cached[target]:
                warnings.append(f"Registered link unresolved: {source}.{column}={value} -> {target}")
    report = {"path": str(Path(path)), "sha256": sha(container.raw), "byte_length": len(container.raw),
              "sqlite_integrity": "ok", "chunk_count": len(container.chunks),
              "external_chunk_count": len(container.external), "layer_count": len(layers),
              "native_frame_folder_count": len(frames), "native_frames": frames,
              "layers_bottom_first_tree": layer_report, "errors": errors, "warnings": warnings,
              "container_structurally_valid": not errors,
              "frame_donor_available": any(f["structurally_eligible_donor"] for f in frames),
              "csp_open_and_edit_verified": False,
              "warning": "Structural checks never establish CSP UI compatibility or frame/mask following."}
    db.close()
    return report


def parse_attribute(data):
    """Read the three named Offscreen sections without guessing unknown fields."""
    reader = Reader(data)
    require(reader.integer() == 16, "Unsupported Attribute header")
    sizes = [reader.integer() for _ in range(3)]
    sections = {}
    for label, size in zip(("Parameter", "InitColor", "BlockSize"), sizes):
        section = Reader(reader.take(size))
        section.label(label)
        require((len(section.data) - section.pos) % 4 == 0, "Unaligned Attribute values")
        sections[label] = [section.integer() for _ in range((len(section.data) - section.pos) // 4)]
    require(reader.pos == len(data), "Trailing Attribute data")
    return sections


def raster_attribute_from_template(template, width, height, block_sizes):
    """Retain unknown fields from a real RGBA Attribute; resize known fields.

    The template must initialize to transparent. No interpretation of other
    InitColor modes or color conversions is attempted.
    """
    sections = parse_attribute(template)
    parameter = sections["Parameter"]
    require(len(parameter) >= 20 and parameter[4:8] == [33, 1, 4, 5], "Need an RGBA Attribute donor")
    init = sections["InitColor"]
    require(init[:5] == [20, 0, 0, 0, 4], "Need a transparent-default Attribute donor")
    require(len(block_sizes) == math.ceil(width / 256) * math.ceil(height / 256), "Wrong block count")
    parameter[:4] = [width, height, math.ceil(width / 256), math.ceil(height / 256)]
    sections["BlockSize"] = [12, len(block_sizes), 4] + block_sizes
    payloads = [named(label) + u32(*sections[label]) for label in ("Parameter", "InitColor", "BlockSize")]
    return u32(16, *(len(payload) for payload in payloads)) + b"".join(payloads)


def encode_rgba_blocks(image):
    """Serialize full original RGBA including RGB under alpha=0, without redraw.

    All blocks are stored, even transparent ones, to avoid dropping hidden RGB.
    The unused fourth BGRA byte is set to zero. This is a payload, not a .clip.
    """
    image = image.convert("RGBA")
    width, height = image.size
    require(0 < width * height <= 100000000, "Invalid or excessive image size")
    records, sizes, checksums = [], [], []
    for y in range(0, height, 256):
        for x in range(0, width, 256):
            tile = Image.new("RGBA", (256, 256))
            tile.paste(image.crop((x, y, min(x + 256, width), min(y + 256, height))), (0, 0))
            r, g, b, a = tile.split()
            color = Image.merge("RGBA", (b, g, r, Image.new("L", (256, 256), 0))).tobytes()
            payload = a.tobytes() + color
            compressor = zlib.compressobj(1, zlib.DEFLATED, 15, 9)
            compressed = compressor.compress(payload) + compressor.flush()
            packed = struct.pack("<I", len(compressed)) + compressed
            record = (named("BlockDataBeginChunk") + u32(len(records), len(payload), 256, 256, 1)
                      + u32(len(packed)) + packed + named("BlockDataEndChunk"))
            record = u32(len(record) + 4) + record
            records.append(record)
            sizes.append(len(record))
            checksums.append(zlib.adler32(packed) & 0xFFFFFFFF)
    count = len(records)
    rest = (b"".join(records) + named("BlockStatus") + u32(12, count, 4) + u32(*([1] * count))
            + named("BlockCheckSum") + u32(12, count, 4) + u32(*checksums))
    return u64(len(rest)) + rest, sizes


def decode_rgba_blocks(data, width, height):
    require(0 < width * height <= 100000000, "Invalid or excessive image size")
    reader = Reader(data)
    require(reader.integer(8) == len(data) - 8, "Block stream length mismatch")
    output = Image.new("RGBA", (width, height))
    checksums, sizes = [], []
    count = math.ceil(width / 256) * math.ceil(height / 256)
    for index in range(count):
        start, size = reader.pos, reader.integer()
        reader.label("BlockDataBeginChunk")
        number, raw_size, bw, bh, present = [reader.integer() for _ in range(5)]
        require(number == index and bw == bh == 256, "Block number or dimensions mismatch")
        if present:
            require(present == 1 and raw_size == 327680, "Unsupported block format")
            packed_size = reader.integer()
            compressed_size = reader.integer(4, "little")
            require(packed_size == compressed_size + 4, "Compressed length mismatch")
            compressed = reader.take(compressed_size)
            decompressor = zlib.decompressobj()
            raw = decompressor.decompress(compressed, raw_size + 1)
            require(len(raw) == raw_size and decompressor.eof and not decompressor.unused_data,
                    "Invalid compressed block or expansion limit exceeded")
            checksums.append(zlib.adler32(struct.pack("<I", compressed_size) + compressed) & 0xFFFFFFFF)
            alpha = Image.frombytes("L", (256, 256), raw[:65536])
            b, g, r, _ = Image.frombytes("RGBA", (256, 256), raw[65536:]).split()
            tile = Image.merge("RGBA", (r, g, b, alpha))
        else:
            checksums.append(0)
            tile = Image.new("RGBA", (256, 256))
        reader.label("BlockDataEndChunk")
        require(reader.pos - start == size, "Block record length mismatch")
        sizes.append(size)
        x = index % math.ceil(width / 256) * 256
        y = index // math.ceil(width / 256) * 256
        output.paste(tile.crop((0, 0, min(256, width-x), min(256, height-y))), (x, y))
    for name, expected in (("BlockStatus", [1] * count), ("BlockCheckSum", checksums)):
        reader.label(name)
        require([reader.integer() for _ in range(3)] == [12, count, 4], "Bad block array header")
        require([reader.integer() for _ in range(count)] == expected, "Block status/checksum mismatch")
    require(reader.pos == len(data), "Trailing block bytes")
    return output, sizes


def prepare_layout(manifest_path, output_dir, layout_spec_path):
    manifest_path, output_dir = Path(manifest_path).resolve(), Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    payload_dir = output_dir / "raster_payloads"
    payload_dir.mkdir(exist_ok=True)
    manifest = json.loads(manifest_path.read_text())
    spec = json.loads(Path(layout_spec_path).read_text())
    page = manifest["page"]
    require(bool(re.fullmatch(r"[A-Za-z0-9_-]+", page)), "Unsafe page name")
    source = (manifest_path.parent / manifest["source"]["path"]).resolve()
    require(sha(source.read_bytes()) == manifest["source"]["sha256"], "Original source hash mismatch")
    assets, results = {}, []
    for layer in manifest["layers"]:
        require(bool(re.fullmatch(r"[A-Za-z0-9_-]+", layer["name"])), "Unsafe asset name")
        require(layer["name"] not in assets, "Duplicate asset name")
        path = (manifest_path.parent / layer["file"]).resolve()
        require(path.is_relative_to(manifest_path.parent), "Asset escapes manifest folder")
        png = path.read_bytes()
        require(sha(png) == layer["png_sha256"], "PNG hash mismatch: " + layer["name"])
        with Image.open(path) as opened:
            require(opened.mode == "RGBA", "Input must already be RGBA; no implicit color conversion")
            image = opened.copy()
        require(list(image.size) == layer["size"], "Asset dimensions mismatch")
        rgba_hash = sha(image.tobytes())
        require(rgba_hash == layer["rgba_sha256"], "RGBA hash mismatch")
        payload, sizes = encode_rgba_blocks(image)
        decoded, back_sizes = decode_rgba_blocks(payload, *image.size)
        require(decoded.tobytes() == image.tobytes() and sizes == back_sizes, "Raster codec is not lossless")
        filename = layer["name"] + ".blockdata.bin"
        (payload_dir / filename).write_bytes(payload)
        record = dict(layer)
        record["file"] = os.path.relpath(path, output_dir)
        record["payload"] = "raster_payloads/" + filename
        record["payload_sha256"] = sha(payload)
        record["payload_block_sizes"] = sizes
        record["full_rgba_roundtrip_exact"] = True
        assets[layer["name"]] = record
        results.append({"name": layer["name"], "pixels": image.width * image.height,
                        "rgba_sha256": rgba_hash, "roundtrip_equal": True,
                        "outside_canvas_bottom_pixels": layer.get("outside_canvas_bottom_pixels", 0)})
    frames = spec["native_frames"]
    frame_ids = {f["id"] for f in frames}
    require(len(frame_ids) == len(frames), "Duplicate frame IDs")
    required_assets = set(spec["root_layers_bottom_first"]) - frame_ids
    for frame in frames:
        required_assets.update((frame["art_asset"], frame["raster_border_backup"]))
    require(set(assets) == required_assets, "Missing or unexpected layout assets")
    ir = {"schema": "native-layout/0.2", "page": manifest["page"], "canvas": manifest["canvas"],
          "source_sha256": manifest["source"]["sha256"], "manifest_sha256": sha(manifest_path.read_bytes()),
          "source_manifest": os.path.relpath(manifest_path, output_dir),
          "generation_policy": "no_redraw", "asset_pixels_mutated": False,
          "coordinate_system": "page pixels, top-left origin, x right, y down; never crop off-canvas pixels",
          "assets": assets, "native_frames": frames,
          "root_layers_bottom_first": spec["root_layers_bottom_first"],
          "figure_parent": spec.get("figure_parent", "root"),
          "reading_order_status": spec.get("reading_order_status", "not_author_confirmed"),
          "limitations": spec.get("limitations", [])}
    (output_dir / (page + "_native_layout_ir.json")).write_text(json.dumps(ir, ensure_ascii=False, indent=2) + "\n")
    report = {"status": "prepared_not_clip", "layers": results,
              "all_asset_rgba_exact": True, "native_clip_created": False,
              "source_unchanged": sha(source.read_bytes()) == manifest["source"]["sha256"]}
    (output_dir / (page + "_payload_QA.json")).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


def injection_plan(ir_path, template_path):
    ir = json.loads(Path(ir_path).read_text())
    audit = audit_clip(template_path)
    donor = next((f for f in audit["native_frames"] if f["structurally_eligible_donor"]), None)
    return {"status": "blocked_missing_native_frame_donor" if not donor else "template_structurally_eligible",
            "template_sha256": audit["sha256"], "template": str(template_path),
            "frame_donor": donor, "native_clip_created": False,
            "actions_after_template_validation": [
                "Clone the real frame graph including brush dependencies using ParamScheme links and fresh MainIds.",
                "Preserve unknown frame fields; transform only verified vector coordinates and bounds.",
                "Allocate raster layer/Mipmap/Offscreen/thumbnail rows and inject the lossless payloads.",
                "Keep figure at root above frames; keep original ART pixels including off-canvas pixels.",
                "Regenerate frame masks from native geometry; do not substitute raster-mask folders.",
                "Update every external ID as TEXT in ExternalChunk and BLOB in reference fields, and rewrite offsets.",
                "Use NULL, not 0, for absent ComicFrameLineMipmap; retain all brush dependencies.",
                "Refresh preview/cache and file UUID; static audit; author opens and edits a copy on iPad."],
            "panel_count": len(ir["native_frames"]),
            "blocker": None if donor else "A real native frame donor is required; ordinary raster/vector folders cannot substitute.",
            "next_step": "Run native_writer.py with --template, --layout, and a new --output path. Output remains experimental until CSP testing.",
            "minimum_input": "CSP-saved .clip matching layout canvas, containing one rectangular native frame folder and one child color raster. No artwork or personal data needed.",
            "template_audit": audit}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("inspect")
    audit.add_argument("clip")
    prepare = sub.add_parser("prepare")
    prepare.add_argument("manifest")
    prepare.add_argument("output_dir")
    prepare.add_argument("--layout-spec", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("ir")
    plan.add_argument("template")
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            result = audit_clip(args.clip)
        elif args.command == "prepare":
            result = prepare_layout(args.manifest, args.output_dir, args.layout_spec)
        else:
            result = injection_plan(args.ir, args.template)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if (result.get("errors") or result.get("status", "").startswith("blocked")) else 0
    except (OSError, FormatError, sqlite3.DatabaseError) as exc:
        print(json.dumps({"status": "failed_closed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
