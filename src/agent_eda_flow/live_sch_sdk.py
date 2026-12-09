"""Battle-Tested Live EasyEDA Pro V4 Client Batch SDK Helpers (`v1.0.0`).

Encapsulates deterministic JavaScript & Playbook snippets for live `easyeda` browser-bridge sessions,
preventing historical pitfalls discovered during multi-sheet industrial schematic engineering:
  1. 32-char `SYS_LIB` UUID enforcement & 4-component chunking (prevents HTTPS symbol-fetch hangs);
  2. Cross-family symbol replacement (`±15 mil` Tantalum vs `±20 mil` MLCC) by deleting local wire
     trees first to avoid `SCHEMATIC_GEOMETRY_INVALID: pin-exit-direction` 5-mil overhang stubs;
  3. Explicit `LEFT_TOP` text-alignment lock after `setState_Content()` (which otherwise resets
     `eda.sch_PrimitiveText` alignment to `CENTER` and collides adjacent note columns);
  4. Native `#000000` black-dashed (`lineType = 1`) Bento frame payload builder.
"""

from __future__ import annotations

import json
from typing import Any

from .env_paths import SYS_LIB_UUID
from .sch_kit import is_valid_sys_lib_uuid, snap5


def build_chunked_place_js(
    creates: list[tuple[str, str, float, float, int, bool]],
    *,
    library_uuid: str = SYS_LIB_UUID,
) -> list[str]:
    """Generate 4-part chunked `eda.sch_PrimitiveComponent.create` JS snippets with 32-char UUID guard."""
    for des, dev_uuid, _x, _y, _rot, _bom in creates:
        if not is_valid_sys_lib_uuid(dev_uuid):
            raise ValueError(f"Refusing non-32-char SYS_LIB UUID for '{des}': {dev_uuid!r}")

    scripts: list[str] = []
    for idx in range(0, len(creates), 4):
        chunk = [
            [des, library_uuid, dev_uuid, snap5(x), snap5(y), int(rot) % 360, bool(add_bom)]
            for des, dev_uuid, x, y, rot, add_bom in creates[idx : idx + 4]
        ]
        js = (
            "const created = {};\n"
            f"for (const [des, libUuid, uuid, x, y, rot, addBom] of {json.dumps(chunk)}) {{\n"
            "  const c = await eda.sch_PrimitiveComponent.create(\n"
            "    { libraryUuid: libUuid, uuid }, x, y, undefined, rot, false, addBom, true\n"
            "  );\n"
            "  c.setState_Designator(des);\n"
            "  await c.done();\n"
            "  created[des] = c.getState_PrimitiveId();\n"
            "}\n"
            "return created;"
        )
        scripts.append(js)
    return scripts


def build_safe_text_update_js(
    primitive_id: str,
    new_content: str,
    x: float,
    y_abs: float,
    *,
    align: str = "LEFT_TOP",
) -> str:
    """Build JS that updates `sch_PrimitiveText` without triggering the `CENTER` alignment reset bug."""
    return (
        f"const t = await eda.sch_PrimitiveText.get({json.dumps(primitive_id)});\n"
        "if (!t) throw new Error('Text primitive not found');\n"
        "const origY = t.getState_Y();\n"
        "const ySign = origY < 0 ? -1 : 1;\n"
        f"t.setState_Content({json.dumps(new_content)});\n"
        f"t.setState_Align({json.dumps(align)});\n"
        f"t.setState_X({round(float(x), 2)});\n"
        f"t.setState_Y(ySign * {abs(round(float(y_abs), 2))});\n"
        "await t.done();\n"
        "return { id: t.getState_PrimitiveId(), align: t.getState_Align(), x: t.getState_X(), y: t.getState_Y() };"
    )


def build_black_dashed_bento_frames_payload(
    document_uuid: str,
    frames: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build native `easyeda sch frame apply` payload locked to `#000000` black dashed (`lineType=1`) Bento style."""
    norm: list[dict[str, Any]] = []
    for f in frames:
        r = f["rect"]
        min_x, min_y = snap5(r["minX"]), snap5(r["minY"])
        max_x, max_y = snap5(r["maxX"]), snap5(r["maxY"])
        norm.append(
            {
                "id": str(f["id"]),
                "title": str(f["title"]),
                "rect": {"minX": min_x, "minY": min_y, "maxX": max_x, "maxY": max_y},
                "titleX": snap5(f.get("titleX", min_x + 12)),
                "titleY": snap5(f.get("titleY", max_y - 8)),
                "fontSize": int(f.get("fontSize", 16)),
                "color": "#000000",
                "lineType": 1,
            }
        )
    return {"schemaVersion": 1, "documentId": document_uuid, "frames": norm}
