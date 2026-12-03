-- ROLLBACK V523: NUMERIC(18,2) -> BIGINT. Menolak bila ada selisih bersen (konversi balik akan membuang sen = data hilang).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM reconciliation_sessions WHERE difference IS NOT NULL AND difference <> trunc(difference)) THEN
        RAISE EXCEPTION 'ROLLBACK V523 ditolak: ada difference bersen; konversi ke BIGINT akan membuang sen';
    END IF;
    ALTER TABLE reconciliation_sessions ALTER COLUMN difference TYPE BIGINT USING difference::bigint;
END $$;
