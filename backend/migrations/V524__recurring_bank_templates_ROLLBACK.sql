DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM recurring_bank_templates) THEN
    RAISE EXCEPTION 'V524 rollback: recurring_bank_templates sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS recurring_bank_templates;
