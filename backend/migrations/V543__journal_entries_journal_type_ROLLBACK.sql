-- V543 ROLLBACK: hapus kolom journal_type. Menolak bila ada jurnal 'adjustment' (labelnya akan hilang diam-diam) — ubah dulu ke 'manual' secara sadar bila memang ingin.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM journal_entries WHERE journal_type <> 'manual') THEN
    RAISE EXCEPTION 'V543 rollback ditolak: ada jurnal bertipe adjustment';
  END IF;
END $$;
ALTER TABLE journal_entries DROP CONSTRAINT IF EXISTS chk_journal_entries_journal_type;
ALTER TABLE journal_entries DROP COLUMN IF EXISTS journal_type;

-- ============================================================================
-- ROLLBACK DARURAT (hanya bila DIPUTUSKAN sadar; label 'adjustment' HILANG, jurnal/angka tak berubah). Jalankan MANUAL, satu blok, di luar ROLLBACK biasa di atas:
--   BEGIN;
--   UPDATE journal_entries SET journal_type = 'manual' WHERE journal_type <> 'manual';
--   ALTER TABLE journal_entries DROP CONSTRAINT IF EXISTS chk_journal_entries_journal_type;
--   ALTER TABLE journal_entries DROP COLUMN IF EXISTS journal_type;
--   COMMIT;
-- Catatan: UPDATE hanya menyentuh kolom label; trigger jurnal (periode/immutability) bisa menolak UPDATE pada jurnal POSTED -> bila ditolak, lanjutkan tanpa UPDATE:
--   DROP COLUMN langsung (label ikut hilang) — keduanya tak mengubah total debit/kredit.
-- ============================================================================
