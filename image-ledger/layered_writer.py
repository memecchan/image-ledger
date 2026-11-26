"""Experimental same-canvas native-frame writer with independent raster children.

Profile ss1p-layered/1 deliberately imports a frozen copy of the existing core.
It does not relax the real donor's canvas/DPI, frame, brush, or container guards.
All images are already prepared RGBA; no drawing/resizing occurs in this writer.
"""
from __future__ import annotations

import argparse
import io
import json
import struct
from pathlib import Path

from PIL import Image

from clip_pipeline import (ClipContainer, audit_clip, decode_rgba_blocks,
                           external_id, parse_attribute, require, sha, table_rows)
from native_writer import TemplateEditor, load_asset, native_render_proxy


EX_1132_DONOR_SHA256 = "66e3e495ff3f898e1440437f9452aaa1b0edc13735cdebe4a920e8ed73f4119d"
EX_1132_LOADER_WARNING = "Registered link unresolved: Canvas.Canvas3DModelDataLoaderIndex=2 -> ModelData3D"


def accepted_template_warnings(audit, db):
    """Narrowly preserve one native-saved EX 1.13.2 observation, never repair it.

    Four independent native EX text/balloon samples carry this same unused
    loader index with an empty ModelData3D table. Evidence is recorded in
    qa/ex_native_loader_pointer_comparison.json. Other donors/warnings fail.
    """
    require(not audit["errors"], "Template has structural errors")
    if not audit["warnings"]:
        return []
    require(audit["sha256"] == EX_1132_DONOR_SHA256 and audit["warnings"] == [EX_1132_LOADER_WARNING],
            "Template has unreviewed audit warnings")
    require(not table_rows(db, "ModelData3D") and table_rows(db, "Canvas")[0].get("Canvas3DModelDataLoaderIndex") == 2,
            "EX native loader observation no longer matches")
    require({r["LayerType"] for r in table_rows(db, "Layer")} <= {0, 1, 256}, "Unexpected donor layer type")
    return list(audit["warnings"])


def validate_ir(ir):
    require(ir.get("schema") == "ss1p-layered/1", "Unsupported layered profile")
    require(ir.get("generation_policy") == "no_redraw", "Writer only accepts no_redraw inputs")
    canvas = ir["canvas"]
    require(all(isinstance(canvas[k], int) and canvas[k] > 0 for k in ("width", "height", "dpi")), "Invalid canvas")
    frame_ids = [f["id"] for f in ir["native_frames"]]
    root_ids = ir["root_layers_bottom_first"]
    archive_ids = ir.get("archive_assets_bottom_first", [])
    require(len(set(frame_ids)) == len(frame_ids) and len(set(root_ids)) == len(root_ids), "Duplicate frame/root identifiers")
    require(set(frame_ids) <= set(root_ids), "A frame is missing from the root order")
    require(not set(frame_ids) & set(ir["assets"]), "Frame/asset identifiers conflict")
    mentions = list(archive_ids) + [n for n in root_ids if n not in frame_ids]
    for frame in ir["native_frames"]:
        children = frame["children_bottom_first"]
        require(len(children) >= 2, "Layered frame requires at least two independent raster children")
        mentions.extend(children)
    require(len(set(mentions)) == len(mentions) and set(mentions) == set(ir["assets"]), "Every asset needs exactly one placement")
    for name, asset in ir["assets"].items():
        require(asset["name"] == name, "Asset name mismatch")
        require(isinstance(asset.get("visible", True), bool), "Visibility must be boolean")
        require(asset.get("opacity_u8", 255) == 255 and asset.get("blend_mode", "normal") == "normal", "Only normal, full-opacity layers are supported")
        require(len(asset["offset"]) == 2 and all(type(x) is int for x in asset["offset"]), "Integer offsets required")
        if name in archive_ids:
            require(not asset.get("visible", True), "Archive inputs must be explicitly hidden")


def load_images(ir_path, ir):
    # The old loader's visible-only rule concerns its own profile. This separate
    # profile explicitly supports hidden, independently editable references.
    return {name: load_asset(ir_path.parent, {**asset, "visible": True})
            for name, asset in ir["assets"].items()}


def render_proxy(ir, images):
    """Preview only: frame child pixels remain independent in the .clip."""
    size = (ir["canvas"]["width"], ir["canvas"]["height"])
    proxy = {"canvas": ir["canvas"], "native_frames": [], "assets": {}, "root_layers_bottom_first": []}
    proxy_images = {}
    frame_by_id = {f["id"]: f for f in ir["native_frames"]}
    for name in ir["root_layers_bottom_first"]:
        if name not in frame_by_id:
            if ir["assets"][name].get("visible", True):
                proxy["assets"][name] = ir["assets"][name]
                proxy_images[name] = images[name]
                proxy["root_layers_bottom_first"].append(name)
            continue
        frame = frame_by_id[name]
        page = Image.new("RGBA", size)
        for child in frame["children_bottom_first"]:
            asset = ir["assets"][child]
            if not asset.get("visible", True):
                continue
            layer = Image.new("RGBA", size)
            layer.paste(images[child], tuple(asset["offset"]))
            page = Image.alpha_composite(page, layer)
        compound = name + "_preview_only"
        proxy_images[compound] = page
        proxy["assets"][compound] = {"offset": [0, 0]}
        proxy["native_frames"].append({**frame, "art_asset": compound})
        proxy["root_layers_bottom_first"].append(name)
    return native_render_proxy(proxy, proxy_images)


def inspect_donor(template_path, ir):
    audit = audit_clip(template_path)
    editor = TemplateEditor(template_path)
    editor.accepted_native_warnings = accepted_template_warnings(audit, editor.db)
    frames = audit["native_frames"]
    require(len(frames) == 1 and frames[0]["structurally_eligible_donor"], "Exactly one real native frame donor is required")
    canvases = table_rows(editor.db, "Canvas")
    require(len(canvases) == 1, "Only one canvas is supported")
    canvas = canvases[0]
    require(canvas["CanvasUnit"] == 0 and
            [canvas["CanvasWidth"], canvas["CanvasHeight"], canvas["CanvasResolution"]] ==
            [ir["canvas"]["width"], ir["canvas"]["height"], ir["canvas"]["dpi"]],
            "Template canvas differs from layout; do not bypass this guard")
    frame_id = frames[0]["layer_id"]
    root_id = canvas["CanvasRootFolder"]
    layers = {r["MainId"]: r for r in editor.source_rows["Layer"]}
    descendants, node = [], layers[frame_id]["LayerFirstChildIndex"]
    while node:
        require(node in layers and node not in descendants, "Invalid donor child chain")
        require(not layers[node]["LayerFirstChildIndex"], "Nested donor children are unsupported")
        descendants.append(node)
        node = layers[node]["LayerNextIndex"]
    raster_ids = [i for i in descendants if layers[i]["LayerType"] == 1 and not layers[i]["LayerFolder"]]
    require(len(raster_ids) == 1, "Need exactly one plain color raster donor inside the frame")
    raster_id = raster_ids[0]
    for layer_id in (frame_id, raster_id):
        row = layers[layer_id]
        require(row["LayerComposite"] == 0 and row["LayerOpacity"] == 256, "Donors must use normal compositing at 100 percent")
    # Do not silently copy donor masks/effects that could clip the independent art.
    require(not layers[raster_id].get("LayerLayerMaskMipmap"), "Raster donor cannot have an extra mask")
    require(set(layers) == {root_id, frame_id, *descendants}, "Template contains unrelated layers; refuse to discard them")
    frame = layers[frame_id]
    vector = editor.row("VectorObjectList", frame["VectorNormalBalloonIndex"])
    data = editor.external[external_id(vector["VectorData"])]
    header = frames[0]["native_objects"][0]["header_size"]
    shift = 4 if header == 100 else 0
    require(struct.unpack_from(">3I", data, 8+40) == (0, 0, 0), "Only black native borders supported")
    brush_id = struct.unpack_from(">I", data, 8+76+shift)[0]
    brush = editor.row("BrushStyle", brush_id)
    require(brush["AntiAlias"] == 0 and not brush["PatternStyle"] and not brush["TexturePattern"], "Need a simple no-antialias frame brush")
    return editor, canvas, root_id, frame_id, raster_id, descendants


def connect_children(editor, parent_id, children):
    for i, child in enumerate(children):
        editor.update("Layer", child, LayerNextIndex=children[i+1] if i+1 < len(children) else 0)
    editor.update("Layer", parent_id, LayerFirstChildIndex=children[0] if children else 0)


def read_base_raster(container, db, layer_id):
    layer = dict(db.execute("SELECT * FROM Layer WHERE MainId=?", (layer_id,)).fetchone())
    mip = dict(db.execute("SELECT * FROM Mipmap WHERE MainId=?", (layer["LayerRenderMipmap"],)).fetchone())
    info = dict(db.execute("SELECT * FROM MipmapInfo WHERE MainId=?", (mip["BaseMipmapInfo"],)).fetchone())
    off = dict(db.execute("SELECT * FROM Offscreen WHERE MainId=?", (info["Offscreen"],)).fetchone())
    dims = parse_attribute(off["Attribute"])["Parameter"][:2]
    decoded, _ = decode_rgba_blocks(container.external[external_id(off["BlockData"])], *dims)
    return layer, decoded


def build(template_path, ir_path, output_path):
    template_path, ir_path, output_path = [Path(p).resolve() for p in (template_path, ir_path, output_path)]
    require(not output_path.exists() and output_path != template_path, "Output must be a new file")
    pending = output_path.with_name(output_path.name + ".pending")
    require(not pending.exists(), "Pending output already exists")
    ir = json.loads(ir_path.read_text())
    validate_ir(ir)
    editor, canvas, root_id, frame_id, raster_id, descendants = inspect_donor(template_path, ir)
    images = load_images(ir_path, ir)
    asset_layers, frame_layers, expected_children = {}, {}, {}
    source_subtree = [frame_id, *descendants]
    archive_id = None
    if ir.get("archive_assets_bottom_first"):
        archive_id = editor.clone_layers([root_id])[root_id]
        editor.update("Layer", archive_id, LayerType=0, LayerName="Source references (hidden)", LayerVisibility=0, LayerSelect=0, LayerFirstChildIndex=0, LayerNextIndex=0)
        ids = []
        for name in ir["archive_assets_bottom_first"]:
            layer_id = editor.clone_layers([raster_id])[raster_id]
            editor.set_raster(layer_id, images[name], ir["assets"][name]["offset"], name, False)
            asset_layers[name] = layer_id
            ids.append(layer_id)
        connect_children(editor, archive_id, ids)
        expected_children[archive_id] = ids
    for frame in ir["native_frames"]:
        copied = editor.clone_layers(source_subtree)
        new_frame = copied[frame_id]
        frame_layers[frame["id"]] = new_frame
        editor.update("Layer", new_frame, LayerName=frame["id"] + " native frame", LayerSelect=0, LayerVisibility=3, LayerNextIndex=0,
                      LayerOffsetX=0, LayerOffsetY=0, LayerRenderOffscrOffsetX=0, LayerRenderOffscrOffsetY=0,
                      LayerMaskOffsetX=0, LayerMaskOffsetY=0, LayerMaskOffscrOffsetX=0, LayerMaskOffscrOffsetY=0)
        ids = []
        # Preserve optional native fill children, hidden below editable art.
        for old in descendants:
            if old != raster_id:
                editor.update("Layer", copied[old], LayerVisibility=0, LayerSelect=0)
                ids.append(copied[old])
        for i, name in enumerate(frame["children_bottom_first"]):
            layer_id = copied[raster_id] if i == 0 else editor.clone_layers([raster_id])[raster_id]
            asset = ir["assets"][name]
            editor.set_raster(layer_id, images[name], asset["offset"], name, asset.get("visible", True))
            asset_layers[name] = layer_id
            ids.append(layer_id)
        connect_children(editor, new_frame, ids)
        expected_children[new_frame] = ids
        editor.set_frame_polygon(new_frame, frame["polygon_page_px"], frame.get("native_border", {}).get("width_px", 3.0))
    root_order = [archive_id] if archive_id is not None else []
    for name in ir["root_layers_bottom_first"]:
        if name in frame_layers:
            root_order.append(frame_layers[name])
        else:
            layer_id = editor.clone_layers([raster_id])[raster_id]
            asset = ir["assets"][name]
            editor.set_raster(layer_id, images[name], asset["offset"], name, asset.get("visible", True))
            asset_layers[name] = layer_id
            root_order.append(layer_id)
    editor.drop_original_layers(source_subtree)
    connect_children(editor, root_id, root_order)
    expected_children[root_id] = root_order
    editor.update("Canvas", canvas["MainId"], CanvasCurrentLayer=frame_layers[ir["native_frames"][0]["id"]])
    editor.db.execute("UPDATE Project SET ProjectName=?", (ir["page"],))
    editor.update_last_state()
    preview = render_proxy(ir, images)
    buffer = io.BytesIO()
    preview.save(buffer, format="PNG")
    row = table_rows(editor.db, "CanvasPreview")[0]
    editor.update("CanvasPreview", row["MainId"], ImageWidth=preview.width, ImageHeight=preview.height, ImageData=buffer.getvalue())
    data = editor.emit()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with pending.open("xb") as handle:
        handle.write(data)
    audit = audit_clip(pending)
    require(not audit["errors"] and audit["warnings"] == editor.accepted_native_warnings,
            "Output introduced structural errors or new warnings")
    require(len(audit["native_frames"]) == len(ir["native_frames"]), "Incorrect number of native frames")
    container = ClipContainer(data)
    db = container.database()
    require(table_rows(db, "Canvas")[0].get("Canvas3DModelDataLoaderIndex") == canvas.get("Canvas3DModelDataLoaderIndex") and
            table_rows(db, "ModelData3D") == table_rows(editor.container.database(), "ModelData3D"),
            "Native 3D loader metadata changed")
    layers = {r["MainId"]: r for r in table_rows(db, "Layer")}
    require(len({r["LayerUuid"] for r in layers.values()}) == len(layers), "Duplicate layer UUID")
    require(data[64:80] != editor.container.raw[64:80], "File UUID was not changed")
    for parent_id, expected in expected_children.items():
        found, current = [], layers[parent_id]["LayerFirstChildIndex"]
        while current:
            require(current not in found, "Output child cycle")
            found.append(current)
            current = layers[current]["LayerNextIndex"]
        require(found == expected, "Layer ownership/order differs from IR")
    pixel_qa = []
    for name, layer_id in asset_layers.items():
        row, decoded = read_base_raster(container, db, layer_id)
        asset = ir["assets"][name]
        require(decoded.size == tuple(asset["size"]) and decoded.tobytes() == images[name].tobytes(), "Injected RGBA mismatch")
        require([row["LayerOffsetX"], row["LayerOffsetY"]] == asset["offset"], "Injected offset mismatch")
        require(bool(row["LayerVisibility"] & 1) == asset.get("visible", True), "Visibility mismatch")
        pixel_qa.append({"asset": name, "layer_id": layer_id, "size": list(decoded.size), "offset": asset["offset"], "visible": asset.get("visible", True), "rgba_sha256": sha(decoded.tobytes()), "exact_prepared_rgba": True})
    for frame in ir["native_frames"]:
        actual = next(f for f in audit["native_frames"] if f["layer_id"] == frame_layers[frame["id"]])
        require(actual["structurally_eligible_donor"] and len(actual["native_objects"]) == 1 and
                actual["native_objects"][0]["points"] == frame["polygon_page_px"], "Native frame geometry mismatch")
    require(sha(template_path.read_bytes()) == sha(editor.container.raw), "Template changed during build")
    require(all(sha((ir_path.parent/asset["file"]).read_bytes()) == asset["png_sha256"]
                for asset in ir["assets"].values()), "Prepared input changed during build")
    report = {"status": "experimental_layered_native_clip_static_pass", "profile": "ss1p-layered/1", "output": str(output_path),
              "sha256": sha(data), "bytes": len(data), "template_sha256": sha(editor.container.raw), "template_unchanged": True,
              "native_frame_count": len(frame_layers), "asset_layers": asset_layers, "frame_layers": frame_layers,
              "expected_children_bottom_first": expected_children, "archive_folder_id": archive_id, "pixel_roundtrip": pixel_qa,
              "preserved_native_template_warnings": editor.accepted_native_warnings,
              "structural_audit": {**audit, "path": str(output_path)}, "csp_open_and_edit_verified": False,
              "render_preview_is_native_proxy": True, "stored_pixels": "Exact prepared RGBA; placement resampling happened before this writer. Native-size input PNGs are separately archived.",
              "limitations": ir.get("limitations", [])}
    require(not output_path.exists(), "Output appeared during build")
    pending.rename(output_path)
    preview.save(output_path.with_suffix(".native_proxy.png"))
    output_path.with_suffix(".audit.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", required=True)
    parser.add_argument("--layout", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = build(args.template, args.layout, args.output)
    print(json.dumps({k: result[k] for k in ("status", "output", "sha256", "bytes", "native_frame_count")}, indent=2))
