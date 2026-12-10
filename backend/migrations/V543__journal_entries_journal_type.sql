-- V543: tipe jurnal manual (PONTE-013) — kolom ADITIF journal_entries.journal_type ('manual' | 'adjustment'). GO pemilik LANGSUNG 10 Des 2026 (via MASTER, kejadian.log:17326).
-- source_type TETAP 'MANUAL' (BUKAN 'ADJUSTMENT': tipe itu melewati pagar periode CLOSED di trigger prevent_closed_period_journal dan melewati pagar K2/edit yang khusus 'MANUAL').
-- Hanya label/filter/tampilan: tak mengubah angka, jurnal baris, periode, atau aturan posting. Baris lama = 'manual' (DEFAULT). Metadata-only di PG>=11 (DEFAULT konstan, tanpa rewrite tabel).
ALTER TABLE journal_entries ADD COLUMN IF NOT EXISTS journal_type VARCHAR(20) NOT NULL DEFAULT 'manual';
ALTER TABLE journal_entries DROP CONSTRAINT IF EXISTS chk_journal_entries_journal_type;
ALTER TABLE journal_entries ADD CONSTRAINT chk_journal_entries_journal_type CHECK (journal_type IN ('manual', 'adjustment'));
