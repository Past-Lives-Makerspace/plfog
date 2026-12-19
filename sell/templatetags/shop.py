"""``{% shop_open as name %}``: whether the public topbar shows Shop (#1752)."""

from __future__ import annotations

from django import template

from billing.models import BillingSettings

register = template.Library()


@register.simple_tag
def shop_open() -> bool:
    """Whether the shop pages are up: the Piece sales switch, the same test ``/shop/`` 404s on."""
    return BillingSettings.piece_sales_on()
