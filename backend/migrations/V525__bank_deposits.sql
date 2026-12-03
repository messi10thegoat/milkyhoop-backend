-- V525: Kas&Bank C4 (Dana Belum Disetor + Setoran Bank; pola QBO Undeposited Funds / Accurate akun penampung). Pemilik GO LANGSUNG 4 Des 2026 (di sesi BE2).
-- DUA tabel baru KOSONG: bank_deposit_batches (satu setoran = satu Uang Masuk multi-baris) + bank_deposit_items (penerimaan yang disetor).
-- Nol baris lama berubah; nol jurnal oleh migrasi. Kode dirilis LEBIH DULU di balik flag gelap kasbank_setor_v1 (flag mati = tabel tak dikueri;
-- nyala tanpa tabel = galat berkode 503). Dijalankan apply_mig.sh (satu transaksi, backup). Pembalik: V525__bank_deposits_ROLLBACK.sql (gagal keras bila berisi).

CREATE TABLE bank_deposit_batches (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  nomor text NOT NULL,
  bank_account_id uuid NOT NULL REFERENCES bank_accounts(id),
  clearing_account_id uuid NOT NULL,
  deposit_date date NOT NULL,
  total numeric(18,2) NOT NULL CHECK (total > 0),
  memo text,
  status text NOT NULL DEFAULT 'posted' CHECK (status IN ('posted','void')),
  bank_transaction_id uuid NOT NULL REFERENCES bank_transactions(id),
  created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  voided_at timestamptz,
  void_reason text,
  UNIQUE (tenant_id, nomor)
);
CREATE INDEX ix_bdb_tenant_tgl ON bank_deposit_batches (tenant_id, deposit_date DESC);
CREATE TABLE bank_deposit_items (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  batch_id uuid NOT NULL REFERENCES bank_deposit_batches(id),
  journal_line_id uuid NOT NULL REFERENCES journal_lines(id),
  amount numeric(18,2) NOT NULL CHECK (amount > 0),
  source_type text,
  source_id text,
  memo text,
  aktif boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_bdi_line_aktif ON bank_deposit_items (journal_line_id) WHERE aktif;
CREATE INDEX ix_bdi_batch ON bank_deposit_items (tenant_id, batch_id);
ALTER TABLE bank_deposit_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE bank_deposit_batches FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_bank_deposit_batches ON bank_deposit_batches USING (tenant_id = current_setting('app.tenant_id', true));
ALTER TABLE bank_deposit_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE bank_deposit_items FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_bank_deposit_items ON bank_deposit_items USING (tenant_id = current_setting('app.tenant_id', true));
