-- ROLLBACK V536. Menolak bila sudah ada penggajian THR/bonus (jenisnya akan hilang dan terbaca sebagai gaji reguler).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM payroll_runs WHERE run_type <> 'regular') THEN
        RAISE EXCEPTION 'ROLLBACK V536 ditolak: ada penggajian THR/bonus';
    END IF;
END $$;
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_runs_type;
ALTER TABLE payroll_runs DROP COLUMN IF EXISTS run_type;
