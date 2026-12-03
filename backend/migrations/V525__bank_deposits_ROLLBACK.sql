DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM bank_deposit_batches) OR EXISTS (SELECT 1 FROM bank_deposit_items) THEN
    RAISE EXCEPTION 'V525 rollback: tabel setoran sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS bank_deposit_items;
DROP TABLE IF EXISTS bank_deposit_batches;
