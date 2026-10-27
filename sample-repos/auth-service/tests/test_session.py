from auth.session import session_key


def test_session_key():
    assert session_key(3) == "session:3"
