DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM bank_transaction_pending) THEN
    RAISE EXCEPTION 'V526 rollback: bank_transaction_pending sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS bank_transaction_pending;
