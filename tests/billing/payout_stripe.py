"""A Stripe that keeps transfers the way Stripe does, for specs of a send cut off partway (#1920).

It stands behind ``stripe_utils``' own calls. A transfer is made before the answer goes out, so the answer can be lost.
A key is remembered, with its request and its answer (a refusal too), for 24 hours; used again with another request it is
refused.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import stripe
from django.db import OperationalError


class ProcessKilled(BaseException):
    """The server stopped: nothing after this runs, not even an ``except Exception``."""


#: How an answer from Stripe can be lost, and what the send sees.
CUTS: dict[str, type[BaseException]] = {
    "killed": ProcessKilled,
    "timed out": stripe.APIConnectionError,
    "database dropped": OperationalError,
}


class TransferStripe:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.transfers: list[SimpleNamespace] = []
        self.reversals: list[SimpleNamespace] = []
        self.calls: list[str] = []
        self.keys: dict[str, tuple[datetime, dict[str, Any], Any]] = {}
        self.cut: type[BaseException] | None = None  # how the answer to a transfer is lost, once
        self.cut_after = 1  # which transfer from now loses it
        self.unreached = False  # the cut request never got to Stripe
        self.in_flight = False  # the cut request lands, but only after the next lookup
        self.refusing = False
        self.down: Exception | None = None  # what every lookup raises

    # The calls ``stripe_utils`` makes -------------------------------------------------

    def client(self) -> Any:
        reversals = SimpleNamespace(create=self._reverse, list=self._list_reversals)
        transfers = SimpleNamespace(create=self._create, list=self._list, reversals=reversals)
        intents = SimpleNamespace(retrieve=self._intent)
        return SimpleNamespace(v1=SimpleNamespace(transfers=transfers, payment_intents=intents))

    @contextmanager
    def answering(self) -> Iterator[TransferStripe]:
        """Every Stripe call and every clock read answers from here."""
        with (
            patch("billing.stripe_utils._get_stripe_client", side_effect=self.client),
            patch("django.utils.timezone.now", side_effect=lambda: self.now),
        ):
            yield self

    def _intent(self, payment_intent_id: str) -> Any:
        self.calls.append("intent")
        return SimpleNamespace(latest_charge=f"ch_{payment_intent_id}")

    def _list(self, params: dict[str, Any]) -> Any:
        self.calls.append("list")
        if self.down is not None:
            raise self.down
        since = params["created"]["gte"]
        shown = [t for t in reversed(self.transfers) if t.created >= since and not t.unlisted]
        for transfer in self.transfers:
            transfer.unlisted = False
        return SimpleNamespace(auto_paging_iter=lambda: iter(shown))

    def _create(self, params: dict[str, Any], options: dict[str, str]) -> Any:
        self.calls.append("transfer")
        lost = self._lost()
        if lost is not None and self.unreached:
            raise lost("cut off")
        answer = self._answer(params, options["idempotency_key"], unlisted=lost is not None and self.in_flight)
        if lost is not None:
            raise lost("cut off")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _lost(self) -> type[BaseException] | None:
        if self.cut is None:
            return None
        self.cut_after -= 1
        if self.cut_after > 0:
            return None
        lost, self.cut, self.cut_after = self.cut, None, 1
        return lost

    def _answer(self, params: dict[str, Any], key: str, *, unlisted: bool) -> Any:
        self.keys = {k: kept for k, kept in self.keys.items() if self.now - kept[0] < timedelta(hours=24)}
        if key in self.keys:
            _at, asked, answer = self.keys[key]
            if asked != params:
                return stripe.IdempotencyError(
                    "Keys for idempotent requests can only be used with the same parameters."
                )
            return answer
        answer: Any = stripe.InvalidRequestError("Insufficient funds in your Stripe balance.", param=None)
        if not self.refusing:
            answer = SimpleNamespace(
                id=f"tr_{len(self.transfers) + 1}",
                amount=params["amount"],
                destination=params["destination"],
                metadata=params["metadata"],
                created=int(self.now.timestamp()),
                unlisted=unlisted,
            )
            self.transfers.append(answer)
        self.keys[key] = (self.now, params, answer)
        return answer

    def _reverse(self, transfer_id: str, params: dict[str, Any], options: dict[str, str]) -> Any:
        made = SimpleNamespace(id=f"trr_{len(self.reversals) + 1}", transfer=transfer_id, **params)
        self.reversals.append(made)
        return made

    def _list_reversals(self, transfer_id: str, params: dict[str, Any]) -> Any:
        found = [made for made in self.reversals if made.transfer == transfer_id]
        return SimpleNamespace(auto_paging_iter=lambda: iter(found))

    # What the specs read ---------------------------------------------------------------

    @property
    def sent(self) -> list[int]:
        return [transfer.amount for transfer in self.transfers]

    def sent_for(self, payout_pk: int) -> int:
        return sum(t.amount for t in self.transfers if t.metadata["payout_pk"] == str(payout_pk))
