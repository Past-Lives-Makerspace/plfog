"""The public piece page a Shopper opens from a piece's QR label (#1484, part 3).

``/p/<uuid>/`` on the classes host, for anyone, with no account. The members host sends the same
path there (``PUBLIC_ONLY_PATH_PREFIXES``), so a printed label keeps working for years. Part 4 adds
**Yes, buy it**, its Checkout (behind the Piece sales switch) and the page the Shopper returns to.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from billing.exceptions import GiftCodeNotFoundError, GiftCodeTriesExceededError
from billing.gift_certificates import CHECKOUT_MISS_MESSAGE, is_selling, lookup_code
from billing.models import BillingSettings, Credit, GiftCertificate
from core.abuse_limits import client_rate_key
from membership.models import Member
from sell import sales
from sell.forms import CodeBuyerForm
from sell.models import Piece, Sale

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from billing.credit_spend import CreditSpend

logger = logging.getLogger(__name__)

WRONG_PIECE_TEMPLATE = "sell/public/wrong_piece.html"

#: Tells the public topbar no tab of its own is open, so Classes is not marked current.
NAV = {"public_nav": "piece"}

#: The shop pages light the topbar's Shop link (#1752).
SHOP_NAV = {"public_nav": "shop"}

#: What the Shopper reads when Stripe could not open the payment page.
CHECKOUT_FAILED = "We couldn't open the payment page just now. Try again in a minute."


#: What the Shopper reads when the gift code no longer pays what the page showed (#1490 part 8).
CODE_CHANGED = "Your gift code changed since you applied it. Check the price and try again."

#: The session key the return page reads a sale a gift code paid in full from, as Stripe's session id is for a card.
CODE_SALE_SESSION_KEY = "piece_code_sale"


#: The one time token a covered sale's page carries, so a double tap sells once (``sales.buy_with_code``).
PRESS_TOKEN = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class CodeQuote:
    """A piece's bill with the gift code the Shopper typed (#1490 part 8): the code, what it pays, or why not."""

    spend: CreditSpend
    certificate: GiftCertificate | None = None
    error: str = ""


def _code_rate_key(request: HttpRequest) -> str:
    """Who a miss counts against: a signed in member, else the address, as class checkout keys it (#1490 part 4c)."""
    member = Member.objects.filter(user_id=request.user.pk).first() if request.user.is_authenticated else None
    return str(member.pk) if member is not None else f"ip:{client_rate_key(request)}"


def _code_quote(request: HttpRequest, piece: Piece, typed: str) -> CodeQuote:
    """The bill for ``piece`` with the code ``typed``: one lookup, so one counted miss, per request.

    Any code that does not pay, a used up one included, reads the class checkout's one message.
    """
    certificate: GiftCertificate | None = None
    error = ""
    if typed:
        try:
            certificate = lookup_code(_code_rate_key(request), typed)
        except GiftCodeTriesExceededError as refusal:
            error = str(refusal)
        except GiftCodeNotFoundError:
            error = CHECKOUT_MISS_MESSAGE
    if certificate is not None and not Credit.objects.code_balance(certificate) > 0:
        certificate, error = None, CHECKOUT_MISS_MESSAGE
    return CodeQuote(spend=sales.plan_with_code(piece, certificate), certificate=certificate, error=error)


def _piece_context(request: HttpRequest, piece: Piece, *, typed: str = "", **extra: Any) -> dict[str, Any]:
    """What ``sell/public/piece.html`` reads: the piece, Yes, buy it, and the gift code's bill while codes are on."""
    can_buy = piece.open_for_checkout()
    takes_codes = can_buy and is_selling()
    return {
        "piece": piece,
        "can_buy": can_buy,
        "takes_codes": takes_codes,
        "code": _code_quote(request, piece, typed) if takes_codes else None,
        "code_open": "gift_open" in request.GET or bool(typed),
        "press": uuid.uuid4().hex,
        **NAV,
        **extra,
    }


def _not_for_sale(request: HttpRequest, piece: Piece | None) -> HttpResponse:
    """The 404 a Shopper reads instead of a piece: the wrong-piece help for an address no piece has, or
    "no longer for sale" for a hidden piece (#1585)."""
    return render(request, WRONG_PIECE_TEMPLATE, {"no_longer_for_sale": piece is not None, **NAV}, status=404)


@require_safe
def piece_page(request: HttpRequest, token: str) -> HttpResponse:
    """The piece, the wrong-piece help, or "no longer for sale".

    The help answers **No, this isn't it** (``?wrong=1``) as a page and an address no piece has as a
    404; a hidden piece says it is no longer for sale, with the support email (#1585).
    """
    if "wrong" in request.GET:
        return render(request, WRONG_PIECE_TEMPLATE, NAV)
    piece = Piece.objects.on_public_page(token)
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    typed = request.GET.get("gift_code", "").strip()
    return render(request, "sell/public/piece.html", _piece_context(request, piece, typed=typed))


@require_POST
def buy(request: HttpRequest, token: str) -> HttpResponse:
    """**Yes, buy it**: open the Stripe Checkout that holds the Shopper's card.

    Refused with no session made unless :meth:`Piece.open_for_checkout`: an unknown address gets the
    wrong-piece help, a hidden piece "no longer for sale", and the switch off or none left goes back to
    the piece's page. A second submit of a page whose covered sale already went through (a double tap
    that lands after the first committed) goes to that sale's return page, not to "code did not work".
    """
    piece = Piece.objects.on_public_page(token)
    sold = _sold_on_this_press(request, piece)
    if sold is not None:
        return sold
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    if not piece.open_for_checkout():
        return redirect("sell_public:piece", token=piece.uuid)
    typed = request.POST.get("gift_code", "").strip()
    certificate: GiftCertificate | None = None
    code_cents = 0
    if typed:
        if not is_selling():
            # A code pays only while the Gift certificates switch is on (#1490 part 8): a crafted post opens nothing.
            return redirect("sell_public:piece", token=piece.uuid)
        quote = _code_quote(request, piece, typed)
        if quote.certificate is None:
            messages.error(request, quote.error)
            return redirect("sell_public:piece", token=piece.uuid)
        if str(quote.spend.code_cents) != request.POST.get("gift_shown_cents", ""):
            messages.error(request, CODE_CHANGED)
            return redirect("sell_public:piece", token=piece.uuid)
        if quote.spend.covers:
            return _buy_with_code(request, piece, quote)
        certificate, code_cents = quote.certificate, quote.spend.code_cents
    try:
        checkout_url = sales.start_checkout(piece, certificate=certificate, code_cents=code_cents)
    except Exception:
        logger.exception("Piece sale: Checkout failed to open for piece %s.", piece.pk)
        messages.error(request, CHECKOUT_FAILED)
        return redirect("sell_public:piece", token=piece.uuid)
    return redirect(checkout_url)


def _to_code_sale(request: HttpRequest, piece: Piece, sale: Sale) -> HttpResponse:
    """Send the Shopper to the return page of the sale their gift code paid in full, its pk in the session."""
    request.session[CODE_SALE_SESSION_KEY] = sale.pk
    return redirect(reverse("sell_public:bought", args=[piece.uuid]) + "?code=1")


def _sold_on_this_press(request: HttpRequest, piece: Piece | None) -> HttpResponse | None:
    """The return page when this post's press token already made a sale of ``piece``, else None."""
    press = request.POST.get("press", "")
    if piece is None or not PRESS_TOKEN.fullmatch(press):
        return None
    sale = Sale.objects.filter(piece=piece, stripe_session_id=f"{sales.CODE_PRESS_PREFIX}{press}").first()
    return _to_code_sale(request, piece, sale) if sale is not None else None


def _buy_with_code(request: HttpRequest, piece: Piece, quote: CodeQuote) -> HttpResponse:
    """A gift code pays it all: ask who is buying, sell it at once, and send the Shopper to the return page.

    The name and email Stripe would have asked are asked here (:class:`~sell.forms.CodeBuyerForm`); a
    missing one shows the page again with the code still applied. The sale's pk rides the session to
    the return page, so nobody else's sale can be opened by its number.
    """
    form = CodeBuyerForm(request.POST)
    press = request.POST.get("press", "")
    if not PRESS_TOKEN.fullmatch(press):
        messages.error(request, CODE_CHANGED)
        return redirect("sell_public:piece", token=piece.uuid)
    if not form.is_valid():
        typed = cast("GiftCertificate", quote.certificate).code
        return render(request, "sell/public/piece.html", _piece_context(request, piece, typed=typed, buyer_form=form))
    try:
        sale = sales.buy_with_code(
            piece.pk,
            certificate_id=cast("GiftCertificate", quote.certificate).pk,
            shown_cents=quote.spend.code_cents,
            buyer_name=form.cleaned_data["buyer_name"],
            buyer_email=form.cleaned_data["buyer_email"],
            press=press,
        )
    except sales.CodeChanged:
        messages.error(request, CODE_CHANGED)
        return redirect("sell_public:piece", token=piece.uuid)
    if sale is None:
        return redirect("sell_public:piece", token=piece.uuid)
    return _to_code_sale(request, piece, sale)


def _paid_with_code(sale: Sale | None) -> dict[str, Any]:
    """The return page's gift code lines for ``sale``: the code, its part, and what stays on it; empty with none."""
    if sale is None or not sale.credit_cents:
        return {}
    line = Credit.objects.filter(sale=sale).select_related("certificate").first()
    certificate = cast("GiftCertificate", line.certificate) if line is not None else None
    return {
        "sale": sale,
        # Only the last four: the return address can be shared, and the code still holds money.
        "gift_code": f"ending {certificate.code[-4:]}" if certificate is not None else "",
        "code_left_cents": Credit.objects.code_balance(certificate) if certificate is not None else 0,
    }


@require_safe
def bought(request: HttpRequest, token: str) -> HttpResponse:
    """Stripe's return page: settle the Checkout if the webhook has not, then say how it went.

    Thank you when the Shopper's card was charged; "just sold" when the last copy went to someone
    else and the hold was released; "your gift code changed" when the code was spent elsewhere first
    and the hold was released (#1490 part 8); still confirming when Stripe has not answered yet. A sale
    a gift code paid in full comes back with ``?code=1`` and its pk in the session.
    """
    piece = Piece.objects.on_return_page(token)
    if piece is None:
        return render(request, WRONG_PIECE_TEMPLATE, NAV, status=404)
    sale: Sale | None = None
    session_id = request.GET.get("session_id", "")
    if "code" in request.GET and not session_id:
        sale_pk = request.session.get(CODE_SALE_SESSION_KEY)
        sale = Sale.objects.filter(pk=sale_pk, piece=piece).first() if isinstance(sale_pk, int) else None
        outcome = sales.Outcome.BOUGHT if sale is not None else sales.Outcome.PENDING
    else:
        outcome = sales.settle_landed(piece, session_id)
        if outcome == sales.Outcome.BOUGHT and session_id:
            sale = Sale.objects.filter(stripe_session_id=session_id, piece=piece).first()
    context = {"piece": piece, "outcome": outcome, **_paid_with_code(sale), **NAV}
    return render(request, "sell/public/bought.html", context)


@require_safe
def label_sheet(request: HttpRequest, token: str) -> HttpResponse:
    """A piece's shelf tag alone on a page that opens the print dialog (#1585): Print Label's **Print**.

    On the public host, so the app shells open it in the phone's own browser, which prints or saves a
    PDF. Shows only what the tag carries. A hidden piece says it is no longer for sale, as its page
    does, so the sheet never shows what the page hides; an artist relists it before printing.
    """
    piece = Piece.objects.on_public_page(token)
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    return render(request, "sell/public/label_sheet.html", {"piece": piece, "qr_svg": piece.qr_svg()})


def _shops_on() -> None:
    """Shop pages exist only while the Piece sales switch is on, like every Sell Your Work page (#1609).

    Raises:
        Http404: The switch is off.
    """
    if not BillingSettings.piece_sales_on():
        raise Http404


@require_safe
def artist_shop(request: HttpRequest, artist_slug: str) -> HttpResponse:
    """``/shop/<artist>/``: an artist's pieces for sale, each opening its piece page (#1609).

    A 404 for an address no artist has, an artist whose shop is Off, or the switch off. Unlisted still opens.
    """
    _shops_on()
    artist = Member.objects.shop_owner(artist_slug)
    if artist is None:
        raise Http404
    pieces = Piece.objects.in_shop_of(artist)
    return render(request, "sell/public/shop.html", {"artist": artist, "pieces": pieces, **SHOP_NAV})


@require_safe
def past_lives_shop(request: HttpRequest) -> HttpResponse:
    """``/shop/``: every Listed artist's pieces for sale, each card naming its artists (#1609)."""
    _shops_on()
    pieces = Piece.objects.in_past_lives_shop()
    return render(request, "sell/public/shop.html", {"artist": None, "pieces": pieces, **SHOP_NAV})
