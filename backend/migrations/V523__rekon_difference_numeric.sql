-- V523: reconciliation_sessions.difference BIGINT -> NUMERIC(18,2) (rekon sampai sen; ikut Accurate).
-- Skema-saja: nilai lama dikonversi apa adanya (bigint -> numeric tanpa kehilangan), NOL baris diubah isinya.
-- Kolom lain sesi (statement_*_balance, cleared_balance) sudah NUMERIC(18,2). Butuh GO pemilik LANGSUNG.
DO $$
DECLARE v_n bigint; v_sum numeric;
BEGIN
    SELECT count(*), COALESCE(sum(difference), 0) INTO v_n, v_sum FROM reconciliation_sessions;
    ALTER TABLE reconciliation_sessions ALTER COLUMN difference TYPE NUMERIC(18,2) USING difference::numeric(18,2);
    IF (SELECT count(*) FROM reconciliation_sessions) <> v_n
       OR (SELECT COALESCE(sum(difference), 0) FROM reconciliation_sessions) <> v_sum THEN
        RAISE EXCEPTION 'V523: isi difference berubah saat konversi';
    END IF;
END $$;
