DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM bank_transaction_lines) THEN
    RAISE EXCEPTION 'V520 rollback: bank_transaction_lines sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS bank_transaction_lines;
