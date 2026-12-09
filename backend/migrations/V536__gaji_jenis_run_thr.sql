-- V536: jenis penggajian (reguler | THR | bonus). BELUM DITERAPKAN — menunggu GO pemilik (rancangan kelas B, butir B2).
-- Aditif: DEFAULT 'regular' = semua penggajian lama tak berubah. Dipakai di balik flag gelap gaji_thr_v1.
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS run_type TEXT NOT NULL DEFAULT 'regular';
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_runs_type;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_runs_type CHECK (run_type IN ('regular', 'thr', 'bonus'));
