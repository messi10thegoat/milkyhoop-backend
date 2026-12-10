-- V543 ROLLBACK: hapus kolom journal_type. Menolak bila ada jurnal 'adjustment' (labelnya akan hilang diam-diam) — ubah dulu ke 'manual' secara sadar bila memang ingin.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM journal_entries WHERE journal_type <> 'manual') THEN
    RAISE EXCEPTION 'V543 rollback ditolak: ada jurnal bertipe adjustment';
  END IF;
END $$;
ALTER TABLE journal_entries DROP CONSTRAINT IF EXISTS chk_journal_entries_journal_type;
ALTER TABLE journal_entries DROP COLUMN IF EXISTS journal_type;
