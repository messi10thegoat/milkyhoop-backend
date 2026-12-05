-- V530: riwayat obrolan MilkyBook PERMANEN (setara ChatGPT/Claude). GO migrasi pemilik LANGSUNG 5 Des 2026 ±21:4x (sesi MILKYBOOK).
-- Akar: sesi agen hanya di Redis (TTL 6 jam, tanpa volume) -> riwayat hilang. SATU tabel baru KOSONG; nol baris lama berubah; nol jurnal/uang.
-- Redis tetap untuk sesi aktif (kunci giliran, antrean, berhenti); tabel ini = salinan tulis-tembus + sumber daftar Riwayat.
-- RETENSI (syarat MASTER): disimpan sampai dihapus pemilik akun/tenant (pola ChatGPT/Claude); 'Arsipkan' menyembunyikan dari Riwayat, tak menghapus.
--   Penghapusan tenant = baris tenant ini ikut dihapus (DELETE ... WHERE tenant_id). Tak berisi angka buku (angka tetap dari jurnal/server).
--   Umur Redis TIDAK diubah (tetap 6 jam): sesi kedaluwarsa dipulihkan dari tabel ini saat dibuka -> tanpa beban memori Redis tambahan.
-- Ruang = tenant x pengguna (sesi orang lain = tak ditemukan). Pembalik: V530__milkybook_percakapan_ROLLBACK.sql (gagal keras bila berisi).

CREATE TABLE milkybook_percakapan (
  tenant_id text NOT NULL,
  user_id text NOT NULL,
  sesi_id text NOT NULL,
  judul text,
  diarsip boolean NOT NULL DEFAULT false,
  isi jsonb NOT NULL,
  dibuat timestamptz NOT NULL DEFAULT now(),
  diubah timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, user_id, sesi_id)
);
CREATE INDEX ix_mbpc_daftar ON milkybook_percakapan (tenant_id, user_id, diarsip, diubah DESC);
ALTER TABLE milkybook_percakapan ENABLE ROW LEVEL SECURITY;
ALTER TABLE milkybook_percakapan FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_milkybook_percakapan ON milkybook_percakapan USING (tenant_id = current_setting('app.tenant_id', true));
