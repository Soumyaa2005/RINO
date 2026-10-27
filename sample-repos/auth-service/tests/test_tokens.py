from auth.tokens import check_token, make_token


def test_roundtrip():
    assert check_token(make_token(7))
