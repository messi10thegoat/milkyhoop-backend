-- V518 (DRAF 29 Nov 2026, BACKEND 3; PAKET-7-SETARA butir 7 + 4a; ikut Accurate). ADITIF, tanpa backfill, semua NULL/false = perilaku lama.
-- PARITAS-7a: Stok Opname "Penanggung jawab" (pengguna tenant) + "Dikerjakan oleh" (teks bebas, nama-nama petugas hitung).
-- PARITAS-7b/BUG-410: cakupan saringan yang dipakai saat buat (kategori/pemasok/merek) DISIMPAN agar dokumen & lembar hitung cetak menampilkannya.
-- 4a: penanda gudang barang rusak (setara Accurate "Gudang barang rusak"); hanya penanda, TIDAK mengubah stok/HPP/jurnal.
-- Pembalik: V518__opname_pj_cakupan_gudang_rusak_ROLLBACK.sql. Tanpa BEGIN/COMMIT.
ALTER TABLE stock_opnames ADD COLUMN IF NOT EXISTS penanggung_jawab_id UUID;
ALTER TABLE stock_opnames ADD COLUMN IF NOT EXISTS dikerjakan_oleh TEXT;
ALTER TABLE stock_opnames ADD COLUMN IF NOT EXISTS cakupan_saring JSONB;
ALTER TABLE warehouses ADD COLUMN IF NOT EXISTS is_damaged_goods BOOLEAN NOT NULL DEFAULT false;
COMMENT ON COLUMN stock_opnames.penanggung_jawab_id IS 'PARITAS-7a: pengguna penanggung jawab opname (NULL = belum diisi).';
COMMENT ON COLUMN stock_opnames.dikerjakan_oleh IS 'PARITAS-7a: nama petugas hitung (teks bebas).';
COMMENT ON COLUMN stock_opnames.cakupan_saring IS 'PARITAS-7b: {"category_ids":[],"vendor_ids":[],"merek":[]} saat buat; NULL = tanpa saringan.';
COMMENT ON COLUMN warehouses.is_damaged_goods IS '4a: gudang barang rusak (penanda saja).';
