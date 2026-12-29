"""The Django admin's payment tables open only for a holder of Financials (#1892).

Walked over the registry and the billing app itself, so a billing model added later is held to it here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse

from billing.models import BillingSettings, Product, ProductRevenueSplit, TabCharge
from billing.spec.financials import give_financials
from membership.models import CubbyPayment
from plfog.auto_admin import FinancialsOnlyAdmin, guard_payment_models, needs_financials
from sell.models import Sale, SaleArtist
from tests.billing.factories import ProductFactory, TabChargeFactory, TabEntryFactory
from tests.membership.factories import CubbyPaymentFactory

pytestmark = pytest.mark.django_db

OPEN = {BillingSettings, Product}
COVERED = [model for model in apps.get_app_config("billing").get_models() if model not in OPEN]
COVERED += [CubbyPayment, Sale, SaleArtist]
_every = pytest.mark.parametrize("model", COVERED, ids=lambda model: model._meta.label)


def _url(model: Any, page: str, *args: Any) -> str:
    return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_{page}", args=args)


@pytest.fixture
def boss(client: Client) -> User:
    """A superuser without Financials, signed in."""
    user = User.objects.create_superuser(username="boss", password="pass", email="boss@example.com")
    client.force_login(user)
    return user


def _entries(client: Client) -> set[str]:
    apps_listed = client.get(reverse("admin:index")).context["app_list"]
    return {f"{app['app_label']}.{model['object_name']}" for app in apps_listed for model in app["models"]}


def describe_the_covered_models():
    @_every
    def it_is_registered_behind_the_one_rule(model: Any):
        assert needs_financials(model)
        assert isinstance(admin.site._registry[model], FinancialsOnlyAdmin)

    def it_is_nothing_else():
        assert {
            model for model, found in admin.site._registry.items() if isinstance(found, FinancialsOnlyAdmin)
        } == set(COVERED)

    def it_is_named_by_no_open_model_but_a_rental_s_account():
        # A foreign key prints the row it names in lists, filters and pickers. An account's text is a guild and a name.
        named = {
            f"{model._meta.label}.{field.name}"
            for model in admin.site._registry
            if not needs_financials(model)
            for field in [*model._meta.fields, *model._meta.many_to_many]
            if field.related_model and needs_financials(field.related_model)
        }
        assert named == {"membership.CubbyRental.stripe_account"}

    def it_has_no_inline_on_an_open_page():
        inlines = {
            inline.model
            for model, found in admin.site._registry.items()
            if not needs_financials(model)
            for inline in found.inlines
        }
        assert not {model for model in inlines if needs_financials(model)}

    def it_is_guarded_once_however_often_the_guard_runs():
        before = dict(admin.site._registry)
        guard_payment_models()
        assert admin.site._registry == before


def describe_an_admin_without_financials():
    @_every
    def it_is_refused_the_list_and_the_add_page(client: Client, boss: User, model: Any):
        assert client.get(_url(model, "changelist")).status_code == 403
        assert client.get(_url(model, "add")).status_code == 403
        assert client.post(_url(model, "add"), {}).status_code == 403
        assert client.post(_url(model, "changelist"), {"action": "delete_selected"}).status_code == 403

    @pytest.mark.parametrize("factory", [TabChargeFactory, TabEntryFactory, CubbyPaymentFactory])
    @pytest.mark.parametrize("page", ["change", "delete", "history"])
    def it_is_refused_a_row_s_own_pages(client: Client, boss: User, factory: Any, page: str):
        row = factory()
        assert client.get(_url(type(row), page, row.pk)).status_code == 403
        if page != "history":
            assert client.post(_url(type(row), page, row.pk), {"post": "yes"}).status_code == 403
        assert type(row).objects.filter(pk=row.pk).exists()

    def it_is_refused_autocomplete(client: Client, boss: User):
        query = {"app_label": "billing", "model_name": "tabentry", "field_name": "tab", "term": ""}
        assert client.get(reverse("admin:autocomplete"), query).status_code == 403

    def it_sees_only_the_settings_and_products_on_the_index(client: Client, boss: User):
        listed = _entries(client)
        assert {name for name in listed if name.startswith("billing.")} == {
            "billing.BillingSettings",
            "billing.Product",
        }
        assert not listed & {model._meta.label for model in COVERED}
        for name in ("billingsettings", "product"):
            assert client.get(f"/admin/billing/{name}/", follow=True).status_code == 200

    def it_reads_no_amount_from_its_recent_actions_or_a_search(client: Client, boss: User):
        charge = TabChargeFactory(amount=Decimal("87.65"))
        LogEntry.objects.create(
            user=boss,
            content_type=ContentType.objects.get_for_model(TabCharge),
            object_id=str(charge.pk),
            object_repr=str(charge),
            action_flag=CHANGE,
            change_message="",
        )
        for url in (reverse("admin:index"), reverse("admin:app_list", args=["billing"])):
            assert "87.65" not in client.get(url).content.decode()
        found = client.get(reverse("admin:search"), {"s": charge.tab.member.full_legal_name, "extended": "1"})
        assert "87.65" not in found.content.decode()

    def it_reads_no_amount_when_deleting_what_a_payment_hangs_on(client: Client, boss: User):
        payment = CubbyPaymentFactory(amount_cents=8765)
        rental = payment.rental
        page = client.get(_url(type(rental), "delete", rental.pk)).content.decode()
        assert "have permission to delete" in page and "87.65" not in page
        chosen = {"action": "delete_selected", "_selected_action": [rental.pk]}
        assert "87.65" not in client.post(_url(type(rental), "changelist"), chosen).content.decode()

    def it_still_deletes_a_product_with_its_splits(client: Client, boss: User):
        product = ProductFactory()
        if not product.splits.exists():
            ProductRevenueSplit.objects.create(product=product, recipient_type="admin", percent=Decimal("100"))
        assert client.post(_url(Product, "delete", product.pk), {"post": "yes"}).status_code == 302
        assert not Product.objects.filter(pk=product.pk).exists()

    def it_gets_no_link_to_the_admin_from_a_tab_s_detail(client: Client, boss: User):
        page = client.get("/billing/admin/dashboard/?tab=payments")
        assert 'id="tdm-admin-link"' not in page.content.decode()


def describe_a_holder():
    @_every
    def it_opens_the_list(client: Client, boss: User, model: Any):
        give_financials(boss)
        assert client.get(_url(model, "changelist")).status_code == 200

    def it_opens_a_row_and_sees_the_models_on_the_index(client: Client, boss: User):
        give_financials(boss)
        charge = TabChargeFactory()
        assert client.get(_url(TabCharge, "change", charge.pk)).status_code == 200
        assert {model._meta.label for model in COVERED} <= _entries(client)

    def it_keeps_what_a_page_already_refused(client: Client, boss: User):
        give_financials(boss)
        charge = TabChargeFactory()
        assert client.post(_url(TabCharge, "delete", charge.pk), {"post": "yes"}).status_code == 403

    def it_still_needs_the_admin_site_itself(client: Client):
        client.force_login(give_financials(User.objects.create_user(username="bookkeeper", email="b@example.com")))
        assert client.get(_url(TabCharge, "changelist")).status_code == 302
