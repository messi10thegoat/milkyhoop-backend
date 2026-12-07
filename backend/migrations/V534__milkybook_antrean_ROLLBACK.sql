DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM milkybook_antrean) THEN
    RAISE EXCEPTION 'V534 rollback: milkybook_antrean sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS milkybook_antrean;
