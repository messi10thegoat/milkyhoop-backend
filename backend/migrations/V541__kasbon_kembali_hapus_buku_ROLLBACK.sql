-- ROLLBACK V541: MENOLAK bila sudah ada gerakan repayment/writeoff atau jurnal bersumber keduanya (jurnal tak pernah dihapus; pakai pembalik).
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM employee_advance_movements WHERE movement_type IN ('repayment','writeoff'))
     OR EXISTS (SELECT 1 FROM journal_entries WHERE source_type IN ('EMPLOYEE_ADVANCE_REPAY','EMPLOYEE_ADVANCE_WRITEOFF')) THEN
    RAISE EXCEPTION 'V541 rollback ditolak: sudah ada pengembalian/hapus-buku kasbon';
  END IF;
END $$;
DELETE FROM journal_source_types WHERE source_type IN ('EMPLOYEE_ADVANCE_REPAY','EMPLOYEE_ADVANCE_WRITEOFF');
ALTER TABLE employee_advance_movements DROP CONSTRAINT IF EXISTS employee_advance_movements_movement_type_check;
ALTER TABLE employee_advance_movements ADD CONSTRAINT employee_advance_movements_movement_type_check
    CHECK (movement_type IN ('grant','deduction','reversal'));
