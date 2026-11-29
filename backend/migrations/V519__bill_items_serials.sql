-- V519 (DRAF 29 Nov 2026, BACKEND 3; BUG-449 temuan TESTER; ikut Accurate): nomor seri di baris Faktur Pembelian yang memasukkan stok langsung
-- (tanpa GRN). Pola V513/V514 (stock_adjustment_items/credit_note_items.serials): disimpan di baris draf, dinilai pintu kartu stok
-- (serial_gerak) saat posting. ADITIF, 0 data, tanpa backfill; NULL = barang tanpa seri (perilaku lama). Tidak mengubah jurnal/HPP/AP.
-- Pembalik: V519__bill_items_serials_ROLLBACK.sql. Tanpa BEGIN/COMMIT.
ALTER TABLE bill_items ADD COLUMN IF NOT EXISTS serials TEXT[];
COMMENT ON COLUMN bill_items.serials IS 'BUG-449: nomor seri barang track_serial (jumlah = qty satuan dasar); dinilai saat posting (flag serial_v1).';
