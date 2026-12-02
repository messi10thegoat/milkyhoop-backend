-- V520: Kas&Bank C1 (Uang Masuk/Keluar multi-baris akun + pajak; pola Accurate "Penerimaan/Pembayaran Lain"). DRAF -- BELUM DITERAPKAN; menunggu GO pemilik langsung.
-- Tambah SATU tabel baru KOSONG: bank_transaction_lines (baris akun lawan per bank_transactions; pajak per baris disimpan di baris: tax_code_id + tax_amount, akun pajak = tax_codes.coa_id).
-- Nol baris lama berubah; nol jurnal oleh migrasi; flag gelap kasbank_multibaris_v1 (tanpa flag ATAU tanpa tabel ini, kontrak B8 lama satu contra_account_id jalan persis seperti sekarang).
-- Dijalankan apply_mig.sh (satu transaksi). Pembalik: V520__bank_transaction_lines_ROLLBACK.sql (gagal keras bila sudah dipakai).

CREATE TABLE bank_transaction_lines (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  bank_transaction_id uuid NOT NULL REFERENCES bank_transactions(id),
  urut int NOT NULL CHECK (urut >= 1),
  account_id uuid NOT NULL,
  amount numeric(18,2) NOT NULL CHECK (amount > 0),
  memo text,
  tax_code_id uuid REFERENCES tax_codes(id),
  tax_amount numeric(18,2) NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (bank_transaction_id, urut)
);
CREATE INDEX ix_btl_tenant_bt ON bank_transaction_lines (tenant_id, bank_transaction_id);
ALTER TABLE bank_transaction_lines ENABLE ROW LEVEL SECURITY;
ALTER TABLE bank_transaction_lines FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_bank_transaction_lines ON bank_transaction_lines USING (tenant_id = current_setting('app.tenant_id', true));
