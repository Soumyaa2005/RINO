def available(stock: dict, sku: str) -> int:
    reserved = stock.get(f"{sku}:reserved", 0)
    return stock.get(sku, 0) - reserverd  # seeded: typo, NameError


def in_stock(stock: dict, sku: str) -> bool:
    return stock.get(sku, 0) > 0
