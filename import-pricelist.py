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

"""import-pricelist: a supplier's price list into Foudra as parts and sourcing.

Reads a CSV of the supplier's packs, a line per pack and price:

   "M4 x 60mm, A4 Stainless Steel, Set Screw, DIN 933","M4_60_SET_A4",25,12.00
   "M4 x 60mm, A4 Stainless Steel, Set Screw, DIN 933","M4_60_SET_A4",100,45.00

name, the supplier's part number, quantity in the pack, price of the
pack. The supplier's part number may be left out (three columns); the
name is then used as it. For each name:

 1. finds the part the supplier already sells under that part number,
    else the part of that name (exactly, in any category), else
    creates it in --category: purchased, counted each, stocked, no
    description;
 2. records the supplier as a source with its part number, which is
    what goes on the order. The smallest pack is the
    pack size and its price per unit the unit price; a larger quantity
    of the same name is a price break at that quantity (45.00 / 100 =
    0.45 each from 100). Pack and quantity rounding then follow Foudra's
    usual rules: orders come in whole packs.

A part already sourced from the supplier keeps its pack size; the
file's line for that pack size sets the unit price, and every other
line adds a price break or changes the one at the same quantity.
Breaks already there and not in the file stay.

Prices per unit are kept to four decimal places, as Foudra keeps them;
the currency is the supplier's own unless --currency. --url sets the
source's product link for every part in the file.

Standard library only. FOUDRA_URL and FOUDRA_API_KEY in the environment,
as for the other tools. Running it twice changes nothing the second
time; --dry-run first.

Usage:
   ./import-pricelist.py [--dry-run] [--url URL] [--currency EUR] CATEGORY SUPPLIER FILE.csv
   ./import-pricelist.py --dry-run 101 INOX inox-set-screws.csv
"""

import argparse
import csv
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from foudra import Foudra, FoudraError

FOUR = Decimal("0.0001")


def dec(text, what, where):
    try:
        v = Decimal(text.strip().lstrip("€").replace(",", ""))
    except (InvalidOperation, AttributeError):
        sys.exit(f"{where}: {what} {text!r} is not a number")
    if v <= 0:
        sys.exit(f"{where}: {what} {text!r} must be more than zero")
    return v


def plain(d):
    """A Decimal as Foudra writes one: no exponent, no trailing zeros."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def read_pricelist(path):
    """{name: (supplier part number or None, {quantity: unit price})}, in
    the file's order. A repeated name and quantity, or one name under two
    part numbers, is a mistake in the file, not a choice to guess at."""
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for n, row in enumerate(csv.reader(f), 1):
            where = f"{path}:{n}"
            if not row or not "".join(row).strip() or row[0].lstrip().startswith("#"):
                continue
            if len(row) == 3:
                row = [row[0], ""] + row[1:]
            if len(row) != 4:
                # A quote inside a field means one was missing where the
                # field began, so its commas split it.
                hint = ("; a quote is missing: a field with commas in it must start and end with one"
                        if any('"' in x for x in row) else "")
                sys.exit(f"{where}: want name, supplier's part number (optional), pack quantity, pack price; got {row}{hint}")
            name, spn = " ".join(row[0].split()), row[1].strip() or None
            qty, price = dec(row[2], "quantity", where), dec(row[3], "price", where)
            if qty != qty.to_integral_value():
                sys.exit(f"{where}: a pack of {row[2]}? Quantities are whole numbers")
            unit = (price / qty).quantize(FOUR, rounding=ROUND_HALF_UP)
            had, prices = out.setdefault(name, (spn, {}))
            if had != spn:
                sys.exit(f"{where}: {name!r} is {had or 'without a part number'} above and {spn or 'without one'} here")
            if qty in prices:
                sys.exit(f"{where}: {name!r} has a pack of {plain(qty)} twice")
            prices[qty] = unit
    return out


def find_part(api, supplier, spn, name):
    """The part the supplier sells as spn (or as the name), else the part with exactly
    this name, in any case; None if there is neither. Two of that name
    stop the run: which to source is a person's decision."""
    # The name too: a three-column list made the name the part number.
    for number in dict.fromkeys([spn, name]):
        found = api.get("/api/sourcing", supplier=supplier, supplier_part_number=number)["data"]
        if found:
            return found[0]["part"]
    hits = [p for p in api.every("/api/parts", q=name) if p["name"].casefold() == name.casefold()]
    if len(hits) > 1:
        sys.exit(f"{len(hits)} parts are named {name!r}: " + ", ".join(p["part_number"] for p in hits)
                 + "; archive or rename one first")
    return hits[0] if hits else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("category", help="category code for new parts, e.g. 101")
    ap.add_argument("supplier", help="supplier code in Foudra, e.g. INOX")
    ap.add_argument("csv", help="the price list: name, supplier's part number (optional), pack quantity, pack price")
    ap.add_argument("--url", help="product link for every part's source")
    ap.add_argument("--currency", help="currency of the prices (default: the supplier's)")
    ap.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    args = ap.parse_args()

    api = Foudra.from_env()
    suppliers = {s["code"].upper(): s for s in api.every("/api/suppliers")}
    supplier = suppliers.get(args.supplier.upper())
    if not supplier:
        sys.exit(f"supplier {args.supplier} does not exist in Foudra; create it on the Suppliers page first")
    code = supplier["code"]
    prices = read_pricelist(args.csv)
    if not prices:
        sys.exit(f"{args.csv}: no prices in it")
    say = "(dry run) " if args.dry_run else ""
    done = {"created": 0, "matched": 0, "sourced": 0, "updated": 0, "unchanged": 0}

    for name, (spn, by_qty) in prices.items():
        spn = spn or name
        part = find_part(api, code, spn, name)
        if part:
            done["matched"] += 1
            print(f"{part['part_number']}  {name}" + ("" if part["name"] == name else f"  (Foudra calls it {part['name']!r})"))
        else:
            print(f"{say}create  {name}  in {args.category}")
            done["created"] += 1
            if not args.dry_run:
                part = api.post("/api/parts", {"category_code": args.category, "name": name,
                                               "part_type": "purchased", "unit_of_measure": "each",
                                               "is_stocked": True})["data"]
                print(f"        → {part['part_number']}")

        src = None
        if part:
            src = next((s for s in api.get(f"/api/parts/{part['id']}/sourcing")["data"]
                        if s["supplier_code"].upper() == code.upper()), None)

        if src and src.get("pack_size"):
            pack = Decimal(src["pack_size"])
        else:
            pack = min(by_qty)
        unit = by_qty.get(pack)
        breaks = {}
        if src:
            breaks = {Decimal(b["min_qty"]): Decimal(b["unit_price"]) for b in src.get("price_breaks") or []}
        breaks.update({q: p for q, p in by_qty.items() if q != pack})

        body = {"pack_size": plain(pack),
                "price_breaks": [{"min_qty": plain(q), "unit_price": plain(p)} for q, p in sorted(breaks.items())]}
        if unit is not None:
            body["unit_price"] = plain(unit)
        if args.currency:
            body["currency"] = args.currency.upper()
        if args.url:
            body["product_url"] = args.url
        if not src or src.get("supplier_part_number") != spn:
            body["supplier_part_number"] = spn

        steps = [f"{plain(q)} @ {plain(p)}" for q, p in sorted(by_qty.items())]
        if not src:
            print(f"        {say}source {code} {spn}: pack {plain(pack)}, " + ", ".join(steps))
            done["sourced"] += 1
        else:
            # Only what this run would send is compared: a field it
            # doesn't send can't differ.
            old = sorted((Decimal(b["min_qty"]), Decimal(b["unit_price"])) for b in src.get("price_breaks") or [])
            now = {"pack_size": plain(Decimal(src["pack_size"])) if src.get("pack_size") else None,
                   "price_breaks": [{"min_qty": plain(q), "unit_price": plain(p)} for q, p in old],
                   "unit_price": plain(Decimal(src["unit_price"])) if src.get("unit_price") else None,
                   "currency": (src.get("currency") or "").upper(), "product_url": src.get("product_url"),
                   "supplier_part_number": src.get("supplier_part_number")}
            if all(now.get(k) == v for k, v in body.items()):
                print(f"        {code} unchanged")
                done["unchanged"] += 1
                continue
            was = f" (was {src.get('supplier_part_number')})" if "supplier_part_number" in body else ""
            print(f"        {say}update {code} {spn}{was}: pack {plain(pack)}, " + ", ".join(steps))
            done["updated"] += 1
        if not args.dry_run:
            api.put(f"/api/parts/{part['id']}/sourcing/{code}", body)

    print(f"done: {done['created']} created, {done['matched']} matched, {done['sourced']} newly sourced, "
          f"{done['updated']} updated, {done['unchanged']} unchanged" + (" (dry run)" if args.dry_run else ""))


if __name__ == "__main__":
    try:
        main()
    except FoudraError as e:
        sys.exit(str(e))
