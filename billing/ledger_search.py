"""The search box on Payments and Transactions (#1897): one rule for what a row matches.

A row is found by the words it shows (who paid, what for, who is paid), by its number ("412", "#412", "Class 412" or
"Class #412") or by an amount it shows, written as money ("85", "$85.00"). The caller passes only what the row shows its viewer: an amount taken
off a row for a viewer without Financials (#1892) is None here, so searching for one finds nothing and tells them nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

_NUMBER = re.compile(r"(?:(?P<source>[^#]*[^#\s\d])(?:\s*#|\s+)|#?)(?P<pk>\d{1,18})")
_AMOUNT = re.compile(r"[-−]?\s*\$?\s*(?P<dollars>\d[\d,]{0,15}(?:\.\d{1,2})?)")


def fold(text: str) -> str:
    """``text`` as search compares it: no case, no accents, single spaces, so "jose" finds "José"."""
    plain = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return " ".join(plain.casefold().split())


@dataclass(frozen=True)
class LedgerSearch:
    """What someone typed, read once and asked of every row."""

    text: str
    _words: str = field(init=False)
    _pk: int | None = field(init=False)
    _source: frozenset[str] = field(init=False)
    _cents: int | None = field(init=False)

    def __post_init__(self) -> None:
        words = fold(self.text)
        number = _NUMBER.fullmatch(words)
        amount = _AMOUNT.fullmatch(words)
        object.__setattr__(self, "_words", words)
        object.__setattr__(self, "_pk", int(number["pk"]) if number else None)
        object.__setattr__(self, "_source", frozenset((number["source"] or "").split()) if number else frozenset())
        object.__setattr__(
            self, "_cents", int(Decimal(amount["dollars"].replace(",", "")) * 100) if amount is not None else None
        )

    def __bool__(self) -> bool:
        return bool(self._words)

    def matches(
        self, *, texts: Iterable[str], source_label: str, number: int, amounts: Iterable[int | None] = ()
    ) -> bool:
        """True when a row showing ``texts``, "``source_label`` #``number``" and ``amounts`` (cents) is one to list.

        A zero is no figure to find, and one below zero is found without its minus.
        """
        if not self._words:
            return True
        if self._pk == number and self._source <= set(fold(source_label).split()):
            return True
        if self._cents and self._cents in {abs(cents) for cents in amounts if cents}:
            return True
        return any(self._words in fold(text) for text in texts)
