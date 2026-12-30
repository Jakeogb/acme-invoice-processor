"""Business settings in one place, so policy changes don't need code changes."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Settings:
    # Totals strictly above this get a second, stricter review.
    scrutiny_threshold: Decimal = Decimal("10000")
    # Totals from here up to the threshold are labelled "near limit".
    near_limit_floor: Decimal = Decimal("9500")
    # A unit price more than this fraction above reference is held.
    price_tolerance: Decimal = Decimal("0.10")
    # Tax or shipping above this share of the items is held.
    max_tax_share: Decimal = Decimal("0.15")
    max_shipping_share: Decimal = Decimal("0.20")
    # Allowed rounding difference in invoice math.
    money_tolerance: Decimal = Decimal("0.01")
    # Allowed gap, in days, between the due date and "Net N" terms.
    terms_tolerance_days: int = 2
    # Fraud signs needed before suspicion affects the outcome.
    fraud_signal_limit: int = 2
    base_currency: str = "USD"
    # Most of the time goes to waiting for the AI, so several are checked together.
    invoices_at_once: int = 10
    # If True, a person must sign off every invoice over the threshold.
    human_signoff_over_threshold: bool = False


DEFAULT_SETTINGS = Settings()
