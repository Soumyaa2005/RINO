from inventory.stock import available, in_stock


def test_available_basic():
    assert available({"a": 5}, "a") == 5


def test_available_with_reserved():
    assert available({"a": 5, "a:reserved": 2}, "a") == 3


def test_available_missing():
    assert available({}, "a") == 0


def test_in_stock():
    assert in_stock({"a": 1}, "a")
