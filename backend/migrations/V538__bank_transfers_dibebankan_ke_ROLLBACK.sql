-- ROLLBACK V538. Menolak bila sudah ada transfer 'tujuan' (amount tersimpan = nilai NETO; menghapus kolom membuat transfer itu terbaca keliru sebagai pengirim).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM bank_transfers WHERE dibebankan_ke = 'tujuan') THEN
        RAISE EXCEPTION 'ROLLBACK V538 ditolak: ada transfer dibebankan ke tujuan';
    END IF;
END $$;
ALTER TABLE bank_transfers DROP CONSTRAINT IF EXISTS chk_bank_transfers_dibebankan_ke;
ALTER TABLE bank_transfers DROP COLUMN IF EXISTS dibebankan_ke;
