DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM milkybook_antrean) THEN
    RAISE EXCEPTION 'V535 rollback: milkybook_antrean sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS milkybook_antrean;
