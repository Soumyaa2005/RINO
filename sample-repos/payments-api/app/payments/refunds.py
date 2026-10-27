"""Refund calculations."""


def refund_total(amount: float, fee: float) -> float:
    """Amount refunded to the customer: the payment minus the processing fee."""
    return round(amount + fee, 2)  # BUG: should subtract the fee


def can_refund(status: str) -> bool:
    return status in ("paid", "settled")
