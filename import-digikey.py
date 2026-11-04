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
# import-digikey: bring a DigiKey order export into Foudra.
#
# Reads one or more DigiKey order/cart CSV exports — either layout
# DigiKey has used: the older upper-case quoted one, or the newer one
# with "DigiKey Part #", a Manufacturer column and a currency sign in
# the price; the header row says which — and, for each line:
#
#  1. looks the DigiKey part number up in sourcing — already mapped
#     means the part exists; the price is refreshed;
#  2. otherwise looks for an existing part by its canonical name, which
#     for resistors and capacitors is derived from DigiKey's description
#     ("RES 22K OHM 5% 1/8W AXIAL" → "Resistor 22 kΩ 5% 1/8 W", the same
#     names the passives import used);
#  3. otherwise creates the part, in the category the description's
#     first word maps to (see --rule), with the manufacturer's number in
#     the description;
#  4. records DigiKey as a source: their part number, the unit price and
#     currency, and a search link.
#
# With --po it also raises one DRAFT purchase order for the whole file,
# so receiving the box is a click on the order page.
#
# Standard library only. FOUDRA_URL and FOUDRA_API_KEY in the environment,
# as for the other tools. Idempotent; --dry-run first.
#
# Usage:
#    ./import-digikey.py [--dry-run] [--supplier DIGIKEY] [--currency EUR]
#                        [--category 101] [--rule 'RES=101' --rule 'IC=102' ...]
#                        [--po] order1.csv order2.csv
import argparse
import csv
import os
import re
import sys
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP

from foudra import Foudra, FoudraError


def money(text):
    """DigiKey quotes five decimals, lately with a currency sign in front;
    Foudra keeps four and the currency is a flag."""
    digits = "".join(ch for ch in text if ch.isdigit() or ch == ".")
    return str(Decimal(digits or "0").quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


# --- DigiKey descriptions → Foudra names -----------------------------------

_SI = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9, "P": 1e-12, "N": 1e-9, "U": 1e-6, "µ": 1e-6, "μ": 1e-6}


def ohms(text):
    """'22K' → '22 kΩ', '4.7K' → '4.7 kΩ', '100' → '100 Ω', '1M' → '1 MΩ'."""
    m = re.fullmatch(r"([0-9.]+)\s*([KMG]?)", text.upper())
    if not m:
        return None
    v = float(m.group(1)) * _SI[m.group(2)]
    if v >= 1e6:
        return f"{v / 1e6:g} MΩ"
    if v >= 1e3:
        return f"{v / 1e3:g} kΩ"
    return f"{v:g} Ω"


def farads(text):
    """'220UF' → '220 μF', '0.047UF' → '47 nF', '100PF' → '100 pF'."""
    m = re.fullmatch(r"([0-9.]+)\s*([PNUµμ])F", text.upper().replace("µ", "U").replace("μ", "U"))
    if not m:
        return None
    pf = float(m.group(1)) * _SI[m.group(2)] * 1e12
    if pf >= 1e6:
        return f"{pf / 1e6:g} μF"
    if pf >= 1e3:
        return f"{pf / 1e3:g} nF"
    return f"{pf:g} pF"


_PACKAGE = re.compile(r"\b(0201|0402|0603|0805|1206|1210|2010|2512)\b")


def canonical_name(desc):
    """The Foudra part name for a DigiKey description, when the description
    is regular enough to derive one; None means "use the description".
    A surface-mount size at the end of the description is kept, so a
    0402 and a 0603 of the same value stay two parts."""
    name = _canonical(desc)
    if name:
        m = _PACKAGE.search(desc.upper())
        if m:
            name += " " + m.group(1)
    return name


def _canonical(desc):
    d = desc.upper()
    m = re.match(r"RES(?:\s+SMD)?\s+([0-9.]+\s*[KMG]?)\s*OHMS?\s+([0-9.]+%)\s+(\d+/\d+W|\d+W|[0-9.]+W)", d)
    if m:
        val = ohms(m.group(1).replace(" ", ""))
        watt = m.group(3).replace("W", " W")
        if val:
            return f"Resistor {val} {m.group(2)} {watt}"
    m = re.match(r"(?:CAP|CER CAP|CAP CER)\s+(?:(ALUM|TANT|CER|FILM|MICA)\s+)?([0-9.]+\s*[PNUµμ]F)(?:\s+([0-9.]+%))?\s+([0-9.]+V)", d)
    if m:
        kind = {"ALUM": "electrolytic", "TANT": "tantalum", "CER": "ceramic", "FILM": "film", "MICA": "mica", None: "ceramic"}[m.group(1)]
        if d.startswith("CER CAP") or d.startswith("CAP CER"):
            kind = "ceramic"
        val = farads(m.group(2).replace(" ", ""))
        volts = m.group(4).replace("V", " V")
        if val:
            return f"Capacitor {kind} {val} {volts}"
    return None


def readable(desc):
    """The name for a part we cannot derive a canonical name for: the
    description as DigiKey wrote it. Terse and upper-case, but exact —
    an engineer recognises "IC MCU 32BIT 1MB FLASH 64LQFP"; rename it in
    Foudra if you prefer prose."""
    return " ".join(desc.split())


# DigiKey has shipped at least two export layouts: the older one with
# upper-case quoted headers ("PART NUMBER", "UNIT PRICE"), and the newer
# with "DigiKey Part #", a Manufacturer column, a currency sign inside
# the price and a Subtotal line at the end. The header row says which;
# every column is found by name, case-insensitively, through this table.
COLUMNS = {
    "digikey": ("digikey part #", "digi-key part #", "digikey part number", "part number"),
    "mpn": ("manufacturer part number", "mfr part number", "mfg part number"),
    "manufacturer": ("manufacturer", "mfr", "mfg"),
    "desc": ("description",),
    "qty": ("quantity", "qty"),
    "price": ("unit price",),
}


def column_map(header):
    """Which CSV column holds each field we need, or an error naming
    what the file lacks."""
    lower = {h.strip().lower(): h for h in header}
    found = {}
    for field, names in COLUMNS.items():
        for n in names:
            if n in lower:
                found[field] = lower[n]
                break
    missing = [f for f in ("digikey", "mpn", "desc", "qty", "price") if f not in found]
    if missing:
        raise SystemExit(f"not a DigiKey order export I recognise: no column for {', '.join(missing)}; header was {header}")
    return found


def read_orders(paths):
    rows = []
    for path in paths:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            cols = column_map(reader.fieldnames or [])
            get = lambda r, field: (r.get(cols[field]) or "").strip() if field in cols else ""
            for r in reader:
                pn = get(r, "digikey")
                if not pn or not get(r, "qty").isdigit():
                    continue  # the subtotal line, blanks
                rows.append({
                    "digikey": pn, "mpn": get(r, "mpn"), "manufacturer": get(r, "manufacturer"),
                    "desc": get(r, "desc"), "qty": int(get(r, "qty")),
                    "price": money(get(r, "price") or "0"), "file": os.path.basename(path),
                })
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("csv", nargs="+", help="DigiKey order export(s)")
    ap.add_argument("--supplier", default="DIGIKEY", help="supplier code in Foudra")
    ap.add_argument("--currency", default="EUR", help="currency of the prices in the file")
    ap.add_argument("--category", default="101", help="category for new parts when no --rule matches")
    ap.add_argument("--rule", action="append", default=[], metavar="WORD=CODE",
                    help="first word of the description → category code, e.g. RES=101, IC=102, CONN=103")
    ap.add_argument("--po", action="store_true", help="also raise one draft purchase order for the file's quantities")
    ap.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    args = ap.parse_args()

    api = Foudra.from_env()
    rules = dict(r.split("=", 1) for r in args.rule)

    suppliers = {s["code"].upper(): s for s in api.every("/api/suppliers")}
    if args.supplier.upper() not in suppliers:
        sys.exit(f"supplier {args.supplier} does not exist in Foudra; create it on the Suppliers page first")

    rows = read_orders(args.csv)
    if not rows:
        sys.exit("no order lines found")
    done = {"created": 0, "matched": 0, "sourced": 0, "updated": 0}
    lines_for_po = []

    for r in rows:
        label = f"{r['digikey']:<28} {r['desc']}"
        # 1. Already mapped?
        found = api.get("/api/sourcing", supplier=args.supplier, supplier_part_number=r["digikey"])["data"]
        part = None
        if found:
            fp = found[0]["part"]
            part = {"id": fp["id"], "part_number": fp["part_number"], "name": fp["name"]}
            done["matched"] += 1
        else:
            # 2a. The manufacturer's number already on a part? Catches the
            # same part bought under another DigiKey number, or from
            # Mouser: the description records "Manufacturer part number X".
            if r["mpn"]:
                for h in api.get("/api/parts", q=r["mpn"], per=10)["data"]:
                    text = f"{h.get('name', '')} {h.get('description') or ''}"
                    if f"Manufacturer part number {r['mpn']}." in text or h.get("name") == r["mpn"]:
                        part = h
                        done["matched"] += 1
                        print(f"match  {label}\n       → {part['part_number']} {part['name']} (by manufacturer number)")
                        break
            # 2b. An existing part under the canonical name?
            name = canonical_name(r["desc"])
            if part is None and name:
                hits = api.get("/api/parts", q=name, per=5)["data"]
                for h in hits:
                    if h["name"] == name:
                        part = h
                        done["matched"] += 1
                        print(f"match  {label}\n       → {part['part_number']} {part['name']}")
                        break
            # 3. Create it.
            if part is None:
                name = name or readable(r["desc"])
                code = rules.get(r["desc"].split()[0].upper(), args.category)
                maker = f" Manufacturer {r['manufacturer']}." if r.get("manufacturer") else ""
                desc = f"{r['desc']}.{maker} Manufacturer part number {r['mpn']}. DigiKey {r['digikey']}."
                print(f"create {label}\n       → {name} in {code}")
                if not args.dry_run:
                    part = api.post("/api/parts", {"category_code": code, "name": name, "description": desc,
                                                   "part_type": "purchased", "unit_of_measure": "each", "is_stocked": True})["data"]
                done["created"] += 1
        if part is None:  # dry run of a new part
            lines_for_po.append((None, r))
            continue
        # 4. DigiKey as a source, price refreshed.
        body = {"supplier_part_number": r["digikey"], "unit_price": r["price"], "currency": args.currency,
                "product_url": "https://www.digikey.ie/products/en?keywords=" + urllib.parse.quote(r["digikey"])}
        if not found:
            print(f"source {part['part_number']} ← {args.supplier} {r['digikey']} @ {r['price']} {args.currency}")
            done["sourced"] += 1
        elif found[0].get("unit_price") and Decimal(found[0]["unit_price"]) != Decimal(r["price"]):
            print(f"price  {part['part_number']} {args.supplier} {found[0]['unit_price']} → {r['price']}")
            done["updated"] += 1
        if not args.dry_run:
            api.put(f"/api/parts/{part['id']}/sourcing/{args.supplier}", body)
        lines_for_po.append((part, r))

    if args.po:
        lines = [{"supplier_part_number": r["digikey"], "quantity": str(r["qty"]), "unit_price": r["price"]} for _, r in lines_for_po]
        files = ", ".join(sorted({r["file"] for _, r in lines_for_po}))
        print(f"po     draft order with {len(lines)} line(s) from {files}")
        if not args.dry_run:
            po = api.post("/api/purchase-orders", {"supplier": args.supplier, "currency": args.currency,
                                                    "notes": "Imported from " + files, "lines": lines})["data"]
            print(f"       → {po.get('number')}")

    print(f"done: {done['created']} created, {done['matched']} matched, {done['sourced']} newly sourced, "
          f"{done['updated']} prices updated" + (" (dry run)" if args.dry_run else ""))


if __name__ == "__main__":
    try:
        main()
    except FoudraError as e:
        sys.exit(str(e))
