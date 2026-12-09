-- V539: Biaya Berulang (B4 Kelas B Biaya&Gaji, GO pemilik via MASTER 9 Des 2026; pola V524 Transaksi Berulang K&B / Accurate Recurring Transaction).
-- SATU tabel baru KOSONG: recurring_expense_templates (jadwal + rujukan ke SATU Biaya sumber). Nol baris lama berubah; nol jurnal oleh migrasi.
-- Kode dirilis di balik flag gelap biaya_berulang_v1 (mati = tabel tak dikueri; nyala tanpa tabel = galat berkode 503). Pembalik: V539__..._ROLLBACK.sql.
CREATE TABLE recurring_expense_templates (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  nama varchar(100) NOT NULL,
  source_expense_id uuid NOT NULL REFERENCES expenses(id),
  frequency varchar(20) NOT NULL CHECK (frequency IN ('daily','weekly','monthly','quarterly','yearly')),
  interval_count int NOT NULL DEFAULT 1 CHECK (interval_count >= 1),
  start_date date NOT NULL,
  end_date date,
  next_date date NOT NULL,
  last_date date,
  last_expense_id uuid REFERENCES expenses(id),
  status varchar(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','ended')),
  jumlah_dibuat int NOT NULL DEFAULT 0,
  created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (end_date IS NULL OR end_date >= start_date)
);
CREATE INDEX ix_ret_tenant_status_next ON recurring_expense_templates (tenant_id, status, next_date);
ALTER TABLE recurring_expense_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE recurring_expense_templates FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_recurring_expense_templates ON recurring_expense_templates USING (tenant_id = current_setting('app.tenant_id', true));
