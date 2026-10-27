# inventory (Rino sample)

Seeded bugs:
- `inventory/stock.py`: uses an undefined name; 3 tests fail with the same NameError (one finding), and pylint's E0602 for it is merged in
- `tests/test_flaky.py`: fails on the first run, passes on re-run (flaky, not a code bug)
- `venv/`: vendored junk with problems that must be ignored (noise)
- `assert` in tests (bandit B101) is dropped as noise
- `inventory/report.py`: bare `except` (pylint W0702 -> Low)
