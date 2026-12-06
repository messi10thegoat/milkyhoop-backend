-- V534: PPN Biaya per baris + harga termasuk pajak (flag gelap biaya_ppn_baris_v1; GO pemilik LANGSUNG 5 Des 2026 "PPN biaya PKP", MASTER 7 Des).
-- Aditif, semua DEFAULT = baris lama tak berubah. expense_items.amount tetap NETO (jalur jurnal lama tak berubah); pajak baris di kolom baru.
ALTER TABLE expense_items ADD COLUMN IF NOT EXISTS tax_id UUID;
ALTER TABLE expense_items ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(5,2) NOT NULL DEFAULT 0;
ALTER TABLE expense_items ADD COLUMN IF NOT EXISTS tax_amount BIGINT NOT NULL DEFAULT 0;
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS harga_termasuk_pajak BOOLEAN NOT NULL DEFAULT false;
