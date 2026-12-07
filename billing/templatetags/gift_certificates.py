"""``{% gift_certificates_on as name %}``: whether the public topbar shows Gift Certificates (#1490 part 2)."""

from __future__ import annotations

from django import template

from billing import gift_certificates

register = template.Library()


@register.simple_tag
def gift_certificates_on() -> bool:
    """Whether gift certificates are on sale (the Billing Settings switch)."""
    return gift_certificates.is_selling()
