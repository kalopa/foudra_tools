#!/usr/bin/env python3
#
# Copyright (c) 2026, Kalopa Robotics Limited
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""add-prints: slice and render STL files and put them in Foudra as printed parts.

For each STL: PrusaSlicer slices it to a .bgcode, Blender renders it
to a PNG (viz.py in render.blend, beside this script), and Foudra gets
a part with

  - the G-code as a "gcode" document, which the print manager fetches
    by the printer model the slicer wrote into it,
  - the STL as a "model_3d" document,
  - the render as its image,
  - a BOM line for the filament, per unit (a bed of N copies uses N
    units' worth),
  - one "Print" routing step in the printer group, batch = copies per
    bed, run minutes per unit from the slicer's estimate.

The print manager reads copies per bed, the time estimate and the
filament weight from the G-code itself, so no sidecar or custom data
is needed.

--part updates an existing part instead: the new G-code replaces the
old one for the same printer model, the STL replaces one of the same
file name, the filament BOM line follows --filament (another filament
from the same category comes off the BOM: a print re-sliced in ASA no
longer uses its PETG), the Print step takes the slice's time and
batch, and the description's "3D printed, ... From x.stl." sentence
is replaced with the new one (--description replaces the whole of it).
The image is kept unless --replace-image. What it won't change by
itself (a routing that isn't one Print step in --group, a description
someone wrote by hand) it says, and exits 1.

--manifest FILE does many at once, a line per STL: the STL, the
filament's part number and, for a part that already exists, its part
number, separated by tabs, commas or spaces. Blank lines and # comments
are skipped; STL paths are relative to the manifest. Every line is
checked against Foudra before anything is sliced.

   # stl                filament          part
   gimbal/bracket.stl   802-00000005-00   504-00000034-00
   gimbal/new_arm.stl   802-00000005-00

The filament part says how to slice it, in its custom data (set by hand
on its page; this script never writes it):

   {"prusaslicer": {"material": "ASA",
                    "profiles": {"Prusa CORE One HF0.4 nozzle":
                                 "Polymaker PolyLite ASA (Grey) @COREONE HF0.4"}}}

"profiles" is keyed by --printer-profile, since a filament profile
belongs to one printer and nozzle. --material and --filament-profile
override it; without either, the material is PETG and the profile
PrusaSlicer's own for the material ("Generic ASA ..." first).

Slicing and rendering happen in --dry-run too (they change nothing in
Foudra), so a dry run shows the real numbers.

Environment: FOUDRA_URL and FOUDRA_API_KEY, as for the other tools.

Examples:
   ./add-prints.py --dry-run --category 504 parts/*.stl
   ./add-prints.py --name "Bow node case" --copies 4 bow_node.stl
   ./add-prints.py --part 504-00000012-00 --material ASA \\
                   --filament 802-00000007-00 bow_node.stl
   ./add-prints.py --dry-run --manifest gimbal.tsv
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from decimal import Decimal, ROUND_HALF_UP

from foudra import Foudra, FoudraError

HERE = os.path.dirname(os.path.abspath(__file__))
FLATPAK_SLICER = "com.prusa3d.PrusaSlicer"


# --- what the slicer wrote --------------------------------------------------

def bgcode_metadata(data):
    """The printer metadata block of a Prusa .bgcode, as a dict of its
    key=value lines. libbgcode's layout: a 10-byte header ("GCDE",
    version, checksum type), then blocks of type, compression, size
    (and compressed size), parameters, data and an optional CRC32."""
    if data[:4] != b"GCDE":
        return {}
    crc = 4 if struct.unpack_from("<H", data, 8)[0] == 1 else 0
    p = 10
    while p + 8 <= len(data):
        typ, comp, size = struct.unpack_from("<HHI", data, p)
        p += 8
        stored = size
        if comp:
            stored = struct.unpack_from("<I", data, p)[0]
            p += 4
        p += 6 if typ == 5 else 2          # a thumbnail's params are longer
        block = data[p:p + stored]
        if typ == 3:                       # printer metadata
            if comp == 1:
                block = zlib.decompress(block)
            elif comp:
                return {}                  # heatshrink: never used for metadata
            out = {}
            for line in block.decode(errors="replace").splitlines():
                k, sep, v = line.partition("=")
                if sep:
                    out[k.strip()] = v.strip()
            return out
        if typ == 1:                       # the G-code: metadata comes before it
            return {}
        p += stored + crc
    return {}


def gcode_metadata(path):
    """The same keys from a text .gcode's "; key = value" comments."""
    out = {}
    with open(path, errors="replace") as f:
        for line in f:
            if line.startswith("; ") and " = " in line:
                k, _, v = line[2:].partition(" = ")
                out.setdefault(k.strip(), v.strip())
    return out


def seconds(text):
    """PrusaSlicer's "1d 2h 25m 24s" as seconds."""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dhms])", text or ""))


def sliced_facts(path):
    if path.endswith(".bgcode"):
        with open(path, "rb") as f:
            meta = bgcode_metadata(f.read(1 << 20))  # metadata is in the first few KB
    else:
        meta = gcode_metadata(path)
    try:
        per_bed = len(json.loads(meta.get("objects_info", "{}")).get("objects", [])) or 1
    except ValueError:
        per_bed = 1
    return {
        "printer_model": meta.get("printer_model", ""),
        "material": meta.get("filament_type", ""),
        "nozzle_mm": meta.get("nozzle_diameter", ""),
        "layer_mm": meta.get("layer_height", ""),
        "print_time": meta.get("estimated printing time (normal mode)", ""),
        "est_seconds": seconds(meta.get("estimated printing time (normal mode)")),
        "filament_g": float(meta.get("filament used [g]") or 0),
        "per_bed": per_bed,
    }


# --- the outside programs ---------------------------------------------------

def slicer_command(dirs):
    """prusa-slicer if it's on the PATH, else the Flathub flatpak, which
    sees only $HOME unless it's let into the directories we use."""
    if shutil.which("prusa-slicer"):
        return ["prusa-slicer"]
    if shutil.which("flatpak"):
        cmd = ["flatpak", "run"]
        cmd += [f"--filesystem={d}" for d in sorted(set(dirs))]
        return cmd + ["--command=prusa-slicer", FLATPAK_SLICER]
    sys.exit("PrusaSlicer not found: install it, or use --slicer")


def run(cmd, what, made=None):
    """Run a program, or exit with the end of what it said. made: a file
    whose appearance is success, for PrusaSlicer's queries, which exit 1
    when they've worked."""
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and not (made and os.path.exists(made)):
        tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-15:])
        sys.exit(f"{what} failed ({r.returncode}):\n{tail}")


def slice_stl(args, stl, work, fil):
    out = os.path.join(work, "sliced.bgcode" if args.binary else "sliced.gcode")
    dirs = [os.path.dirname(stl), work]
    profile = fil["profile"] or filament_profile(args, dirs, fil["material"])
    print(f"  slicing with \"{profile}\"")
    cmd = (args.slicer.split() if args.slicer else slicer_command(dirs))
    cmd += ["--printer-profile", args.printer_profile, "--print-profile", args.print_profile,
            "--material-profile", profile, "--export-gcode", "-o", out]
    if args.binary:
        cmd.append("--binary-gcode")
    if args.copies > 1:
        cmd += ["--duplicate", str(args.copies)]
    run(cmd + [stl], f"slicing {os.path.basename(stl)}")
    return out


def render_stl(args, stl, png):
    cmd = [args.blender, "-b", os.path.join(HERE, "render.blend"), "--python", os.path.join(HERE, "viz.py"),
           "--", stl, png, "--size", str(args.render_size)]
    if args.colour:
        cmd += ["--colour", args.colour]
    run(cmd, f"rendering {os.path.basename(stl)}")


_chosen = {}  # the profile found for each material, asked for once


def filament_profile(args, dirs, material):
    """The slicer's own profile for a material: of those PrusaSlicer
    offers with the print profile, "Generic ASA …" first, then
    "Prusament ASA …", then any with ASA in its name."""
    if material in _chosen:
        return _chosen[material]
    with tempfile.TemporaryDirectory(dir=dirs[-1], prefix=".profiles-") as tmp:
        out = os.path.join(tmp, "profiles.json")
        cmd = (args.slicer.split() if args.slicer else slicer_command(dirs + [tmp]))
        run(cmd + ["--printer-profile", args.printer_profile, "--query-print-filament-profiles", "-o", out],
            "asking PrusaSlicer for its filament profiles", made=out)
        with open(out) as f:
            known = json.load(f)
    names = []
    for p in known.get("print_profiles", []) + known.get("user_print_profiles", []):
        if p.get("name") == args.print_profile:
            names += [f if isinstance(f, str) else f.get("name", "") for f in p.get("filament_profiles", [])]
    if not names:
        sys.exit(f'PrusaSlicer has no print profile "{args.print_profile}" for "{args.printer_profile}"')
    mat = material.lower()
    for test in (lambda n: n.lower().startswith(f"generic {mat} @"),
                 lambda n: n.lower().startswith(f"prusament {mat} @"),
                 lambda n: mat in n.lower().replace("@", " ").split()):
        hits = sorted(n for n in names if test(n))
        if hits:
            _chosen[material] = hits[0]
            return hits[0]
    sys.exit(f"no filament profile for {material} with \"{args.print_profile}\"; give --filament-profile, one of:\n  "
             + "\n  ".join(sorted(names)))


# --- Foudra -----------------------------------------------------------------

def kg(grams):
    return str((Decimal(str(grams)) / 1000).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def minutes(seconds_, per_bed):
    return str((Decimal(seconds_) / 60 / per_bed).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class Run:
    def __init__(self, api, dry):
        self.api, self.dry = api, dry
        self.warnings = 0

    def do(self, msg, fn=None):
        print(("  (dry run) " if self.dry else "  ") + msg)
        if fn and not self.dry:
            return fn()
        return None

    def warn(self, msg):
        self.warnings += 1
        print("  WARNING:", msg)


def sync_part(r, args, part, fresh, filament, stl, gcode, png, facts):
    api = r.api
    pid = part["id"] if part else None
    model = facts["printer_model"]

    # Documents: the new G-code, then the old one for this printer model
    # goes; likewise the STL of the same name.
    docs = api.get(f"/api/parts/{pid}/documents")["data"] if pid else []
    new = r.do(f"upload G-code {os.path.basename(gcode)} ({model or 'printer model unknown'})",
               lambda: api.upload(f"/api/parts/{pid}/documents", gcode, type="gcode",
                                  title=f"{os.path.splitext(os.path.basename(stl))[0]} ({model}, {facts['material']})"))
    new_id = new["data"]["id"] if new else None
    for d in docs:
        if d["type"] == "gcode" and d["id"] != new_id and (d.get("printer_model") or "").upper() == model.upper():
            r.do(f"delete old G-code {d['filename']}", lambda d=d: api.delete(d["url"]))
    old_stl = [d for d in docs if d["type"] == "model_3d" and d["filename"] == os.path.basename(stl)]
    if old_stl and all(d["sha256"] == sha256(stl) for d in old_stl):
        print(f"  STL {os.path.basename(stl)} unchanged")
    else:
        new = r.do(f"upload STL {os.path.basename(stl)}",
                   lambda: api.upload(f"/api/parts/{pid}/documents", stl, type="model_3d"))
        new_id = new["data"]["id"] if new else None
        for d in old_stl:
            if d["id"] != new_id:
                r.do(f"delete old STL {d['filename']} (document {d['id']})", lambda d=d: api.delete(d["url"]))

    # Image.
    images = api.get(f"/api/parts/{pid}/images")["data"] if pid else []
    if png and (not images or args.replace_image):
        for im in images:
            r.do(f"delete image {im['id']}", lambda im=im: api.delete(f"/api/images/{im['id']}"))
        r.do(f"upload image {os.path.basename(png)}", lambda: api.upload(f"/api/parts/{pid}/images", png))
    elif images:
        print(f"  image kept ({len(images)}); --replace-image to replace it")

    # BOM: the filament, per unit.
    want = kg(facts["filament_g"] / facts["per_bed"])
    lines = api.get(f"/api/parts/{pid}/bom")["data"] if pid else []
    mine = next((l for l in lines if l["child_part_id"] == filament["id"]), None)
    if mine is None:
        r.do(f"BOM: add {want} kg {filament['part_number']} {filament['name']}",
             lambda: api.post(f"/api/parts/{pid}/bom/lines", {"child_part_id": filament["id"], "quantity": want}))
    elif Decimal(mine["quantity"]) != Decimal(want):
        r.do(f"BOM: {filament['part_number']} {mine['quantity']} → {want} kg",
             lambda: api.put(f"/api/bom/lines/{mine['id']}", {"quantity": want}))
    # Another filament (same category as --filament) is the old
    # material: a part printed in one filament doesn't use two.
    prefix = filament.get("category_code", "") + "-"
    for l in lines:
        if l["child_part_id"] != filament["id"] and prefix != "-" and l["child_part_number"].startswith(prefix):
            r.do(f"BOM: remove {l['child_part_number']} {l['child_name']} ({l['quantity']})",
                 lambda l=l: api.delete(f"/api/bom/lines/{l['id']}"))

    # Routing: one Print step.
    per_unit = minutes(facts["est_seconds"], facts["per_bed"])
    steps = api.get(f"/api/parts/{pid}/routing")["data"] if pid else []
    if not steps:
        r.do(f"routing: Print @ {args.group}, batch {facts['per_bed']}, {per_unit} min/unit, setup {args.setup_minutes}",
             lambda: api.post(f"/api/parts/{pid}/routing/steps", {
                 "name": "Print", "group_code": args.group, "setup_minutes": args.setup_minutes,
                 "run_minutes_per_unit": per_unit, "batch_size": str(facts["per_bed"])}))
    elif len(steps) != 1 or steps[0]["name"] != "Print" or (steps[0].get("group_code") or "") != args.group:
        r.warn(f"routing is {[(s['seq'], s['name'], s.get('group_code')) for s in steps]}, expected one Print step in {args.group}")
    else:
        s = steps[0]
        same = (Decimal(str(s.get("run_minutes_per_unit") or 0)) == Decimal(per_unit)
                and Decimal(str(s.get("batch_size") or 0)) == Decimal(facts["per_bed"]))
        if not same:
            r.do(f"routing: Print {s.get('run_minutes_per_unit')} → {per_unit} min/unit, "
                 f"batch {s.get('batch_size')} → {facts['per_bed']}",
                 lambda: api.put(f"/api/routing/steps/{s['id']}", {
                     "run_minutes_per_unit": per_unit, "batch_size": str(facts["per_bed"])}))

    if not fresh:
        sync_description(r, args, part, facts, stl)


# The sentence describe() writes, wherever it sits in a description.
MADE_FROM_SLICE = re.compile(r"3D printed, .*? From [^\s]+\.stl\.", re.DOTALL | re.IGNORECASE)


def sync_description(r, args, part, facts, stl):
    """Give an existing part the new slice's words: --description
    outright; otherwise the sentence describe() once wrote is swapped
    for a new one, and anything around it (a line someone added) stays.
    A description with no such sentence was written by a person and is
    left alone."""
    old = part.get("description") or ""
    if args.description:
        new = args.description
    elif not old.strip():
        new = describe(facts, stl)
    elif MADE_FROM_SLICE.search(old):
        new = MADE_FROM_SLICE.sub(lambda _: describe(facts, stl), old, count=1)
    else:
        r.warn(f"the description wasn't written by this script, so it's left as it is; "
               f"--description to replace it: {old[:80]!r}")
        return
    if new == old:
        return
    r.do(f"description: {new}", lambda: r.api.put(f"/api/parts/{part['id']}", {"description": new}))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def describe(facts, stl):
    return (f"3D printed, {facts['material'] or '?'}, {facts['printer_model'] or '?'} "
            f"{facts['nozzle_mm'] or '?'} mm nozzle, {facts['layer_mm'] or '?'} mm layers. "
            f"Print time {facts['print_time'] or '?'} for {facts['per_bed']} on the bed, "
            f"{facts['filament_g']:.2f} g filament. From {os.path.basename(stl)}.")


def read_manifest(path):
    """A manifest's lines as (STL, filament part number, part number or
    None), the STL's path made absolute from the manifest's directory."""
    base = os.path.dirname(os.path.abspath(path))
    jobs = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            # Tabs or commas when there are any, so an STL's name may
            # hold a space; otherwise spaces.
            sep = "\t" if "\t" in line else "," if "," in line else None
            fields = [x.strip() for x in line.split(sep) if x.strip()]
            if len(fields) not in (2, 3):
                sys.exit(f"{path}:{n}: want STL, filament part number and an optional part number; got {fields}")
            stl = os.path.join(base, os.path.expanduser(fields[0]))
            jobs.append((stl, fields[1], fields[2] if len(fields) == 3 else None))
    if not jobs:
        sys.exit(f"{path}: no STLs in it")
    return jobs


def filament_settings(r, args, part_number):
    """A filament part, and the material and slicer profile it is printed
    with: --material and --filament-profile first, then what its custom
    data says for --printer-profile; a profile still unknown is chosen
    at slicing from PrusaSlicer's own for the material."""
    api = r.api
    part = api.find_part(part_number)
    if not part:
        sys.exit(f"filament part {part_number} not found")
    custom = api.get(f"/api/parts/{part['id']}/custom") or {}
    ps = custom.get("prusaslicer") if isinstance(custom, dict) else None
    ps = ps if isinstance(ps, dict) else {}
    material = args.material or ps.get("material") or "PETG"
    profile = args.filament_profile or (ps.get("profiles") or {}).get(args.printer_profile)
    where = f"{part['part_number']} {part['name']}"
    if profile:
        print(f"filament {where}: {material}, \"{profile}\"")
    elif ps:
        r.warn(f"filament {where} has slicer settings but none for \"{args.printer_profile}\"; "
               f"add it under prusaslicer.profiles in its custom data, or give --filament-profile")
    if not ps.get("material") and material.lower() not in (part["name"] + " " + (part.get("description") or "")).lower():
        r.warn(f"filament {where} doesn't say it is {material}; --material, or prusaslicer.material in its custom data")
    return {"part": part, "material": material, "profile": profile}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stl", nargs="*", help="STL files")
    ap.add_argument("--manifest", help="a file of STLs, each with its filament and an optional existing part (see above)")
    ap.add_argument("--name", help="part name (one STL only; default: the STL's name, tidied)")
    ap.add_argument("--part", help="update this existing part number instead of creating one (one STL only)")
    ap.add_argument("--category", default="504", help="category code for new parts (default 504)")
    ap.add_argument("--description", help="the part's description (default: made from the slice)")
    ap.add_argument("--material", help="filament type, for the slicer profile and the file name (default: the filament's custom data, else PETG)")
    ap.add_argument("--filament", default="802-00000005-00", help="part number of the filament on the BOM")
    ap.add_argument("--copies", type=int, default=1, help="copies on one bed (default 1)")
    ap.add_argument("--printer-profile", default="Prusa CORE One HF0.4 nozzle")
    ap.add_argument("--print-profile", default="0.20mm BALANCED @COREONE HF0.4")
    ap.add_argument("--filament-profile", help='PrusaSlicer filament profile (default: the filament\'s custom data, else "Generic <material> @<printer>")')
    ap.add_argument("--text-gcode", dest="binary", action="store_false", help="plain .gcode, not .bgcode (OctoPrint)")
    ap.add_argument("--group", default="3DPRINT", help="workstation group of the Print step")
    ap.add_argument("--setup-minutes", type=int, default=10)
    ap.add_argument("--replace-image", action="store_true", help="replace an existing part's image with the new render")
    ap.add_argument("--no-render", action="store_true", help="don't render (no image)")
    ap.add_argument("--colour", help="render colour r,g,b in 0-1 (default: render.blend's orange)")
    ap.add_argument("--render-size", type=int, default=50, help="percent of 1600x1200 (default 50)")
    ap.add_argument("--out-dir", help="keep the G-code and PNG here (default: beside each STL)")
    ap.add_argument("--slicer", help="slicer command (default: prusa-slicer, or the flatpak)")
    ap.add_argument("--blender", default="blender")
    ap.add_argument("--dry-run", action="store_true", help="slice and render, but change nothing in Foudra")
    args = ap.parse_args()

    if args.manifest and (args.stl or args.part or args.name or args.description):
        sys.exit("--manifest names its own STLs and parts: not with STL arguments, --part, --name or --description")
    if not args.manifest and not args.stl:
        sys.exit("give STL files, or --manifest")
    if (args.name or args.part) and len(args.stl) > 1:
        sys.exit("--name and --part take one STL at a time")
    if args.copies < 1:
        sys.exit("--copies is at least 1")
    jobs = read_manifest(args.manifest) if args.manifest else \
        [(os.path.abspath(stl), args.filament, args.part) for stl in args.stl]
    for stl, _, _ in jobs:
        if not os.path.isfile(stl):
            sys.exit(f"{stl}: no such file")

    # Everything Foudra must know is looked up before anything is
    # sliced, so a typo on the seventeenth line stops the run at once.
    api = Foudra.from_env()
    r = Run(api, args.dry_run)
    fils, parts = {}, {}
    for _, fpn, ppn in jobs:
        if fpn not in fils:
            fils[fpn] = filament_settings(r, args, fpn)
        if ppn and ppn not in parts:
            parts[ppn] = api.find_part(ppn)
            if not parts[ppn]:
                sys.exit(f"part {ppn} not found")

    for stl, fpn, ppn in jobs:
        fil = fils[fpn]
        filament = fil["part"]
        stem = os.path.splitext(os.path.basename(stl))[0]
        out_dir = os.path.abspath(args.out_dir or os.path.dirname(stl))
        os.makedirs(out_dir, exist_ok=True)
        print(stl)
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".add-prints-") as work:
            sliced = slice_stl(args, stl, work, fil)
            facts = sliced_facts(sliced)
            if not facts["printer_model"]:
                r.warn("the slicer didn't record a printer model; the print manager can't choose this file by model")
            # bow_node_PETG_COREONE_x4.bgcode, as slice.sh named them.
            name = "_".join(x for x in [stem, facts["material"] or fil["material"], facts["printer_model"],
                                        f"x{facts['per_bed']}" if facts["per_bed"] > 1 else ""] if x)
            gcode = os.path.join(out_dir, name + os.path.splitext(sliced)[1])
            os.replace(sliced, gcode)
        print(f"  sliced: {os.path.basename(gcode)}: {facts['per_bed']} per bed, {facts['print_time']}, "
              f"{facts['filament_g']} g {facts['material']}")
        png = None
        if not args.no_render:
            png = os.path.join(out_dir, stem + ".png")
            render_stl(args, stl, png)
            print(f"  rendered: {os.path.basename(png)}")

        part = parts.get(ppn) if ppn else None
        fresh = part is None
        if part:
            print(f"  updating {part['part_number']} {part['name']}")
        else:
            pname = args.name or stem.replace("_", " ").replace("-", " ").strip().capitalize()
            body = {"category_code": args.category, "name": pname,
                    "description": args.description or describe(facts, stl),
                    "part_type": "sub_assembly", "unit_of_measure": "each", "is_stocked": True}
            made = r.do(f"create part \"{pname}\" in category {args.category}", lambda: api.post("/api/parts", body))
            part = made["data"] if made else None
            if part:
                print(f"  created {part['part_number']}")
        if part is None:  # a dry run of a new part: say the rest
            r.do(f"upload G-code {os.path.basename(gcode)}, STL, image; BOM {kg(facts['filament_g'] / facts['per_bed'])} kg "
                 f"{filament['part_number']}; Print @ {args.group}, batch {facts['per_bed']}, "
                 f"{minutes(facts['est_seconds'], facts['per_bed'])} min/unit")
            continue
        sync_part(r, args, part, fresh, filament, stl, gcode, png, facts)

    print("done" + (" (dry run)" if args.dry_run else "") + (f", {r.warnings} warning(s)" if r.warnings else ""))
    sys.exit(1 if r.warnings else 0)


if __name__ == "__main__":
    try:
        main()
    except FoudraError as e:
        sys.exit(str(e))
