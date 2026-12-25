"""Unit tests for v4.6 P0 fixes: PP1 (multi-part SYS_LIB + dual cache + metadata parity) & PP17 (CPL DNP filter)."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

from agent_eda_flow import eda_client_bridge


def _make_valid_gerber_zip_b64() -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", "G04 top*\nM02*\n")
        zf.writestr("Gerber_BottomLayer.GBL", "G04 bot*\nM02*\n")
        zf.writestr("Gerber_BoardOutlineLayer.GKO", "G04 outline*\nM02*\n")
        zf.writestr("Drill_PTH_Through.DRL", "M48\nM30\n")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_minimal_bom_xlsx(rows: list[list[str]]) -> bytes:
    """Create a tiny valid OOXML `.xlsx` containing inline string cells."""
    sheet_rows_xml: list[str] = []
    for r_idx, row in enumerate(rows, 1):
        cells_xml: list[str] = []
        for c_idx, val in enumerate(row):
            col_letter = chr(ord("A") + c_idx)
            esc = val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            cells_xml.append(f'<c r="{col_letter}{r_idx}" t="inlineStr"><is><t>{esc}</t></is></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        "</worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def _make_390_ball_multipart_raw(*, fp_title: str = "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646") -> dict:
    """Build a realistic 4-unit 390-ball K230-like raw SYS_LIB device payload (98 + 98 + 97 + 97)."""
    unit_sizes = [98, 98, 97, 97]
    unit_names = ["K230.1", "K230.2", "K230.3", "K230.4"]
    sub_parts: list[dict] = []
    pads: list[dict] = []
    idx = 0
    for u_i, (u_name, u_cnt) in enumerate(zip(unit_names, unit_sizes, strict=True), 1):
        u_pins: list[dict] = []
        for local_i in range(u_cnt):
            idx += 1
            row_ch = chr(ord("A") + ((idx - 1) // 20))
            col_no = ((idx - 1) % 20) + 1
            ball = f"{row_ch}{col_no}"
            is_left = local_i % 2 == 0
            u_pins.append(
                {
                    "pinNumber": ball,
                    "pinName": f"BALL_{idx}",
                    "side": "left" if is_left else "right",
                    "direction": "IO",
                    "x": -120.0 if is_left else 120.0,
                    "y": float((local_i // 2) * 10 - 240),
                }
            )
            pads.append(
                {
                    "padNumber": ball,
                    "x": ((idx - 1) % 20) * 25.59 - 240.0,
                    "y": ((idx - 1) // 20) * 25.59 - 240.0,
                    "width": 12.0,
                    "height": 12.0,
                }
            )
        sub_parts.append(
            {
                "unit_index": u_i,
                "subPartName": u_name,
                "symbolUuid": f"sym-uuid-{u_i}",
                "pins": u_pins,
            }
        )
    return {
        "key": "C21264502",
        "name": "K230",
        "manufacturerPart": "K230",
        "manufacturer": "Canaan",
        "description": "RISC-V K230 Dual-Core AIoT SoC 390-ball BGA",
        "supplierId": "C21264502",
        "supplierFootprint": fp_title,
        "footprintName": fp_title,
        "footprint_title": fp_title,
        "symbolName": "K230",
        "uuid": "dev-k230-uuid",
        "libraryUuid": "0819f05c4eef4c71ace90d822a990e87",
        "designator": "U?",
        "otherProperty": {
            "Manufacturer": "Canaan",
            "Description": "RISC-V K230 Dual-Core AIoT SoC 390-ball BGA",
            "Supplier Footprint": fp_title,
            "Supplier Part": "C21264502",
            "Manufacturer Part": "K230",
            "Designator": "U?",
        },
        "subParts": sub_parts,
        "symbol": {
            "bodyBBox": {"minX": -100.0, "minY": -260.0, "maxX": 100.0, "maxY": 260.0},
            "pins": sub_parts[0]["pins"],
        },
        "footprint": {"name": fp_title, "title": fp_title, "pads": pads},
    }


def test_pp1_multipart_syslib_merges_4_subparts_390_pins_and_c99_warning() -> None:
    raw = _make_390_ball_multipart_raw()
    dev = eda_client_bridge.convert_resolved_syslib_to_verified_device(raw)

    assert dev is not None
    assert dev["lcsc"] == "C21264502"
    assert dev["mpn"] == "K230"
    assert len(dev["pins"]) == 390
    assert len(dev["pads"]) == 390
    assert dev["unit_count"] == 4
    assert len(dev["sub_parts"]) == 4
    assert sum(sp["pin_count"] for sp in dev["sub_parts"]) == 390

    # Every pin keeps unit_index (1..4) and matching sub_part_name
    assert {p["unit_index"] for p in dev["pins"]} == {1, 2, 3, 4}
    assert {p["sub_part_name"] for p in dev["pins"]} == {"K230.1", "K230.2", "K230.3", "K230.4"}
    assert sum(1 for p in dev["pins"] if p["unit_index"] == 1) == 98
    assert sum(1 for p in dev["pins"] if p["unit_index"] == 4) == 97

    # _C99* private footprint suffix warning emitted
    assert dev.get("warnings")
    assert any("_C99" in w for w in dev["warnings"])
    assert "_C99" in dev["warning"]

    # PP6 catalog metadata parity preserved verbatim
    assert dev["manufacturer"] == "Canaan"
    assert dev["description"] == "RISC-V K230 Dual-Core AIoT SoC 390-ball BGA"
    assert dev["supplierFootprint"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"
    assert dev["footprint_title"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"
    assert dev["otherProperty"]["Manufacturer"] == "Canaan"
    assert dev["otherProperty"]["Supplier Footprint"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"


def test_pp1_lcsc_get_pins_live_dual_cache_and_stale_pcache_refresh(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_tmp = tmp_path / "tmp"
    fake_home.mkdir()
    fake_tmp.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(eda_client_bridge.tempfile, "gettempdir", lambda: str(fake_tmp))

    # Pre-seed stale truncated 98-pin pcache entry for C21264502
    stale_pcache = fake_home / ".agent-eda-cache" / "syslib_pins_cache.json"
    stale_pcache.parent.mkdir(parents=True, exist_ok=True)
    stale_pcache.write_text(
        json.dumps({"C21264502": {"ok": True, "lcsc": "C21264502", "pin_count": 98, "pins": [{"num": "A1", "name": "OLD"}]}}),
        encoding="utf-8",
    )

    raw_390 = _make_390_ball_multipart_raw()
    with (
        patch("agent_eda_flow.eda_client_bridge.find_verified_device_pinout", return_value=None) as _mock_find,
        patch("agent_eda_flow.eda_client_bridge.get_live_jlc_bridge", return_value=None),
        patch("agent_eda_flow.eda_client_bridge._fetch_syslib_device_multipart_live", return_value=raw_390),
    ):
        res = eda_client_bridge.lcsc_get_pins("C21264502", live=True)

    assert res["ok"] is True
    assert res["pin_count"] == 390
    assert res["pinCount"] == 390
    assert res["unit_count"] == 4
    assert len(res["pins"]) == 390
    assert {p["unit_index"] for p in res["pins"]} == {1, 2, 3, 4}
    assert any("_C99" in w for w in res.get("warnings", []))
    assert res["manufacturer"] == "Canaan"
    assert res["description"] == "RISC-V K230 Dual-Core AIoT SoC 390-ball BGA"
    assert res["footprint_title"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"

    # Dual cache persistence: BOTH hydrated_pinouts.json AND agent-eda-syslib-geo-cache-v1.json
    hyd_path = fake_home / ".cache" / "agent-eda-flow" / "hydrated_pinouts.json"
    geo_path = fake_tmp / "agent-eda-syslib-geo-cache-v1.json"
    assert hyd_path.is_file()
    assert geo_path.is_file()

    hyd_data = json.loads(hyd_path.read_text(encoding="utf-8"))
    hyd_dev = next(d for d in hyd_data["devices"] if d["lcsc"] == "C21264502")
    assert len(hyd_dev["pins"]) == 390
    assert len(hyd_dev["pads"]) == 390
    assert hyd_dev["unit_count"] == 4
    assert hyd_dev["manufacturer"] == "Canaan"
    assert hyd_dev["footprint_title"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"
    assert any("_C99" in w for w in hyd_dev.get("warnings", []))

    geo_data = json.loads(geo_path.read_text(encoding="utf-8"))
    geo_key = json.dumps(["C21264502", "K230", ""], separators=(",", ":"))
    assert geo_key in geo_data
    geo_entry = geo_data[geo_key]
    assert len(geo_entry["symbol"]["pins"]) == 390
    assert len(geo_entry["footprint"]["pads"]) == 390
    assert geo_entry["unit_count"] == 4
    assert geo_entry["manufacturer"] == "Canaan"
    assert geo_entry["footprint_title"] == "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646"
    assert any("_C99" in w for w in geo_entry.get("warnings", []))

    # sch_builder-style lookup sees it immediately with zero manual bridging
    found = eda_client_bridge.find_verified_device_pinout("C21264502", include_hydrated=True, cache_path=hyd_path)
    assert found is not None
    assert len(found["pins"]) == 390


def test_pp1_incomplete_multipart_rpc_falls_through_and_plugin_subparts_only() -> None:
    raw_390 = _make_390_ball_multipart_raw(fp_title="BGA-390_L14.0-W14.0-P0.65-BL")
    assert not raw_390.get("warnings")

    # RPC returns only unit 1 pins while advertising 4 subParts -> must warn and fall through to CLI enumerator
    partial_rpc_item = {
        "lcsc": "C21264502",
        "mpn": "K230",
        "footprintName": "BGA-390_L14.0-W14.0-P0.65-BL",
        "subParts": ["K230.1", "K230.2", "K230.3", "K230.4"],
        "pins": raw_390["subParts"][0]["pins"],
    }
    pins_partial, sp_partial, warns_partial = eda_client_bridge._merge_syslib_multipart_pins(partial_rpc_item)
    assert len(pins_partial) == 98
    assert not sp_partial
    assert any("may be incomplete" in w for w in warns_partial)

    def _fake_bridge(method: str, params: dict, timeout_s: float) -> dict:
        assert method == "jlc_batch_resolve"
        return {"ok": True, "results": [{"idx": 0, "ok": True, "items": [partial_rpc_item]}]}

    with (
        patch("agent_eda_flow.eda_client_bridge.find_verified_device_pinout", return_value=None),
        patch("agent_eda_flow.eda_client_bridge._load_pins_cache", return_value={}),
        patch("agent_eda_flow.eda_client_bridge._save_pins_cache"),
        patch("agent_eda_flow.eda_client_bridge.save_hydrated_device_pinout", return_value=Path("/tmp/h.json")),
        patch("agent_eda_flow.eda_client_bridge.get_live_jlc_bridge", return_value=_fake_bridge),
        patch("agent_eda_flow.eda_client_bridge._fetch_syslib_device_multipart_live", return_value=raw_390) as mock_mp,
    ):
        res = eda_client_bridge.lcsc_get_pins("C21264502", live=True)

    mock_mp.assert_called_once_with("C21264502")
    assert res["pin_count"] == 390
    assert res["unit_count"] == 4
    assert not res.get("warnings")

    # Plugin item carrying pins strictly inside subParts[*] (empty top-level pins) must convert all 390 pins
    plugin_only_subparts = {
        "lcsc": "C21264502",
        "mpn": "K230",
        "manufacturer": "Canaan",
        "description": "K230 SoC",
        "supplierFootprint": "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646",
        "footprintName": "BGA-390_L14.0-W14.0-P0.65-BL_C9900054646",
        "subParts": raw_390["subParts"],
        "pads": raw_390["footprint"]["pads"],
    }
    conv = eda_client_bridge.convert_plugin_jlc_item_to_verified_device(plugin_only_subparts)
    assert conv is not None
    assert len(conv["pins"]) == 390
    assert conv["unit_count"] == 4
    assert any("_C99" in w for w in conv["warnings"])


def test_pp17_cpl_dnp_filter_english_utf8_sig_and_archive(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_en"
    pdir.mkdir()
    out_dir = tmp_path / "fab_en"

    bom_bytes = (
        "Comment,Designator,Footprint,LCSC Part Name\r\n"
        'K230D,U1,BGA-256,C42414902\r\n'
        '"10k,1%","R1, R2",R0603,C25804\r\n'
        "100nF,C1,C0603,C14663\r\n"
    ).encode("utf-8-sig")
    raw_cpl_bytes = (
        "Designator,Mid X,Mid Y,Layer,Rotation\r\n"
        "U1,50.0mm,40.0mm,Top,0\r\n"
        "R1,10.0mm,10.0mm,Top,90\r\n"
        "R2,12.0mm,10.0mm,Top,90\r\n"
        "C1,15.0mm,12.0mm,Top,180\r\n"
        "C65,20.0mm,20.0mm,Top,0\r\n"
        "C66,22.0mm,20.0mm,Top,0\r\n"
        "FID1,2.0mm,2.0mm,Top,0\r\n"
    ).encode("utf-8-sig")

    gerber_b64 = _make_valid_gerber_zip_b64()
    fake_payload = {
        "passed": True,
        "gerber": {"name": "Gerber", "size": len(base64.b64decode(gerber_b64)), "base64": gerber_b64},
        "bom": {"name": "BOM", "size": len(bom_bytes), "base64": base64.b64encode(bom_bytes).decode("ascii")},
        "cpl": {"name": "CPL", "size": len(raw_cpl_bytes), "base64": base64.b64encode(raw_cpl_bytes).decode("ascii")},
    }
    with patch("agent_eda_flow.eda_client_bridge.run_native_board_action", return_value=fake_payload):
        res = eda_client_bridge.export_client_fab_package(pdir, out_dir)

    assert res["ok"] is True
    assert res["cpl_dnp_filtered"] is True
    assert res["stripped_dnp_designators"] == ["C65", "C66"]

    backup_path = out_dir / "CPL_raw_with_dnp.csv"
    assert backup_path.is_file()
    assert backup_path.read_bytes() == raw_cpl_bytes

    filtered_bytes = (out_dir / "CPL.csv").read_bytes()
    assert filtered_bytes.startswith(b"\xef\xbb\xbf")
    filtered_txt = filtered_bytes.decode("utf-8-sig")
    for fitted_ref in ("U1", "R1", "R2", "C1", "FID1"):
        assert f"\n{fitted_ref}," in filtered_txt
    assert "C65" not in filtered_txt
    assert "C66" not in filtered_txt


def test_pp17_cpl_dnp_filter_chinese_utf16le_and_schematic_dnp_attrs(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_zh"
    pdir.mkdir()
    out_dir = tmp_path / "fab_zh"

    # Schematic .esch2 marks C65 via DEVICE Add into BOM=no, C66 via instance Add into BOM=No,
    # C10 via device=no overridden by instance=yes (must KEEP C10!).
    esch2_lines = [
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "DEVICE", "uuid": "dev-dnp"}) + "|",
        json.dumps({"type": "META"}) + "||" + json.dumps({"attributes": {"Add into BOM": "no"}}) + "|",
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "DEVICE", "uuid": "dev-fit"}) + "|",
        json.dumps({"type": "META"}) + "||" + json.dumps({"attributes": {"Add into BOM": "yes"}}) + "|",
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "SCH_PAGE", "uuid": "pg-1"}) + "|",
        # C65 inherits device DNP
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p65", "key": "Designator", "value": "C65"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p65", "key": "Device", "value": "dev-dnp"}) + "|",
        # C66 instance-level DNP override on fitted device
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p66", "key": "Designator", "value": "C66"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p66", "key": "Device", "value": "dev-fit"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p66", "key": "Add into BOM", "value": "No"}) + "|",
        # C10 instance-level YES override on DNP device (must NOT be stripped!)
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p10", "key": "Designator", "value": "C10"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p10", "key": "Device", "value": "dev-dnp"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"parentId": "p10", "key": "Add into BOM", "value": "yes"}) + "|",
    ]
    (pdir / "sheet1.esch2").write_text("\n".join(esch2_lines) + "\n", encoding="utf-8")

    # agent_sch_spec.json marks C67 as dnp: true
    (pdir / "agent_sch_spec.json").write_text(
        json.dumps(
            {
                "parts": [
                    {"id": "U1", "dnp": False},
                    {"id": "R1"},
                    {"id": "C10"},
                    {"id": "C67", "dnp": True},
                ]
            }
        ),
        encoding="utf-8",
    )

    # BOM accidentally leaked C65, yet schematic DNP rule MUST still strip C65, C66, C67!
    bom_bytes = ("位号\t器件\t封装\r\nU1\tK230D\tBGA-256\r\nR1\t10k\tR0603\r\nC10\t100nF\tC0603\r\nC65\t1pF\tC0402\r\n").encode(
        "utf-16-le"
    )
    bom_bytes = b"\xff\xfe" + bom_bytes
    raw_cpl_text = (
        "位号\t中心X\t中心Y\t图层\t角度\r\n"
        "U1\t50.0mm\t40.0mm\t顶层\t0\r\n"
        "R1\t10.0mm\t10.0mm\t顶层\t90\r\n"
        "C10\t12.0mm\t10.0mm\t底层\t180\r\n"
        "C65\t20.0mm\t20.0mm\t顶层\t0\r\n"
        "C66\t22.0mm\t20.0mm\t顶层\t0\r\n"
        "C67\t24.0mm\t20.0mm\t顶层\t0\r\n"
    )
    raw_cpl_bytes = b"\xff\xfe" + raw_cpl_text.encode("utf-16-le")

    gerber_b64 = _make_valid_gerber_zip_b64()
    fake_payload = {
        "passed": True,
        "gerber": {"name": "Gerber", "size": len(base64.b64decode(gerber_b64)), "base64": gerber_b64},
        "bom": {"name": "BOM", "size": len(bom_bytes), "base64": base64.b64encode(bom_bytes).decode("ascii")},
        "cpl": {"name": "CPL", "size": len(raw_cpl_bytes), "base64": base64.b64encode(raw_cpl_bytes).decode("ascii")},
    }
    with patch("agent_eda_flow.eda_client_bridge.run_native_board_action", return_value=fake_payload):
        res = eda_client_bridge.export_client_fab_package(pdir, out_dir)

    assert res["ok"] is True
    assert res["cpl_dnp_filtered"] is True
    assert res["stripped_dnp_designators"] == ["C65", "C66", "C67"]
    assert (out_dir / "CPL_raw_with_dnp.csv").read_bytes() == raw_cpl_bytes

    out_bytes = (out_dir / "CPL.csv").read_bytes()
    assert out_bytes.startswith(b"\xff\xfe")
    out_txt = out_bytes[2:].decode("utf-16-le")
    assert "位号\t中心X\t中心Y\t图层\t角度" in out_txt
    for fitted_ref in ("U1", "R1", "C10"):
        assert f"\n{fitted_ref}\t" in out_txt
    for dnp_ref in ("C65", "C66", "C67"):
        assert dnp_ref not in out_txt


def test_pp17_cpl_dnp_filter_gbk_xlsx_bom_and_clean_board_no_backup(tmp_path: Path) -> None:
    bom_xlsx = tmp_path / "BOM.xlsx"
    bom_xlsx.write_bytes(
        _make_minimal_bom_xlsx(
            [
                ["Comment", "Designator", "Footprint"],
                ["10k", "R1, R2", "0603"],
                ["100nF", "C1", "0603"],
            ]
        )
    )
    cpl_gbk = tmp_path / "CPL.csv"
    raw_gbk = (
        "位号,中心X,中心Y,图层,角度\r\n"
        "R1,1.0,2.0,顶层,0\r\n"
        "R2,3.0,2.0,顶层,0\r\n"
        "C1,5.0,2.0,底层,90\r\n"
        "C65,7.0,2.0,顶层,0\r\n"
    ).encode("gb18030")
    cpl_gbk.write_bytes(raw_gbk)

    info = eda_client_bridge.filter_cpl_dnp_rows(cpl_gbk, bom_path=bom_xlsx)
    assert info["cpl_dnp_filtered"] is True
    assert info["stripped_dnp_designators"] == ["C65"]
    assert (tmp_path / "CPL_raw_with_dnp.csv").read_bytes() == raw_gbk
    filtered_gbk_txt = cpl_gbk.read_bytes().decode("gb18030")
    assert "顶层" in filtered_gbk_txt
    assert "R1" in filtered_gbk_txt and "R2" in filtered_gbk_txt and "C1" in filtered_gbk_txt
    assert "C65" not in filtered_gbk_txt

    # Clean board with zero DNP leaks -> must NOT create CPL_raw_with_dnp.csv
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean_bom = clean_dir / "BOM.csv"
    clean_bom.write_text("Designator,Comment\nR1,10k\nC1,100nF\n", encoding="utf-8")
    clean_cpl = clean_dir / "CPL.csv"
    clean_bytes = b"Designator,Mid X,Mid Y,Layer,Rotation\nR1,1mm,2mm,Top,0\nC1,3mm,4mm,Top,90\n"
    clean_cpl.write_bytes(clean_bytes)

    clean_info = eda_client_bridge.filter_cpl_dnp_rows(clean_cpl, bom_path=clean_bom)
    assert clean_info["cpl_dnp_filtered"] is True
    assert clean_info["stripped_dnp_designators"] == []
    assert not (clean_dir / "CPL_raw_with_dnp.csv").exists()
    assert clean_cpl.read_bytes() == clean_bytes
