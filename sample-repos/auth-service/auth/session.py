import os  # seeded: unused import


def session_key(user_id):
    return f"session:{user_id}"
