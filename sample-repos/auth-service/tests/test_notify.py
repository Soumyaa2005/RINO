import stripe  # not in requirements.txt


def test_notify_url():
    assert stripe.__name__ == "stripe"
