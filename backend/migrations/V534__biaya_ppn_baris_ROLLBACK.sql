-- ROLLBACK V534. Menolak bila ada baris biaya yang sudah memakai kolom baru (data pajak per baris akan hilang).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM expense_items WHERE tax_amount <> 0 OR tax_rate <> 0 OR tax_id IS NOT NULL)
       OR EXISTS (SELECT 1 FROM expenses WHERE harga_termasuk_pajak) THEN
        RAISE EXCEPTION 'ROLLBACK V534 ditolak: ada biaya yang memakai PPN per baris / harga termasuk pajak';
    END IF;
END $$;
ALTER TABLE expense_items DROP COLUMN IF EXISTS tax_id;
ALTER TABLE expense_items DROP COLUMN IF EXISTS tax_rate;
ALTER TABLE expense_items DROP COLUMN IF EXISTS tax_amount;
ALTER TABLE expenses DROP COLUMN IF EXISTS harga_termasuk_pajak;
