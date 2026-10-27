def safe_total(values):
    try:
        return sum(values)
    except:  # seeded: bare except
        return 0
