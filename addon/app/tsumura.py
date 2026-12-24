"""Tsumura packaging classification (local extension).

Tsumura medical Kampo granules encode the TJ product number in the
sachet design (medical.tsumura.co.jp packaging_color_design.pdf):
the ones digit is a colour, tens/hundreds are lines (thick = 50,
thin = 10), and the line colour is black when the ones digit is 4 or 6,
white otherwise. This is manufacturer packaging information with no
home in JAHIS or JP Core, so it is carried as a documented local
extension; the underlying product number is stored, the design is
derived.
"""

from __future__ import annotations

import re

ONES_COLOURS = {
    0: "濃紺色", 1: "水色", 2: "緑色", 3: "黄緑色", 4: "黄色",
    5: "オレンジ色", 6: "ベージュ色", 7: "茶色", 8: "赤色", 9: "ピンク色",
}

# Name fragments for products whose TJ number is not in the name.
# Deliberately small: unknown products stay unclassified rather than
# guessed, and the number can be set explicitly per medicine.
KNOWN_PRODUCTS = {
    "半夏厚朴湯": 16,
    "抑肝散エキス": 54,  # not 抑肝散加陳皮半夏 (TJ-83); checked after it
    "抑肝散加陳皮半夏": 83,
}


def derive_product_number(name: str, explicit: str = "") -> int | None:
    m = re.search(r"(?:TJ[-\s]?)?(\d{1,3})", explicit or "")
    if explicit and m:
        return int(m.group(1))
    m = re.search(r"TJ[-\s]?(\d{1,3})", name or "", re.IGNORECASE)
    if m:
        return int(m.group(1))
    for fragment in sorted(KNOWN_PRODUCTS, key=len, reverse=True):
        if fragment in (name or ""):
            return KNOWN_PRODUCTS[fragment]
    return None


def packaging(number: int | None) -> dict | None:
    if not number or number <= 0:
        return None
    ones = number % 10
    rest = number - ones
    thick, rem = divmod(rest, 50)
    thin = rem // 10
    return {
        "system": "tsumura-tj-packaging",
        "product_number": number,
        "product_code": f"TJ-{number}",
        "sachet_colour": ONES_COLOURS[ones],
        "ones_digit": ones,
        "thick_lines": thick,   # each 50
        "thin_lines": thin,     # each 10
        "line_colour": "黒色" if ones in (4, 6) else "白色",
    }


def classify(name: str, explicit: str = "") -> dict | None:
    if "ツムラ" not in (name or "") and not explicit:
        return None
    return packaging(derive_product_number(name, explicit))
