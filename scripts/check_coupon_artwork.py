"""Independent raster spot checks on the public coupon, without importing AgentEDAFlow.
Uses Gerbonara, PyMuPDF and Pillow. This is a diagnostic, never a release gate.
"""

import argparse
import json
from pathlib import Path
from zipfile import ZipFile

import pymupdf
from gerbonara.excellon import ExcellonFile
from gerbonara.rs274x import GerberFile
from PIL import Image, ImageDraw


def check(directory: Path, output: Path):
    plan = json.loads((directory.parent / "planes.json").read_text(encoding="utf-8"))
    six = plan["layers"] == 6
    output.mkdir(exist_ok=True, parents=True)
    with ZipFile(directory / "fab/Gerber.zip") as bundle:
        pins = json.loads(bundle.read("FlyingProbeTesting.json"))
        holes = ExcellonFile.from_string(bundle.read("Drill_PTH_Through.DRL").decode())
        layers = {
            n.split(".")[-1]: GerberFile.from_string(bundle.read(n).decode())
            for n in bundle.namelist()
            if n.endswith((".GTL", ".GBL", ".G1", ".G2", ".G3", ".G4"))
        }
    if pins["lengthUnit"] != "mil" or len(holes.objects) != 6 or len(layers) != plan["layers"]:
        raise ValueError("Expected coupon with six through holes and 4/6 copper sheets.")
    scale = 32
    width, height = 46, 31

    def xy(x, y):
        return round(x * scale), round((height - y) * scale)

    def bitmap(key):
        svg = str(layers[key].to_svg(force_bounds=((0, 0), (width, height))))
        with pymupdf.open(stream=svg.encode(), filetype="svg") as doc:
            zoom = 25.4 / 72 * scale
            pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY)
            img = Image.frombytes("L", (pix.width, pix.height), pix.samples).point(
                lambda p: 0 if p < 128 else 255
            )
        pen = ImageDraw.Draw(img)
        for hole in holes.objects:
            x, y = xy(hole.x, hole.y)
            radius = hole.tool.diameter / 2 * scale
            pen.ellipse((x - radius, y - radius, x + radius, y + radius), fill=255)
        img.save(output / f"{key}.png")
        return img

    checks = {}
    top = bitmap("GTL")
    points = {p[1]: xy(p[2] * 0.0254, p[3] * 0.0254) for p in pins["pins"]["rows"]}
    if len(points) != 6:
        raise ValueError("Expected six pads.")
    checks["pads"] = all(top.getpixel(p) == 0 for p in points.values())
    ImageDraw.floodfill(top, points["R1_1"], 127)
    checks["r1_isolated"] = top.getpixel(points["R1_2"]) == 0
    delta = 80 if six else 64
    signal = [(x * 0.0254, (220 - delta) * 0.0254) for x in (249.66, 360.34)]
    layer = bitmap("G3" if six else "GBL")

    def joined(img, anchors):
        first, second = [xy(x + 0.23, y) for x, y in anchors]
        if img.getpixel(first) != 0 or img.getpixel(second) != 0:
            return False
        ImageDraw.floodfill(img, first, 127)
        return img.getpixel(second) == 127

    checks["signal"] = joined(layer, signal)
    for row in plan["planes"]:
        name = f"G{row['layer'] - 14}"
        img = bitmap(name)
        anchors = row["anchors_mm"]
        checks[name + "_antipad"] = all(img.getpixel(xy(x + 0.39, y)) == 255 for x, y in signal)
        checks[name + "_drill_centres"] = all(img.getpixel(xy(x, y)) == 255 for x, y in anchors)
        checks[name + "_common_island"] = joined(img, anchors)
    result = {"passed": all(checks.values()), "checks": checks, "pixels_per_mm": scale}
    (output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = check(args.batch_directory, args.output)
    print(json.dumps(report))
    raise SystemExit(0 if report["passed"] else 1)
