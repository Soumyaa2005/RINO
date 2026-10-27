# auth-service (Rino sample)

Seeded bugs:
- `auth/tokens.py`: syntax error, so every test importing it fails to load (Critical: repo code crashes on import)
- `tests/test_notify.py` imports `stripe`, which isn't in requirements.txt (not a code bug: environment)
- `auth/session.py`: unused import (pylint W0611 -> Low)
