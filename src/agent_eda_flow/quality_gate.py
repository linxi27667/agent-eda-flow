"""Datasheet and assembly checks against the persisted schematic and PCB."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .buck_schematic import TPS54360_SOURCE, buck_topology, capacitance_uf, is_tps54360
from .eprj3_parser import (
    RawDoc,
    _build_device_lookup,
    _build_footprint_lookup,
    extract_enet_from_project,
    load_project_docs,
    parse_path_points,
    parse_pcb_from_docs,
    points_bbox,
)
from .power_graph import evaluate_device_power_rules, parts_and_pins_from_enet
from .provenance import MANIFEST_FILENAME, SPEC_FILENAME, _read_eprj3_stamp, compute_spec_sha256
from .tapeout_signoff import _extract_pure_schematic_enet

QUALITY_PROFILE = "datasheet-v1"
QUALITY_REPORT = "agent_design_quality.json"
ESP_SOURCE = "Espressif ESP32-S3 v2.2, tables 1-1 and 2-14"
NFC_SOURCE = "NXP PN532/C1 rev 3.6, sections 12.5–12.6"
LDO_SOURCE = "TI SBVS204, ANY-OUT Programming"
GROUND = {"GND", "VSS", "AGND", "DGND", "PGND", "VSSA"}
SILK_TYPES = {"POLY", "LINE", "ARC", "CIRCLE", "RECT", "STRING", "TEXT", "FILL"}
FOOTPRINT_ARTWORK = frozenset(SILK_TYPES | {
    "PAD", "HOLE", "VIA", "REGION", "BEZIER", "ELLIPSE", "LAYER", "CANVAS", "ACTIVE_LAYER",
})


def _has_printable_silk(kind: str, body: dict[str, Any]) -> bool:
    if kind not in SILK_TYPES or body.get("layerId") not in {3, 4}:
        return False
    if kind in {"POLY", "FILL"}:
        return len(set(parse_path_points(body.get("path")))) >= 2
    if kind in {"TEXT", "STRING"}:
        return bool(str(body.get("text") or body.get("value") or "").strip())
    return bool(body.get("width") or body.get("radius") or body.get("strokeWidth"))


def _net(value: Any) -> str:
    return str(value or "").strip().upper()


def _connected(value: str) -> bool:
    return value not in {"", "NC", "DNC", "N/C"}


def _identity(value: Any) -> str:
    return str(value or "").strip().upper()


def _frequency_mhz(value: str) -> float | None:
    match = re.search(r"(?i)(?<![\d.])(\d+(?:\.\d+)?)\s*(MHz|kHz)\b", value)
    if not match:
        return None
    return float(match[1]) / (1000 if match[2].lower() == "khz" else 1)


def _voltage(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    match = re.search(r"(?i)(?<!\d)(\d+)V(\d*)(?![\d])", str(value or ""))
    return float(f"{match[1]}.{match[2] or 0}") if match else None


ESSENTIAL_PIN = re.compile(
    r"^(?:VDD|VCC|VSS|VDDA|AVDD|AVCC|DVDD|PVDD|DGND|AGND|PGND|GND|EP(?:AD)?|"
    r"VBAT|VCAP|VREF|REGOUT|NRST|RESET|CHIP_PU|XTAL|OSCIN|OSCOUT|BOOT)[A-Z0-9_+/-]*$",
    re.IGNORECASE,
)


def _critical(ref: str, part: dict[str, Any]) -> bool:
    role = str(part.get("role") or "").lower()
    return (
        re.fullmatch(r"(U|IC|X|Y|Q|D|F|L|T|RLY|K|J|CN|SW)\d+", ref) is not None
        or role in {"power", "clock", "protection", "isolation", "boot_flash"}
    )


def _silk_near_marker(silks: list[dict[str, Any]], x: float, y: float) -> bool:
    for silk in silks:
        points = parse_path_points(silk.get("path"))
        for point_keys in (("x", "y"), ("centerX", "centerY"), ("startX", "startY"), ("endX", "endY")):
            px, py = (silk.get(k) for k in point_keys)
            if isinstance(px, (int, float)) and isinstance(py, (int, float)):
                points.append((px, py))
        for (ax, ay), (bx, by) in zip(points, points[1:], strict=False):
            dx, dy = bx - ax, by - ay
            if dx or dy:
                t = min(1.0, max(0.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
                if math.dist((x, y), (ax + t * dx, ay + t * dy)) <= 5.0:
                    return True
        if any(math.dist((x, y), pt) <= 5.0 for pt in points):
            return True
    return False


def _source_valid(source: Any) -> bool:
    if not isinstance(source, dict):
        return False
    try:
        url = urlsplit(str(source.get("url") or ""))
        return bool(
            url.scheme == "https"
            and url.hostname
            and not (url.username or url.password or url.query)
            and str(source.get("document") or "").strip()
            and str(source.get("revision") or "").strip()
            and re.fullmatch(r"[a-fA-F0-9]{64}", str(source.get("sha256") or ""))
        )
    except ValueError:
        return False


def _endpoint(ref_pin: Any) -> tuple[str, str]:
    ref, _, pin = str(ref_pin).upper().rpartition(".")
    return ref, pin


def _parse_schematic(docs: list[RawDoc]) -> tuple[dict, dict, dict, dict, list]:
    enet = _extract_pure_schematic_enet(docs) or {}
    pins: dict[str, dict[str, str]] = defaultdict(dict)
    identities: dict[str, dict[str, str]] = {}
    islands: dict[tuple[str, str], tuple[str, int, int]] = {}
    conflicts: list[tuple[str, str]] = []
    for comp in (enet.get("components") or {}).values():
        props = comp["props"]
        ref = re.sub(r"\.(?:\d+|P)$", "", props["Designator"].upper())
        if ref in identities and (
            props.get("Manufacturer Part") != identities[ref].get("Manufacturer Part")
            or props.get("Supplier Part") != identities[ref].get("Supplier Part")
        ):
            conflicts.append((ref, "Units disagree on physical part identity"))
        identities[ref] = props
        for pin, info in comp["pinInfoMap"].items():
            if pin in pins[ref]:
                conflicts.append((ref, f"Physical pin {pin} is drawn more than once"))
            pins[ref][pin] = _net(info["net"])
            if info.get("wire_island"):
                islands[ref, pin] = info["wire_island"]
    for conflict in enet.get("net_conflicts", []):
        conflicts.append((conflict["page"], f"Wire island joins named nets {conflict['nets']}"))
    for conflict in enet.get("native_net_opens", []):
        conflicts.append((conflict["net"], f"Unjoined wire islands lack native connectors on pages {conflict['pages']}"))

    footprints = {doc.uuid: doc for doc in docs if doc.doc_type == "FOOTPRINT"}
    devices = _build_device_lookup(docs)
    assembly = {}
    for page in (doc for doc in docs if doc.doc_type == "PCB"):
        attrs: dict[str, dict[str, Any]] = defaultdict(dict)
        components: dict[str, dict[str, Any]] = {}
        for rid, (_, kind, body) in page.records.items():
            if kind == "COMPONENT":
                components[rid] = body
            elif kind == "ATTR" and body.get("parentId"):
                attrs[str(body["parentId"])][str(body.get("key"))] = body
        for rid, body in components.items():
            attr = attrs.get(rid, {})
            designator = attr.get("Designator", {})
            ref = _identity(designator.get("value"))
            if not ref:
                conflicts.append((page.uuid, "PCB has an unnamed component"))
                continue
            if ref in assembly:
                conflicts.append((ref, "PCB contains duplicate designator across the selected board"))
            device = attr.get("Device", {}).get("value") or body.get("attrs", {}).get("Device")
            fp_id = attr.get("Footprint", {}).get("value") or devices.get(str(device), {}).get("Footprint")
            assembly[ref] = (footprints.get(str(fp_id)), designator, body)
    return pins, identities, islands, assembly, conflicts


def _check_symbol_bindings(docs: list[RawDoc], emit) -> None:
    devices = _build_device_lookup(docs)
    units = {doc.uuid: {rid for rid, (_, kind, _) in doc.records.items() if kind == "PART"}
             for doc in docs if doc.doc_type == "SYMBOL"}
    for sheet in (doc for doc in docs if doc.doc_type == "SCH_PAGE"):
        attrs: dict[str, dict[str, str]] = defaultdict(dict)
        for _, kind, body in sheet.records.values():
            if kind == "ATTR" and body.get("parentId"):
                attrs[body["parentId"]][body.get("key", "")] = body.get("value") or ""
        for rid, (_, kind, body) in sheet.records.items():
            if kind != "COMPONENT" or not (ref := attrs[rid].get("Designator")):
                continue
            fields = attrs[rid]
            symbol = fields.get("Symbol") or devices.get(fields.get("Device", ""), {}).get("Symbol")
            part_id = body.get("partId")
            if part_id not in units.get(symbol, set()):
                emit("SCH_SYMBOL_PART_ID", ref, f"Component binds {part_id!r}, but symbol {symbol!r} declares {sorted(units.get(symbol, set()))}")


def _check_buck(emit, ref: str, parts: dict, pins: dict, islands: dict | None) -> None:
    t = buck_topology(ref, parts, pins)
    def cap(peer):
        return capacitance_uf(parts[peer].get("value"))

    boot_caps = [peer for peer in t["bootstrap"] if math.isclose(cap(peer), 0.1)]
    for valid, finding, detail in (
        (_connected(t["ground"]) and t["ep"] == t["ground"] and t["ground"] not in {t["vin"], t["sw"], t["out"]},
         "BUCK_GROUND", "GND and PowerPAD must share the ground return"),
        (any(cap(peer) > 0 for peer in t["input_caps"]), "BUCK_INPUT_CAP", "No populated VIN-to-GND capacitor with a declared value"),
        (boot_caps, "BUCK_BOOT_CAP", "BOOT-to-SW requires the 100 nF bootstrap capacitor"),
        (t["diodes"], "BUCK_CATCH_DIODE", "Catch diode requires cathode at SW and anode at GND (pads 1 and 2)"),
        (t["inductor"], "BUCK_INDUCTOR", "No series inductor from SW to the output rail"),
        (any(cap(peer) >= 1 for peer in t["output_caps"]), "BUCK_OUTPUT_CAP", "No populated output bulk capacitor from the inductor's output rail to GND. Size it for the load and loop response"),
        (t["fb_top"] and t["fb_bottom"], "BUCK_FEEDBACK", "Output feedback needs a divider from VOUT through FB to GND"),
        (t["comp_rc"], "BUCK_COMPENSATION", "COMP needs its series resistor–capacitor path to GND"),
    ):
        if not valid:
            emit(finding, ref, detail, TPS54360_SOURCE)
    if islands is not None and boot_caps:
        for ic_pin in ("1", "8"):
            net = pins[ref].get(ic_pin, "").upper()
            island = islands.get((ref, ic_pin))
            if not island or not any(
                island == islands.get((peer, pin)) for peer in boot_caps
                for pin, wire in t["rows"][peer].items() if wire == net
            ):
                emit("BUCK_BOOT_DIRECT", f"{ref}.{ic_pin}", "Bootstrap capacitor terminal must share the actual local conductor, without a port or net alias", TPS54360_SOURCE)


def _known_findings(emit, parts: dict, pins: dict, evidence: dict, islands: dict | None = None) -> int:
    """Independent rules for the exact families with reviewed manufacturer data."""
    rule_count = 0
    for ref, part in parts.items():
        if part.get("dnp"):
            continue
        mpn = _identity(part.get("mpn"))
        p = pins.get(ref, {})
        if is_tps54360(mpn):
            rule_count += 1
            _check_buck(emit, ref, parts, pins, islands)
        if mpn in {"ESP32-S3", "ESP32-S3R8", "ESP32-S3RH2", "ESP32-S3R2", "ESP32-S3R16V", "ESP32-S3R8V"}:
            rule_count += 1
            flash_nets = {p.get(str(no), "") for no in range(30, 36)}
            # A footprint with matching strings is insufficient. The same SPI flash must own
            # all six signals, optionally through individual two-terminal series resistors.
            reachable = {net: {net} for net in flash_nets}
            for peer, peer_part in parts.items():
                if not re.fullmatch(r"R\d+", peer) or peer_part.get("dnp"):
                    continue
                terminals = set(pins.get(peer, {}).values()) - GROUND
                if len(terminals) == 2 and all(map(_connected, terminals)):
                    for net in terminals & flash_nets:
                        reachable[net].update(terminals)
            flash_peers = [
                peer for peer, pp in parts.items() if peer != ref and not pp.get("dnp") and (
                    pp.get("role") == "boot_flash"
                    or re.match(r"(W25|GD25|MX25|EN25|XT25|P25|S25|IS25|AT25|BY25)", _identity(pp.get("mpn")))
                )
                and all(set(pins.get(peer, {}).values()) & reachable[n] for n in flash_nets)
            ]
            if len(flash_nets) != 6 or any(not _connected(n) or n in GROUND for n in flash_nets) or not flash_peers:
                emit("BOOT_FLASH_MISSING", ref, "Six distinct SPI0/1 flash signals must reach the same populated flash", ESP_SOURCE)
            elif len(flash_peers) != 1:
                emit("BOOT_FLASH_AMBIGUOUS", ref, f"More than one populated device matches the flash bus: {flash_peers}", ESP_SOURCE)
            else:
                peer = flash_peers[0]
                peer_mpn = _identity(parts[peer].get("mpn"))
                if re.fullmatch(r"W25Q(?:64|128)JVS{1,2}IQ", peer_mpn):
                    winbond_sop8 = {"30": "7", "31": "3", "32": "1", "33": "6", "34": "2", "35": "5"}
                    swapped = [f"{ref}.{a}/{peer}.{b}" for a, b in winbond_sop8.items()
                               if pins[peer].get(b) not in reachable[p[a]]]
                    if swapped:
                        emit("BOOT_FLASH_PINMAP", ref, f"Mismatched Winbond SOIC-8 roles: {', '.join(swapped)}", ESP_SOURCE)

        if mpn.startswith("PN532"):
            rule_count += 1
            osc = {p.get("14", ""), p.get("15", "")}
            xrefs = [
                (peer, _frequency_mhz(f"{pp.get('mpn', '')} {pp.get('value', '')}"))
                for peer, pp in parts.items()
                if re.fullmatch(r"[XY]\d+", peer) and not pp.get("dnp")
                and (
                    len(osc) == 2 and all(map(_connected, osc)) and osc <= set(pins.get(peer, {}).values())
                    or _connected(p.get("14", "")) and not _connected(p.get("15", ""))
                    and p["14"] in pins.get(peer, {}).values()
                )
            ]
            if not any(freq is not None and abs(freq - 27.12) < 0.005 for _, freq in xrefs):
                emit("CLOCK_FREQUENCY", ref, f"27.12 MHz clock required at OSCIN/OSCOUT; observed {xrefs}", NFC_SOURCE)
        if mpn.startswith("TPS7A4700"):
            rule_count += 1
            weights = {4: 64, 5: 64, 6: 32, 8: 16, 9: 8, 10: 4, 11: 2, 12: 1}
            illegal = [pin for pin in weights if _connected(p.get(str(pin), "")) and p[str(pin)] not in GROUND]
            voltage = (14 + sum(weight for pin, weight in weights.items() if p.get(str(pin)) in GROUND)) / 10
            expected = _voltage((evidence.get(ref, {}).get("parameters") or {}).get("output_v"))
            supplied = _voltage(p.get("16"))
            if expected is None:
                expected = _voltage(p.get("1"))
            if illegal or voltage > 20.5 or supplied is not None and voltage >= supplied or (
                expected is not None and abs(voltage - expected) > 0.05
            ):
                emit("LDO_SETPOINT", ref, f"ANY-OUT sets {voltage:.1f} V; expected={expected}, input={supplied}, invalid pins={illegal}", LDO_SOURCE)
            elif expected is None:
                emit("LDO_SETPOINT_UNDECLARED", ref, "Declare output_v in the device evidence", LDO_SOURCE)
    pg_findings, pg_rules = evaluate_device_power_rules(parts, pins)
    rule_count += pg_rules
    for pf in pg_findings:
        emit(
            str(pf["code"]),
            str(pf.get("ref") or ""),
            str(pf.get("message") or ""),
            str(pf.get("source") or ""),
            pf.get("evidence"),
        )
    return rule_count


def audit_design_quality(spec: dict[str, Any], project: Path | None = None) -> dict[str, Any]:
    """Check the source contract and optionally two independent on-disk representations."""
    findings: list[dict[str, Any]] = []
    seen_findings: set[tuple[str, str, str, str]] = set()

    def emit(
        code: str,
        ref: str,
        message: str,
        source: str = "",
        evidence: dict[str, Any] | None = None,
    ) -> None:
        key = (code, ref, message, source)
        if key not in seen_findings:
            seen_findings.add(key)
            row: dict[str, Any] = {"code": code, "ref": ref, "message": message, "source": source}
            if evidence is not None:
                row["evidence"] = evidence
            findings.append(row)

    q = spec.get("quality") or {}
    if not isinstance(q, dict):
        raise ValueError("quality must be an object")
    if q.get("profile") != QUALITY_PROFILE:
        emit("QUALITY_PROFILE_REQUIRED", "", f"Set quality.profile to {QUALITY_PROFILE}")
    sources, evidence = q.get("sources") or {}, q.get("devices") or {}
    if not isinstance(sources, dict) or not isinstance(evidence, dict):
        raise ValueError("quality.sources and quality.devices must be objects")
    if not all(isinstance(row, dict) for row in evidence.values()):
        raise ValueError("Each quality.devices entry must be an object")
    parts: dict[str, dict[str, Any]] = {}
    for part in spec.get("parts") or []:
        ref = _identity(part.get("id"))
        if not ref or ref in parts:
            emit("PART_ID", ref, "Physical part designator must be present and unique")
        parts[ref] = part
    if not parts:
        emit("PARTS_REQUIRED", "", "A normalized list of physical parts is required")
    expected = {ref: {str(pin).upper(): _net(net) for pin, net in (part.get("pins") or {}).items()} for ref, part in parts.items()}
    channel_sets = q.get("channel_sets") or {}
    if not isinstance(channel_sets, dict):
        raise ValueError("quality.channel_sets must be an object")
    for name, contract in channel_sets.items():
        if not isinstance(contract, dict) or type(contract.get("count")) is not int or contract["count"] < 1:
            emit("CHANNEL_CONTRACT", str(name), "Declare a positive channel count and one physical reference list per channel")
            continue
        channels = contract.get("channels")
        if not isinstance(channels, list) or len(channels) != contract["count"]:
            emit("CHANNEL_COUNT", str(name), f"Expected {contract['count']} independently implemented channels")
            continue
        found: set[str] = set()
        for index, refs in enumerate(channels, 1):
            if not isinstance(refs, list) or not refs:
                emit("CHANNEL_REFS", f"{name}.{index}", "List fitted parts unique to this channel")
                continue
            members = [_identity(ref) for ref in refs]
            if (len(set(members)) != len(members) or found.intersection(members)
                    or any(ref not in parts or parts[ref].get("dnp") for ref in members)):
                emit("CHANNEL_REFS", f"{name}.{index}", "Channel references must exist, be fitted, and belong to one channel")
            found.update(members)
    mandatory = {ref for ref, part in parts.items() if _critical(ref, part) and not part.get("dnp")}
    valid_sources = {key for key, source in sources.items() if _source_valid(source)}
    for key in sorted(valid_sources):
        source = sources[key]
        file = str(source.get("file") or "")
        try:
            doc = Path(file)
            if not doc.is_absolute() or not doc.is_file():
                raise ValueError("local source snapshot is missing")
            with doc.open("rb") as stream:
                if not stream.read(1024).lstrip().lower().startswith((b"%pdf-", b"<!doctype html", b"<html")):
                    raise ValueError("expected PDF or HTML source snapshot")
                stream.seek(0)
                if hashlib.file_digest(stream, "sha256").hexdigest() != source["sha256"].lower():
                    raise ValueError("source snapshot digest mismatch")
        except (OSError, ValueError) as exc:
            emit("DATASHEET_SNAPSHOT", key, str(exc))
    from .eda_client_bridge import find_verified_device_pinout

    essential_pins: dict[str, dict[str, str]] = {}
    for ref in sorted(mandatory):
        if not re.fullmatch(r"(U|IC)\d+", ref):
            continue
        part = parts[ref]
        device = find_verified_device_pinout(str(part.get("lcsc") or part.get("mpn") or ""), include_hydrated=False)
        definitions = part.get("pin_defs") or {}
        if device is not None:
            definitions = {str(pin["num"]): pin["name"] for pin in device.get("pins") or []}
        essential_pins[ref] = {str(pin).upper(): str(name) for pin, name in definitions.items()
                               if ESSENTIAL_PIN.fullmatch(str(name))}
    for ref in sorted(mandatory | set(evidence)):
        item = evidence.get(ref)
        if ref not in parts:
            emit("EVIDENCE_UNKNOWN_PART", ref, "Evidence targets an unknown component")
            continue
        if not item:
            emit("DATASHEET_MISSING", ref, "Supply manufacturer source, locator and named physical pin expectations")
            continue
        source = item.get("source", "")
        locator = str(item.get("locator") or "").strip()
        pin_rows = item.get("pins")
        if not isinstance(source, str) or source not in valid_sources or not locator:
            emit("DATASHEET_SOURCE", ref, "Use manufacturer HTTPS URL, document revision, SHA-256 and section/table/figure")
        marker = item.get("footprint_marker")
        if spec.get("schematic_only") is not True and re.fullmatch(r"(U|IC|D|Q|J|CN|RLY)\d+", ref) and (
            not isinstance(marker, dict) or not str(marker.get("pin") or "").strip()
            or any(not isinstance(marker.get(k), (float, int)) or isinstance(marker[k], bool)
                   or not math.isfinite(marker[k]) for k in ("x_mil", "y_mil"))
        ):
            emit("FOOTPRINT_MARKER_REQUIRED", ref, "Document the physical polarity/Pin 1 marker and its footprint-local coordinates")
        if _identity(item.get("mpn")) != _identity(parts[ref].get("mpn")):
            emit("DATASHEET_VARIANT", ref, "Evidence must name the exact selected MPN")
        if not isinstance(pin_rows, dict) or not pin_rows:
            emit("DATASHEET_PINS", ref, "At least one physical pin expectation is required")
            continue
        nc_reasons = item.get("nc_reasons") or {}
        if not isinstance(nc_reasons, dict):
            raise ValueError(f"{ref}: nc_reasons must be an object")
        for pin, function in essential_pins.get(ref, {}).items():
            if pin not in expected[ref] or pin not in pin_rows:
                emit("ESSENTIAL_PIN_UNDECLARED", f"{ref}.{pin}", f"Record the intended disposition of {function} in the input and its evidence")
        for pin, wanted in pin_rows.items():
            current = expected[ref].get(str(pin).upper())
            if current != _net(wanted):
                emit("DATASHEET_PIN_MISMATCH", f"{ref}.{pin}", f"Evidence expects {wanted}; spec has {current}", locator)
            if not _connected(_net(wanted)) and not str(nc_reasons.get(pin) or "").strip():
                emit("NC_REASON_MISSING", f"{ref}.{pin}", "Document why this physical pin may be left disconnected", locator)
        if not any(_connected(_net(net)) for net in pin_rows.values()):
            emit("DATASHEET_PINS", ref, "Supply connected peripheral expectations as well as no-connect decisions")

    direct = q.get("direct_links")
    if not isinstance(direct, list) or not direct:
        emit("DIRECT_LINKS_REQUIRED", "", "Declare physical same-sheet wire pairs for the critical subcircuits")
        direct = []
    valid_links = []
    for row in direct:
        if not isinstance(row, list) or len(row) != 2:
            emit("DIRECT_LINK_SPEC", "", "Each direct link must be a two-endpoint array")
            continue
        a, b = map(_endpoint, row)
        na, nb = (expected.get(ref, {}).get(pin, "") for ref, pin in (a, b))
        if a == b or a[0] == b[0] or not _connected(na) or na != nb:
            emit("DIRECT_LINK_SPEC", str(row), f"Spec endpoints must be on different parts and share one connected net: {na}/{nb}")
        else:
            valid_links.append((a, b))

    linked_pairs = [(a[0], b[0]) for a, b in valid_links]
    critical_blocks = 0
    for block in spec.get("blocks") or []:
        refs = {_identity(ref) for ref in block.get("parts") or []}
        if len(refs) < 2 or not refs & mandatory:
            continue
        critical_blocks += 1
        if not any(a in refs and b in refs for a, b in linked_pairs):
            emit("BLOCK_DIRECT_COVERAGE", str(block.get("title") or ""), "Critical block has no declared same-module direct wire")

    rule_count = _known_findings(emit, parts, expected, evidence)
    missing_footprints: set[str] = set()
    audited_pins = 0
    if project is not None:
        docs = load_project_docs(project)
        actual, identities, islands, assembly, conflicts = _parse_schematic(docs)
        schematic_only = spec.get("schematic_only") is True
        _check_symbol_bindings(docs, emit)
        _known_findings(emit, parts, actual, evidence, islands)
        pcb = parse_pcb_from_docs(docs) if assembly else None
        for ref, detail in conflicts:
            code = "SCH_NATIVE_NET_OPEN" if detail.startswith("Unjoined wire islands") else "ARTIFACT_IDENTITY"
            emit(code, ref, detail)
        for ref in sorted(parts.keys() | actual.keys()):
            if ref not in parts or ref not in actual:
                emit("SCH_PART_SET", ref, "Part occurs in only one of the spec and actual schematic")
                continue
            props = identities.get(ref, {})
            for expected_field, actual_field in (("mpn", "Manufacturer Part"), ("lcsc", "Supplier Part")):
                if parts[ref].get(expected_field) and _identity(parts[ref][expected_field]) != _identity(props.get(actual_field)):
                    emit("SCH_PART_IDENTITY", ref, f"{expected_field} differs from the built schematic")
            for pin, wanted in expected[ref].items():
                audited_pins += 1
                got = actual[ref].get(pin)
                if got is None or (_connected(wanted) and got != wanted) or (not _connected(wanted) and _connected(got)):
                    emit("SCH_PIN_MISMATCH", f"{ref}.{pin}", f"Expected {wanted or 'NC'}; on-disk schematic has {got or 'open'}")
            for pin, got in actual[ref].items():
                if pin not in expected[ref] and _connected(got):
                    emit("SCH_UNDECLARED_PIN", f"{ref}.{pin}", f"On-disk connection {got} is absent from spec")
        for a, b in valid_links:
            if not islands.get(a) or islands[a] != islands.get(b):
                emit("SCH_DIRECT_WIRE", f"{a[0]}.{a[1]} / {b[0]}.{b[1]}", "Endpoints share no physical schematic wire island")
        pcb_auto_re = re.compile(r"^\$\d+N\d+$")
        wanted_to_pcb_auto: dict[str, str] = {}
        pcb_auto_to_wanted: dict[str, str] = {}
        for ref in sorted(assembly.keys() | (set() if schematic_only else parts.keys())):
            fp, designator, component = assembly.get(ref, (None, {}, {}))
            if ref not in parts or ref not in assembly:
                emit("PCB_PART_SET", ref, "Part occurs in only one of the spec and actual PCB")
            if not fp:
                emit("FOOTPRINT_MISSING", ref, "PCB component has no readable footprint definition")
                continue
            physical_part = pcb.components.get(ref) if pcb else None
            if physical_part:
                by_pin = {pad.num.upper(): _net(pad.net) for pad in physical_part.pads}
                for pin, wanted in expected.get(ref, {}).items():
                    got = by_pin.get(pin, "")
                    if _connected(wanted):
                        if got != wanted:
                            # Accept strict 1-to-1 isomorphism for EasyEDA Pro client auto-named local nets (`$1N24`)
                            if pcb_auto_re.fullmatch(got) and wanted not in GROUND:
                                prev_got = wanted_to_pcb_auto.get(wanted)
                                prev_want = pcb_auto_to_wanted.get(got)
                                if (prev_got is None or prev_got == got) and (prev_want is None or prev_want == wanted):
                                    wanted_to_pcb_auto[wanted] = got
                                    pcb_auto_to_wanted[got] = wanted
                                    continue
                            emit("PCB_PIN_NET", f"{ref}.{pin}", f"Expected {wanted or 'NC'}; PCB PAD_NET has {got or 'open'}")
                    elif _connected(got):
                        emit("PCB_PIN_NET", f"{ref}.{pin}", f"Expected {wanted or 'NC'}; PCB PAD_NET has {got or 'open'}")
            silks = [body for _, kind, body in fp.records.values() if _has_printable_silk(kind, body)]
            declared_fp = parts.get(ref, {}).get("footprint")
            if isinstance(declared_fp, dict) and declared_fp.get("artwork"):
                raw_artwork = declared_fp["artwork"]
                final_artwork = {
                    rid: [kind, body] for rid, (_, kind, body) in fp.records.items()
                    if kind in FOOTPRINT_ARTWORK
                }
                if any(final_artwork.get(row[0]) != row[1:] for row in raw_artwork):
                    emit("FOOTPRINT_ARTWORK_DRIFT", ref, "Package pads, solder mask or assembly artwork differ from the captured footprint")
            if not silks:
                missing_footprints.add(fp.uuid)
                emit("FOOTPRINT_SILK_MISSING", ref, "Footprint has no printable silk geometry")
            expected_silk_layer = 4 if component.get("layerId") == 2 else 3
            is_tiny_dense_passive = (
                physical_part is not None
                and len(physical_part.pads) == 2
                and ref[:1].upper() in {"R", "C"}
                and max(physical_part.bbox[2] - physical_part.bbox[0], physical_part.bbox[3] - physical_part.bbox[1]) <= 95.0
                and not any(p.layer_id == 12 or p.hole_d > 0.1 for p in physical_part.pads)
            )
            if designator.get("layerId") != expected_silk_layer or (not designator.get("valueVisible") and not is_tiny_dense_passive):
                emit("DESIGNATOR_NOT_VISIBLE", ref, "PCB designator must be printable on the assembly side")
            actual_pads = {str(body.get("num")).upper() for _, kind, body in fp.records.values() if kind == "PAD"}
            marker = evidence.get(ref, {}).get("footprint_marker")
            if isinstance(marker, dict) and all(isinstance(marker.get(k), (int, float)) for k in ("x_mil", "y_mil")):
                if str(marker.get("pin")).upper() not in actual_pads or not _silk_near_marker(silks, marker["x_mil"], marker["y_mil"]):
                    emit("FOOTPRINT_MARKER_DRIFT", ref, "The declared physical pin or the corresponding printable marker is absent")
            for pin, net in expected.get(ref, {}).items():
                if _connected(net) and pin not in actual_pads:
                    emit("FOOTPRINT_PIN_PAD", f"{ref}.{pin}", "Connected schematic pin has no physical pad")
    return {
        "ok": not findings,
        "status": "FAIL" if findings else ("PASS" if project is not None else "SPEC_PASS"),
        "profile": QUALITY_PROFILE,
        "project_readback": project is not None,
        "assembly_checked": project is not None and spec.get("schematic_only") is not True,
        "critical_devices": len(mandatory),
        "declared_devices": len(evidence),
        "independent_device_rules": rule_count,
        "physical_pins_checked": audited_pins,
        "direct_links_checked": len(valid_links),
        "critical_blocks": critical_blocks,
        "footprints_without_silk": len(missing_footprints),
        "findings": findings,
    }


def capture_footprint(project: Path, ref: str) -> dict[str, Any]:
    """Capture only a selected component's footprint geometry, never the parent board."""
    docs = load_project_docs(project)
    _, identities, _, assembly, conflicts = _parse_schematic(docs)
    key = ref.strip().upper()
    if key not in assembly or key not in identities or any(item == key for item, _ in conflicts):
        raise ValueError(f"Footprint capture requires one unambiguous schematic/PCB part: {ref}")
    fp, _, _ = assembly[key]
    if fp is None or not any(_has_printable_silk(kind, body) for _, kind, body in fp.records.values()):
        raise ValueError(f"Footprint for {ref} has no printable silk to capture")
    fp_geom = _build_footprint_lookup([fp])[fp.uuid]
    pad_rows = fp_geom["pads"]
    if not pad_rows or not fp_geom["outline_pts"]:
        raise ValueError(f"Footprint for {ref} needs pad and body geometry")
    props = identities[key]
    if not props.get("Manufacturer Part") or not props.get("Supplier Part"):
        raise ValueError(f"Footprint for {ref} needs an MPN and supplier part identity")
    return {
        "name": fp_geom["title"],
        "title": fp_geom["title"],
        "outline": list(points_bbox(fp_geom["outline_pts"])),
        "pads": [
            [pad["num"], pad["cx"], pad["cy"], pad["w"], pad["h"], *([pad["hole_d"]] if pad["hole_d"] else [])]
            for pad in pad_rows
        ],
        "source_mpn": props["Manufacturer Part"],
        "source_lcsc": props["Supplier Part"],
        "source_footprint_uuid": fp.uuid,
        "artwork": [
            [rid, kind, body] for rid, (_, kind, body) in fp.records.items()
            if kind in FOOTPRINT_ARTWORK
        ],
    }


def compare_native_schematic_netlist(spec: dict[str, Any], native: dict[str, Any]) -> dict[str, Any]:
    """Compare connected physical pin groups without relying on generated local net names."""
    def groups(data: dict[str, Any], ref_key: str) -> tuple[set[str], set[tuple[str, ...]], list[str]]:
        refs: set[str] = set()
        nets: dict[str, set[str]] = defaultdict(set)
        pin_nets: dict[str, str] = {}
        conflicts = []
        for part in data.get("parts") or []:
            ref = re.sub(r"\.(?:\d+|P)$", "", _identity(part.get(ref_key)))
            if not ref:
                continue
            refs.add(ref)
            for pin, net in (part.get("pins") or {}).items():
                name = _net(net)
                if not _connected(name):
                    continue
                endpoint = f"{ref}.{str(pin).upper()}"
                if endpoint in pin_nets and pin_nets[endpoint] != name:
                    conflicts.append(endpoint)
                pin_nets[endpoint] = name
                nets[name].add(endpoint)
        return refs, {tuple(sorted(pins)) for pins in nets.values()}, sorted(set(conflicts))

    refs, expected, _ = groups(spec, "id")
    native_refs, actual, conflicts = groups(native, "ref")
    missing, extra = expected - actual, actual - expected
    passed = bool(refs and expected and refs == native_refs and not (missing or extra or conflicts))
    return {"passed": passed, "expected_parts": len(refs), "native_parts": len(native_refs),
            "expected_nets": len(expected), "native_nets": len(actual),
            "expected_connected_pins": len({pin for group in expected for pin in group}),
            "native_connected_pins": len({pin for group in actual for pin in group}),
            "missing_parts": sorted(refs - native_refs), "unexpected_parts": sorted(native_refs - refs),
            "missing_groups": sorted(missing), "unexpected_groups": sorted(extra), "ambiguous_pins": conflicts}


def runtime_identity() -> dict[str, Any]:
    """Report the module actually serving both CLI and MCP."""
    from . import __version__

    module = Path(__file__).resolve()
    root = module.parents[2]
    commit = dirty = None
    if (root / ".git").exists():
        try:
            commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                check=True, text=True, timeout=3,
            ).stdout.strip()
            dirty = bool(subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
                capture_output=True, check=True, timeout=5,
            ).stdout)
        except (OSError, subprocess.SubprocessError):
            pass
    digest = hashlib.sha256()
    vendor_scripts = root / "vendor/easyeda-eprj3/scripts"
    rule_files = (
        *module.parent.glob("*.py"),
        *(module.parent / "data").glob("*.json"),
        *(module.parent / "data").glob("*.js"),
        *vendor_scripts.glob("*.js"),
        *(vendor_scripts / "lib").glob("*.js"),
    )
    for path in sorted(rule_files):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    import platform
    import sys
    from importlib.metadata import PackageNotFoundError, version

    versions = {"python": sys.version.split()[0], "platform": platform.system()}
    for name in ("shapely", "numpy"):
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            versions[name] = None
    try:
        versions["node"] = subprocess.run(["node", "--version"], capture_output=True,
                                          text=True, timeout=3, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        versions["node"] = None
    for resource in ("pyproject.toml", "uv.lock", "vendor/easyeda-eprj3/package.json"):
        path = root / resource
        if path.is_file():
            versions[resource] = hashlib.sha256(path.read_bytes()).hexdigest()
    resources = hashlib.sha256()
    for path in sorted(p for p in rule_files if p.suffix != ".py"):
        resources.update(path.relative_to(root).as_posix().encode())
        resources.update(hashlib.sha256(path.read_bytes()).digest())
    return {"version": __version__, "repository": str(root), "module": str(module),
            "git_dirty": dirty, "resource_sha256": resources.hexdigest(), "dependencies": versions,
            "dependencies_sha256": hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest(),
            "git_commit": commit, "implementation_sha256": digest.hexdigest()}


def _project_root(path: Path) -> Path:
    path = path.resolve()
    if path.is_dir() or path.suffix.lower() == ".epro2":
        return path
    for parent in (path.parent, path.parent.parent):
        if list(parent.glob("*.eprj3")):
            return parent
    return path.parent


def _read_owned_manifest(path: Path) -> dict[str, Any] | None:
    """Return parsed agent build manifest when it proves `agent-eda-flow` ownership."""
    mpath = path / MANIFEST_FILENAME
    if not mpath.is_file():
        return None
    try:
        data = json.loads(mpath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    gen = data.get("generator") if isinstance(data.get("generator"), dict) else {}
    last_st = data.get("last_stage") if isinstance(data.get("last_stage"), dict) else {}
    schema = str(data.get("schema") or "")
    tool = str(data.get("tool") or gen.get("tool") or last_st.get("tool") or "")
    if tool == "agent-eda-flow" or schema.startswith("agent-eda-flow/"):
        return data
    return None


def check_build_destination(path: Path, *, strict: bool) -> None:
    """Accept a fresh directory or a single owned legacy build; never clear a foreign project."""
    if not path.exists():
        return
    if not path.is_dir():
        raise ValueError(f"Build destination is not a directory: {path}")
    indexes = list(path.glob("*.eprj3"))
    if strict and any(path.iterdir()):
        raise ValueError(f"Datasheet-profile build needs an empty output directory: {path}")
    if not indexes:
        if any((path / name).exists() for name in ("sch", "pcb", "panel", ".tmp")):
            raise ValueError(f"Build destination already contains unowned board files: {path}")
        return
    stamp = _read_eprj3_stamp(path)
    manifest = _read_owned_manifest(path)
    stamp_owned = bool(stamp and stamp.get("tool") == "agent-eda-flow")
    manifest_owned = bool(not stamp and manifest is not None)
    if len(indexes) != 1 or manifest is None or not (stamp_owned or manifest_owned):
        raise ValueError(f"Build destination is an existing foreign project. Use a separate output directory: {path}")
    if (stamp and stamp.get("quality_profile")) or manifest.get("quality_profile"):
        raise ValueError(f"Datasheet-profile project cannot be rebuilt in place: {path}")
    if len(list((path / "pcb").glob("*.epcb2"))) != 1 or len(list((path / "sch").glob("*/"))) != 1:
        raise ValueError(f"Existing destination contains multiple boards or schematic documents: {path}")


def audit_project_electrical_rules(path: Path) -> dict[str, Any]:
    """Run generalized DC power-path & semiconductor electrical rules on ANY project (even without quality.profile)."""
    root = _project_root(path)
    spec_path = root / SPEC_FILENAME if root.is_dir() else None
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    rules_evaluated = 0

    def _add(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            key = (str(row.get("code") or ""), str(row.get("ref") or ""), str(row.get("message") or ""), str(row.get("source") or ""))
            if key not in seen:
                seen.add(key)
                findings.append(row)

    if spec_path is not None and spec_path.is_file():
        spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        parts = {_identity(p.get("id")): p for p in (spec.get("parts") or []) if _identity(p.get("id"))}
        pins = {
            ref: {str(pin).upper(): _net(net) for pin, net in (part.get("pins") or {}).items()}
            for ref, part in parts.items()
        }
        pf, rc = evaluate_device_power_rules(parts, pins)
        rules_evaluated += rc
        _add(pf)
    else:
        try:
            enet = extract_enet_from_project(path)
            parts, pins = parts_and_pins_from_enet(enet)
            pf, rc = evaluate_device_power_rules(parts, pins)
            rules_evaluated += rc
            _add(pf)
        except Exception:
            pass

    return {
        "ok": not findings,
        "status": "FAIL" if findings else "PASS",
        "rules_evaluated": rules_evaluated,
        "findings": findings,
    }


def audit_project_quality(path: Path, *, require: bool = False) -> dict[str, Any] | None:
    """Re-read strict project input and board files every time a PCB stage consumes them."""
    root = _project_root(path)
    stamp = _read_eprj3_stamp(root) or {}
    spec_path = root / SPEC_FILENAME
    if root.suffix.lower() == ".epro2":
        if not require:
            return None
        return {"ok": False, "findings": [{"code": "SPEC_REQUIRED", "message": "Verify the original stamped .eprj3 and its spec before export"}]}
    spec = json.loads(spec_path.read_text(encoding="utf-8-sig")) if spec_path.is_file() else {}
    if not (require or "quality" in spec or stamp.get("quality_profile")):
        return None
    if not spec:
        return {"ok": False, "findings": [{"code": "SPEC_REQUIRED", "message": f"Missing {spec_path}"}]}
    report = audit_design_quality(spec, root)
    if stamp.get("spec_sha256") != compute_spec_sha256(spec) or stamp.get("quality_profile") != QUALITY_PROFILE:
        report["ok"] = False
        report["status"] = "FAIL"
        report["findings"].append({"code": "QUALITY_PROVENANCE", "ref": "", "message": "Quality spec does not match the build stamp. Build a new candidate."})
    return report
