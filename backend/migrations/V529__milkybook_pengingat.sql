-- V529: MilkyBook v5 tahap 3 — pengingat jatuh tempo faktur pembelian (dalam aplikasi).
-- GO migrasi pemilik LANGSUNG 5 Des 2026 ±19:2x (sesi MILKYBOOK). SATU tabel baru KOSONG; nol baris lama berubah; nol jurnal.
-- Kode di balik flag gelap milkybook_pengingat_v1 (flag mati = tabel tak dikueri, penjadwal melewati tenant). Kontrak §9 KONTRAK-MILKYBOOK-DRAF-v5.
-- Dijalankan apply_mig.sh. Pembalik: V529__milkybook_pengingat_ROLLBACK.sql (gagal keras bila berisi).

CREATE TABLE milkybook_pengingat (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  bill_id uuid NOT NULL REFERENCES bills(id) ON DELETE CASCADE,  -- hapus draf / Urungkan tetap jalan persis lama
  kapan timestamptz NOT NULL,
  status text NOT NULL DEFAULT 'menunggu' CHECK (status IN ('menunggu','tampil','lunas','batal')),
  dibuat_oleh uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  tampil_at timestamptz,
  dibaca_at timestamptz,
  UNIQUE (tenant_id, bill_id, kapan)
);
CREATE INDEX ix_mbp_jatuh ON milkybook_pengingat (tenant_id, status, kapan);
ALTER TABLE milkybook_pengingat ENABLE ROW LEVEL SECURITY;
ALTER TABLE milkybook_pengingat FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_milkybook_pengingat ON milkybook_pengingat USING (tenant_id = current_setting('app.tenant_id', true));
