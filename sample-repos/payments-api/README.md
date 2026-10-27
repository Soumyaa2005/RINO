# payments-api (Rino sample)

Seeded bugs:
- `app/payments/refunds.py`: refund total ignores the fee (failing test in a core module -> Critical once `app/payments/` is a core module)
- `app/config.py`: hardcoded password (bandit B105 -> at least High)
- `app/reports/queries.py`: SQL built with an f-string (bandit B608 -> at least High)
- `scripts/seed.py`: `shell=True` (bandit B602, lowered one level because it's under scripts/)
