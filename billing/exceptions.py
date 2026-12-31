"""Domain exceptions for the billing app."""


class TabLockedError(Exception):
    """Raised when attempting to add an entry to a locked tab."""


class TabLimitExceededError(Exception):
    """Raised when adding an entry would exceed the member's tab limit."""


class NoPaymentMethodError(Exception):
    """Raised when billing is attempted but no payment method is on file."""


class RefundError(Exception):
    """Base for refund failures — also raised directly when Stripe rejects a refund."""


class RefundNotPossibleError(RefundError):
    """Raised when a source has no Stripe payment on file to refund."""


class AlreadyRefundedError(RefundError):
    """Raised when a source's payment is already fully refunded."""


class InvalidRefundAmountError(RefundError):
    """Raised when a requested refund amount is zero, negative, or exceeds the refundable remainder."""


class StripeSettlementNotReadyError(Exception):
    """Raised when Stripe holds a payment but has not settled it yet: no charge, or no balance transaction."""


class StripeAccountUnavailableError(Exception):
    """Raised when a fee read needs a Stripe account whose secret key is not set for the current mode."""


class GiftCodeError(Exception):
    """Base for a gift certificate code that cannot be redeemed (#1490 part 3); ``str()`` is what the member reads."""


class GiftCodeNotFoundError(GiftCodeError):
    """Raised for a code no issued certificate holds. One message for every miss, so a miss says nothing about codes near it."""

    def __init__(self) -> None:
        super().__init__("That code does not match a gift certificate. Check it against the email and try again.")


class GiftCodeUsedError(GiftCodeError):
    """Raised when a certificate's code holds nothing any more: it was already redeemed, by anyone."""

    def __init__(self) -> None:
        super().__init__("This gift certificate has already been redeemed, so there is nothing left on it to add.")


class CertificateNotResendableError(Exception):
    """Raised when a gift certificate's email cannot be sent again (#1932); ``str()`` is what staff read."""


class GiftCodeTriesExceededError(GiftCodeError):
    """Raised when a member has typed too many codes that match nothing; the cap lifts within the hour."""

    def __init__(self) -> None:
        super().__init__("Too many codes that did not match. Wait an hour, then try again.")


class SignupMovedOnError(Exception):
    """Raised when credit would be held on a class signup that was paid, confirmed or let go since it was read (#1842)."""


class CreditChangedError(Exception):
    """Raised when a member's dollar credit moved between the page's read and the spend's lock (#1490 part 4)."""

    def __init__(self) -> None:
        super().__init__("Your credit just changed. Check the total and try again.")
