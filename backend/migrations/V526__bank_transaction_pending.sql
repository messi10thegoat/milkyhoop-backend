-- V526: Kas&Bank C6b (Uang Masuk/Keluar TERTAHAN persetujuan; pola Accurate persetujuan bertingkat per nilai / QBO-SAP workflow).
-- GO migrasi pemilik LANGSUNG 4 Des 2026 (di sesi BE2: "C6 persetujuan"). SATU tabel baru KOSONG: bank_transaction_pending = permintaan Uang Masuk/Keluar
-- yang melewati ambang workflow persetujuan, disimpan sebagai payload (belum ada bank_transactions / jurnal sampai disetujui lalu diposting).
-- Nol baris lama berubah; nol jurnal oleh migrasi. Kode dirilis LEBIH DULU di balik flag gelap kasbank_persetujuan_v1 (flag mati atau tak ada workflow
-- yang memuat nilai = tabel tak dikueri). Dijalankan apply_mig.sh (satu transaksi, backup). Pembalik: V526__bank_transaction_pending_ROLLBACK.sql (gagal keras bila berisi).

CREATE TABLE bank_transaction_pending (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  nomor text NOT NULL,
  bank_account_id uuid NOT NULL REFERENCES bank_accounts(id),
  direction text NOT NULL CHECK (direction IN ('in','out')),
  transaction_date date NOT NULL,
  amount numeric(18,2) NOT NULL CHECK (amount > 0),
  payload jsonb NOT NULL,
  status text NOT NULL DEFAULT 'menunggu' CHECK (status IN ('menunggu','diposting','dibuang')),
  bank_transaction_id uuid REFERENCES bank_transactions(id),
  created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  posted_at timestamptz,
  dibuang_at timestamptz,
  UNIQUE (tenant_id, nomor)
);
CREATE INDEX ix_btp_tenant_status ON bank_transaction_pending (tenant_id, status, created_at DESC);
CREATE INDEX ix_btp_rekening ON bank_transaction_pending (tenant_id, bank_account_id);
ALTER TABLE bank_transaction_pending ENABLE ROW LEVEL SECURITY;
ALTER TABLE bank_transaction_pending FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_bank_transaction_pending ON bank_transaction_pending USING (tenant_id = current_setting('app.tenant_id', true));
