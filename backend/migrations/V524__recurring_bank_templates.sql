-- V524: Kas&Bank C5 (Transaksi Berulang; pola Accurate "Transaksi Berulang" / QBO Recurring tipe Reminder+Unscheduled). Pemilik GO LANGSUNG 4 Des 2026 (di sesi BE2).
-- SATU tabel baru KOSONG: recurring_bank_templates (templat Uang Masuk/Keluar + jadwal). Nol baris lama berubah; nol jurnal oleh migrasi.
-- Kode dirilis LEBIH DULU di balik flag gelap kasbank_berulang_v1 (flag mati = tabel tak dikueri; flag nyala tanpa tabel = galat berkode 503).
-- Dijalankan apply_mig.sh (satu transaksi, backup pg_dump). Pembalik: V524__recurring_bank_templates_ROLLBACK.sql (gagal keras bila sudah berisi).

CREATE TABLE recurring_bank_templates (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  nama varchar(100) NOT NULL,
  bank_account_id uuid NOT NULL REFERENCES bank_accounts(id),
  payload jsonb NOT NULL,
  frequency varchar(20) NOT NULL CHECK (frequency IN ('daily','weekly','monthly','quarterly','yearly')),
  interval_count int NOT NULL DEFAULT 1 CHECK (interval_count >= 1),
  start_date date NOT NULL,
  end_date date,
  next_date date NOT NULL,
  last_date date,
  last_bank_transaction_id uuid REFERENCES bank_transactions(id),
  status varchar(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','ended')),
  jumlah_dibuat int NOT NULL DEFAULT 0,
  created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (end_date IS NULL OR end_date >= start_date)
);
CREATE INDEX ix_rbt_tenant_status_next ON recurring_bank_templates (tenant_id, status, next_date);
ALTER TABLE recurring_bank_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE recurring_bank_templates FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_recurring_bank_templates ON recurring_bank_templates USING (tenant_id = current_setting('app.tenant_id', true));
