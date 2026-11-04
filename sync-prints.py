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
# sync-prints: reconcile a directory of sliced prints with Foudra.
#
# For every sidecar .json that scripts/slice.sh (in the print manager
# repo) wrote beside a .bgcode, make sure Foudra has a matching printed
# part with the G-code named in its custom data, a BOM line for the
# filament at the sidecar's weight, a single "Print" routing step in
# the printer group, and the render from png/ as its image.
#
# Standard library only. Configuration is flags plus two environment
# variables, the same ones the print manager uses:
#
#    FOUDRA_URL      https://yourcompany.foudra.com
#    FOUDRA_API_KEY  an API key made under API keys (planner or above)
#
# Usage:
#    ./sync-prints.py [--dry-run] [--gcode-dir DIR] [--png-dir DIR]
#                     [--category 504] [--profile core-one-0.4]
#                     [--filament 802-00000002-00] [--group 3DPRINT]
#                     [--setup-minutes 10]
#
# Exit status 1 if any part in the category lacks a gcode entry (nothing
# is touched in that case), or if anything else goes wrong.
#
import argparse
import json
import os
import sys
from decimal import Decimal, ROUND_HALF_UP

from foudra import Foudra, FoudraError


def kg(grams):
    """31.9262 g → "0.0319": four places, the MRP's quantity precision."""
    return str((Decimal(str(grams)) / 1000).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def minutes_per_unit(sidecar):
    per_bed = int(sidecar.get("per_bed") or 1)
    est = int(sidecar.get("est_seconds") or 0)
    return str((Decimal(est) / 60 / per_bed).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--gcode-dir", default=".", help="where the .bgcode and .json sidecars are")
    ap.add_argument("--png-dir", default=None, help="renders named <stem>.png (default: <gcode-dir>/png)")
    ap.add_argument("--category", default="504", help="category code for printed parts")
    ap.add_argument("--profile", default="core-one-0.4", help="the gcode.<profile> key on a part")
    ap.add_argument("--filament", default="802-00000002-00", help="part number of the filament the BOM line names")
    ap.add_argument("--group", default="3DPRINT", help="workstation group of the Print step")
    ap.add_argument("--setup-minutes", type=int, default=10, help="setup minutes on a new Print step")
    ap.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    args = ap.parse_args()

    api = Foudra.from_env()
    png_dir = args.png_dir or os.path.join(args.gcode_dir, "png")
    log = print
    done = {"created": 0, "updated": 0, "verified": 0, "warnings": 0}

    def warn(msg):
        done["warnings"] += 1
        log("WARNING:", msg)

    # 1. Every printed part, with its gcode entry. Abort if any lacks one.
    parts = list(api.every("/api/parts", category=args.category))
    by_file = {}
    missing = []
    for p in parts:
        custom = api.get(f"/api/parts/{p['id']}/custom") or {}
        name = (custom.get("gcode") or {}).get(args.profile)
        if not name:
            missing.append(f"{p['part_number']} {p['name']}")
            continue
        by_file[os.path.basename(name)] = p
    if missing:
        log(f"{len(missing)} part(s) in category {args.category} have no gcode.{args.profile} entry:")
        for m in missing:
            log("  ", m)
        sys.exit("Fix those first (or change their category); nothing was touched.")

    filament = api.find_part(args.filament)
    if not filament:
        sys.exit(f"filament part {args.filament} not found")

    # 2. Each sidecar in the directory.
    sidecars = sorted(f for f in os.listdir(args.gcode_dir) if f.endswith(".json"))
    if not sidecars:
        sys.exit(f"no sidecar .json files in {args.gcode_dir}")
    for sc in sidecars:
        with open(os.path.join(args.gcode_dir, sc)) as f:
            side = json.load(f)
        bgcode = side.get("file") or sc[:-5] + ".bgcode"
        stem = os.path.splitext(bgcode)[0]
        if not os.path.exists(os.path.join(args.gcode_dir, bgcode)):
            warn(f"{sc}: {bgcode} is not in {args.gcode_dir}")
        part = by_file.get(bgcode)

        # 3. The part itself.
        if part is None:
            name = os.path.splitext(side.get("source_stl") or stem)[0]
            desc = (f"3D printed, {side.get('material', '?')}, {side.get('printer_model', '?')} "
                    f"{side.get('nozzle_mm', '?')} mm nozzle, {side.get('layer_mm', '?')} mm layers. "
                    f"Print time {side.get('print_time', '?')}, {side.get('filament_g', '?')} g filament. "
                    f"Sliced from {side.get('source_stl', '?')}.")
            log(f"create {name}  ({bgcode})")
            if not args.dry_run:
                part = api.post("/api/parts", {
                    "category_code": args.category, "name": name, "description": desc,
                    "part_type": "sub_assembly", "unit_of_measure": "each", "is_stocked": True,
                    "custom": {"gcode": {args.profile: bgcode}},
                })["data"]
            done["created"] += 1
        if part is None:  # dry run of a new part: nothing more to check
            continue
        pid, label = part["id"], f"{part['part_number']} {part['name']}"

        # 4. BOM: one line for the filament at the sidecar's weight.
        want_kg = kg(side.get("filament_g", 0))
        lines = api.get(f"/api/parts/{pid}/bom")["data"]
        fl = next((l for l in lines if l["child_part_id"] == filament["id"]), None)
        if fl is None:
            log(f"  {label}: add BOM line {want_kg} kg {filament['part_number']}")
            if not args.dry_run:
                api.post(f"/api/parts/{pid}/bom/lines", {"child_part_id": filament["id"], "quantity": want_kg})
            done["updated"] += 1
        elif Decimal(fl["quantity"]) != Decimal(want_kg):
            log(f"  {label}: filament {fl['quantity']} → {want_kg} kg")
            if not args.dry_run:
                api.put(f"/api/bom/lines/{fl['id']}", {"quantity": want_kg})
            done["updated"] += 1
        else:
            done["verified"] += 1

        # 5. Routing: exactly one step, Print, in the printer group.
        steps = api.get(f"/api/parts/{pid}/routing")["data"]
        if not steps:
            per_bed = side.get("per_bed") or 1
            log(f"  {label}: add routing step Print @ {args.group}, batch {per_bed}, {minutes_per_unit(side)} min/unit")
            if not args.dry_run:
                api.post(f"/api/parts/{pid}/routing/steps", {
                    "name": "Print", "group_code": args.group, "setup_minutes": args.setup_minutes,
                    "run_minutes_per_unit": minutes_per_unit(side), "batch_size": str(per_bed),
                })
            done["updated"] += 1
        elif len(steps) != 1 or steps[0]["name"] != "Print" or (steps[0].get("group_code") or "") != args.group:
            warn(f"{label}: routing is {[(s['seq'], s['name'], s.get('group_code')) for s in steps]}, expected one Print step in {args.group}")
        else:
            done["verified"] += 1

        # 6. Image: the render, once.
        png = os.path.join(png_dir, stem + ".png")
        if not os.path.exists(png):
            png = os.path.join(png_dir, os.path.splitext(side.get("source_stl") or "")[0] + ".png")
        if os.path.exists(png):
            images = api.get(f"/api/parts/{pid}/images")["data"]
            if not images:
                log(f"  {label}: upload {os.path.basename(png)}")
                if not args.dry_run:
                    api.upload(f"/api/parts/{pid}/images", png)
                done["updated"] += 1
            else:
                done["verified"] += 1

    log(f"done: {done['created']} created, {done['updated']} updated, {done['verified']} verified, {done['warnings']} warnings"
        + (" (dry run)" if args.dry_run else ""))
    sys.exit(1 if done["warnings"] else 0)


if __name__ == "__main__":
    try:
        main()
    except FoudraError as e:
        sys.exit(str(e))
