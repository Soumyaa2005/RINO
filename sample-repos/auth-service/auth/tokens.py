def make_token(user_id):
    return f"tok-{user_id}"


def check_token(token)  # seeded: missing colon
    return token.startswith("tok-")
