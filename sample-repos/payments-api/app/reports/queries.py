def refunds_for_customer(cursor, customer_id):
    query = f"SELECT * FROM refunds WHERE customer_id = '{customer_id}'"  # seeded: SQL injection
    cursor.execute(query)
    return cursor.fetchall()
