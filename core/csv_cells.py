"""What a person typed, made safe to put in a CSV cell.

A spreadsheet runs a cell that starts like a formula, and a name in an export can come from a public form. Every export
passes the text people type through :func:`neutralise_formula`; the figures the portal works out stay as they are, since
a negative amount starts with a minus and must still add up.
"""

from __future__ import annotations

_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")


def neutralise_formula(cell: str) -> str:
    """Prefix an apostrophe to text a spreadsheet would run as a formula (CSV injection).

    A cell holding what someone typed (an instructor's name) must open as text in Excel or
    Sheets, never as a live formula such as ``=HYPERLINK(...)``.
    """
    return f"'{cell}" if cell.startswith(_FORMULA_LEADS) else cell
