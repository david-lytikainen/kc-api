-- Run with the API stopped. Existing six digit numbers keep their digits,
-- for example 123456 becomes KC-000123456.
BEGIN;

ALTER TABLE commission_requests ALTER COLUMN order_number TYPE VARCHAR(12);
ALTER TABLE gallery_orders ALTER COLUMN order_number TYPE VARCHAR(12);
ALTER TABLE gallery_inquiries ALTER COLUMN order_number TYPE VARCHAR(12);
ALTER TABLE order_quote_items ALTER COLUMN order_number TYPE VARCHAR(12);
ALTER TABLE customer_reviews
    ALTER COLUMN order_number TYPE VARCHAR(12),
    ALTER COLUMN discount_redeemed_order_number TYPE VARCHAR(12);

UPDATE commission_requests
SET order_number = 'KC-' || LPAD(order_number, 9, '0')
WHERE order_number ~ '^[0-9]{6}$';

UPDATE gallery_orders
SET order_number = 'KC-' || LPAD(order_number, 9, '0')
WHERE order_number ~ '^[0-9]{6}$';

UPDATE gallery_inquiries
SET order_number = 'KC-' || LPAD(order_number, 9, '0')
WHERE order_number ~ '^[0-9]{6}$';

UPDATE order_quote_items
SET order_number = 'KC-' || LPAD(order_number, 9, '0')
WHERE order_number ~ '^[0-9]{6}$';

UPDATE customer_reviews
SET order_number = 'KC-' || LPAD(order_number, 9, '0')
WHERE order_number ~ '^[0-9]{6}$';

UPDATE customer_reviews
SET discount_redeemed_order_number = 'KC-' || LPAD(discount_redeemed_order_number, 9, '0')
WHERE discount_redeemed_order_number ~ '^[0-9]{6}$';

DO $migration$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM (
            SELECT order_number FROM commission_requests
            UNION ALL SELECT order_number FROM gallery_orders
            UNION ALL SELECT order_number FROM gallery_inquiries
            UNION ALL SELECT order_number FROM order_quote_items
            UNION ALL SELECT order_number FROM customer_reviews
            UNION ALL SELECT discount_redeemed_order_number FROM customer_reviews
        ) AS order_numbers
        WHERE order_number !~ '^KC-[0-9]{9}$'
    ) THEN
        RAISE EXCEPTION 'Unexpected order number format. No changes were committed.';
    END IF;

    IF EXISTS (
        SELECT order_number
        FROM (
            SELECT order_number FROM commission_requests
            UNION ALL SELECT order_number FROM gallery_orders
            UNION ALL SELECT order_number FROM gallery_inquiries
        ) AS orders
        GROUP BY order_number
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate order numbers across order types. No changes were committed.';
    END IF;
END;
$migration$;

COMMIT;
