"""Two changes to who holds Financials at once (#1892): the lock leaves exactly one of them standing.

Needs PostgreSQL: SQLite writes no FOR UPDATE, so CI's postgres-only job runs these (STANDARDS.md 8).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection

from billing.spec.financials import give_financials
from membership import financials
from membership.models import AdminCapability, Member
from tests.membership.factories import MembershipPlanFactory

FINANCIALS = AdminCapability.Capability.FINANCIALS


def _admin(username: str) -> User:
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="x")
    Member.objects.filter(user=user).update(status=Member.Status.ACTIVE, fog_role=Member.FogRole.ADMIN)
    return User.objects.get(pk=user.pk)


def _at_once(*changes: Callable[[], None]) -> list[str]:
    """Run every change in its own thread, each pausing between its check and its write; what was refused."""
    barrier = threading.Barrier(len(changes))
    refused: list[str] = []
    errors: list[BaseException] = []
    real_check = financials.check_change

    def slow_check(*args: Any, **kwargs: Any) -> None:
        real_check(*args, **kwargs)
        time.sleep(0.3)

    def run(change: Callable[[], None]) -> None:
        try:
            barrier.wait()
            change()
        except financials.FinancialsGrantError as error:
            refused.append(str(error))
        except BaseException as error:  # surfaced below; a thread's exception is otherwise lost
            errors.append(error)
        finally:
            connection.close()

    with patch("membership.financials.check_change", side_effect=slow_check):
        threads = [threading.Thread(target=run, args=(change,)) for change in changes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
    return refused


def describe_two_holders_each_giving_up_theirs():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_leaves_one_of_them_holding_it():
        MembershipPlanFactory()
        people = [give_financials(_admin(f"holder{n}")) for n in range(2)]
        refused = _at_once(
            *(
                lambda user=user: Member.objects.get(user=user).set_admin_capability(FINANCIALS, False, granted_by=user)
                for user in people
            )
        )
        assert len(refused) == 1
        assert financials.holders().count() == 1


def describe_two_admins_each_taking_the_first_one():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_only_one_in():
        MembershipPlanFactory()
        people = [_admin(f"boss{n}") for n in range(2)]
        refused = _at_once(
            *(
                lambda user=user: Member.objects.get(user=user).sync_admin_capabilities([FINANCIALS], granted_by=user)
                for user in people
            )
        )
        assert refused == [financials.LOCKED_MESSAGE]
        assert financials.holders().count() == 1
