-- V541 (BE4, A10/B1 Kelas B, 10 Des 2026) -- BERKAS UNTUK MASTER/PEMILIK, BELUM DITERAPKAN. Aditif:
--  (1) employee_advance_movements.movement_type boleh 'repayment' (kasbon dikembalikan) dan 'writeoff' (hapus buku);
--  (2) journal_source_types: EMPLOYEE_ADVANCE_REPAY, EMPLOYEE_ADVANCE_WRITEOFF (FK fk_je_source_type; preseden V184);
-- Tanpa data berubah. Fitur di balik flag gelap kasbon_kembali_v1 (tak ada baris tenant_features = mati).
ALTER TABLE employee_advance_movements DROP CONSTRAINT IF EXISTS employee_advance_movements_movement_type_check;
ALTER TABLE employee_advance_movements ADD CONSTRAINT employee_advance_movements_movement_type_check
    CHECK (movement_type IN ('grant','deduction','reversal','repayment','writeoff'));
INSERT INTO journal_source_types (source_type, description, is_active) VALUES
  ('EMPLOYEE_ADVANCE_REPAY',    'Pengembalian kasbon karyawan (Kas/Bank / Piutang Karyawan)', true),
  ('EMPLOYEE_ADVANCE_WRITEOFF', 'Hapus buku sisa kasbon karyawan (Beban / Piutang Karyawan)', true)
ON CONFLICT (source_type) DO NOTHING;
