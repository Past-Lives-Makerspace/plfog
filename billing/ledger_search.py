"""The search box on Payments and Transactions (#1897): one rule for what a row matches.

A row is found by the words it shows (who paid, what for, who is paid), by its number ("412", "#412" or "Class #412")
or by an amount written as money ("85", "$85.00"). The caller passes only what the row shows its viewer: an amount taken
off a row for a viewer without Financials (#1892) is None here, so searching for one finds nothing and tells them nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

_NUMBER = re.compile(r"(?:(?P<source>.*\S)\s*)?#(?P<pk>\d{1,18})")
_AMOUNT = re.compile(r"\$?\s*(?P<dollars>\d[\d,]{0,15}(?:\.\d{1,2})?)")


@dataclass(frozen=True)
class LedgerSearch:
    """What someone typed, read once and asked of every row."""

    text: str
    _words: str = field(init=False)
    _pk: int | None = field(init=False)
    _source: str = field(init=False)
    _cents: int | None = field(init=False)

    def __post_init__(self) -> None:
        words = " ".join(self.text.split()).casefold()
        number = _NUMBER.fullmatch(words)
        amount = _AMOUNT.fullmatch(words)
        pk = int(number["pk"]) if number else (int(words) if words.isdecimal() and len(words) <= 18 else None)
        object.__setattr__(self, "_words", words)
        object.__setattr__(self, "_pk", pk)
        object.__setattr__(self, "_source", (number["source"] or "") if number else "")
        object.__setattr__(
            self, "_cents", int(Decimal(amount["dollars"].replace(",", "")) * 100) if amount is not None else None
        )

    def __bool__(self) -> bool:
        return bool(self._words)

    def matches(
        self, *, texts: Iterable[str], source_label: str, number: int, amounts: Iterable[int | None] = ()
    ) -> bool:
        """True when a row showing ``texts``, "``source_label`` #``number``" and ``amounts`` (cents) is one to list."""
        if not self._words:
            return True
        if self._pk == number and self._source in source_label.casefold():
            return True
        if self._cents is not None and self._cents in amounts:
            return True
        return any(self._words in text.casefold() for text in texts)
