DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM milkybook_percakapan) THEN
    RAISE EXCEPTION 'V530 rollback: milkybook_percakapan sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS milkybook_percakapan;
