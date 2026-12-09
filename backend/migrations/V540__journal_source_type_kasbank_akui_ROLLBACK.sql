-- ROLLBACK V540: menolak bila sudah ada jurnal KASBANK_AKUI (FK RESTRICT akan menolak juga; pesan jelas di sini).
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM journal_entries WHERE source_type = 'KASBANK_AKUI') THEN
    RAISE EXCEPTION 'ada jurnal KASBANK_AKUI; rollback V540 ditolak (balik dulu lewat pembalik, atau biarkan baris lookup)';
  END IF;
  DELETE FROM journal_source_types WHERE source_type = 'KASBANK_AKUI';
END $$;
