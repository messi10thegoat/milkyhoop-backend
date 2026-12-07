\set ON_ERROR_STOP on
BEGIN;
-- V535: MilkyBook MB-U7 — antrean dokumen latar (unggah banyak nota → satu pekerjaan per dokumen → kartu siap ditinjau).
-- GO migrasi pemilik LANGSUNG 7 Des 2026 17:49 WIB (sesi MILKYBOOK, "Oke"). Putusan MASTER: tabel sendiri (job ≠ obrolan; retry/idempoten/kunci per tenant).
-- SATU tabel baru KOSONG; nol baris lama berubah; nol jurnal/uang. Draf faktur tetap HANYA lewat Tinjau + Setuju (⌘↵) seperti sekarang.
-- Kode di balik flag gelap milkybook_antrean_v1 (flag mati = tabel tak dikueri, pekerja melewati tenant). Pekerja = mbpekerja (putusan 1 Des), batas paralel per tenant.
-- Nomor V535: V534 dipakai BE2 (PPN Biaya per baris) — koordinasi MASTER 7 Des.
-- Pembalik: V535__milkybook_antrean_ROLLBACK.sql (gagal keras bila berisi).

CREATE TABLE milkybook_antrean (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL,
  user_id text NOT NULL,
  sesi_id text NOT NULL,                       -- percakapan tempat kartu muncul (milkybook_percakapan.sesi_id)
  berkas jsonb NOT NULL,                       -- {nama, mime, ukuran, kunci_simpan} — isi berkas di penyimpanan, bukan di sini
  status text NOT NULL DEFAULT 'antre' CHECK (status IN ('antre','proses','menunggu','siap','gagal','ditinjau')),
  percobaan int NOT NULL DEFAULT 0,
  galat text,                                  -- pesan server untuk kartu 'gagal' (tanpa jejak teknis)
  kartu_id text,                               -- kartu Tinjau hasil (status siap/ditinjau)
  kunci_idempoten text NOT NULL,               -- sha256 isi berkas + sesi: unggah ulang = baris sama
  dibuat timestamptz NOT NULL DEFAULT now(),
  mulai_at timestamptz,
  sewa_sampai timestamptz,                     -- lease: 'proses' lewat sewa_sampai → 'menunggu' (token hanya di memori; lanjut saat pengguna kembali aktif, MASTER A+C)
  selesai_at timestamptz,
  UNIQUE (tenant_id, kunci_idempoten)
);
CREATE INDEX ix_mba_ambil ON milkybook_antrean (status, dibuat) WHERE status = 'antre';
CREATE INDEX ix_mba_sewa ON milkybook_antrean (sewa_sampai) WHERE status = 'proses';
CREATE INDEX ix_mba_tinjau ON milkybook_antrean (tenant_id, user_id, status, dibuat);
ALTER TABLE milkybook_antrean ENABLE ROW LEVEL SECURITY;
ALTER TABLE milkybook_antrean FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_milkybook_antrean ON milkybook_antrean USING (tenant_id = current_setting('app.tenant_id', true));
SELECT set_config('app.tenant_id','kaos-biru-konveksi',true);
-- tambah 2 + ulang (idempoten)
INSERT INTO milkybook_antrean (tenant_id,user_id,sesi_id,berkas,kunci_idempoten) VALUES ('kaos-biru-konveksi','u1','s1','{"nama":"a.pdf"}','k1'),('kaos-biru-konveksi','u1','s2','{"nama":"b.pdf"}','k2');
INSERT INTO milkybook_antrean (tenant_id,user_id,sesi_id,berkas,kunci_idempoten) VALUES ('kaos-biru-konveksi','u1','s9','{"nama":"a.pdf"}','k1') ON CONFLICT (tenant_id,kunci_idempoten) DO NOTHING RETURNING id;
SELECT count(*) AS baris_sesudah_ulang FROM milkybook_antrean;
-- klaim pertama
UPDATE milkybook_antrean SET status='proses', percobaan=percobaan+1, mulai_at=now(), sewa_sampai=now()+make_interval(secs=>180) WHERE id=(SELECT id FROM milkybook_antrean WHERE tenant_id='kaos-biru-konveksi' AND user_id='u1' AND status IN ('antre','menunggu') AND (NULL::uuid IS NULL) ORDER BY dibuat LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING kunci_idempoten, status, percobaan;
SELECT EXISTS(SELECT 1 FROM milkybook_antrean WHERE tenant_id='kaos-biru-konveksi' AND status='proses' AND sewa_sampai>now()) AS paralel_terkunci;
-- simulasi restart: sewa habis
UPDATE milkybook_antrean SET sewa_sampai=now()-interval '1 second' WHERE status='proses';
UPDATE milkybook_antrean SET status='menunggu', sewa_sampai=NULL WHERE tenant_id='kaos-biru-konveksi' AND status='proses' AND sewa_sampai<=now() RETURNING kunci_idempoten, status, percobaan;
-- selesai siap + ditinjau
UPDATE milkybook_antrean SET status='proses', percobaan=percobaan+1, sewa_sampai=now()+make_interval(secs=>180) WHERE kunci_idempoten='k1';
UPDATE milkybook_antrean SET status='siap', kartu_id='kartu-x', selesai_at=now(), sewa_sampai=NULL WHERE kunci_idempoten='k1' AND status='proses' RETURNING status, percobaan;
UPDATE milkybook_antrean SET status='ditinjau' WHERE tenant_id='kaos-biru-konveksi' AND kartu_id='kartu-x' AND status='siap' RETURNING status;
ROLLBACK;
