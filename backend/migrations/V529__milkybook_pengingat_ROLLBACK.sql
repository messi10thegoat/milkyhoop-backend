DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM milkybook_pengingat) THEN
    RAISE EXCEPTION 'V529 rollback: milkybook_pengingat sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS milkybook_pengingat;
