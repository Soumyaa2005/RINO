from app.payments.refunds import can_refund, refund_total


def test_refund_subtracts_fee():
    assert refund_total(100.0, 2.5) == 97.5


def test_partial_refund_subtracts_fee():
    assert refund_total(40.0, 1.0) == 39.0


def test_can_refund_paid():
    assert can_refund("paid")
