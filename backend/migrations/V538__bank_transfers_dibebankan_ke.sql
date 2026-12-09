-- V538: kolom "Dibebankan ke" pada transfer (pengirim | tujuan). BELUM DITERAPKAN — menunggu window MASTER (GO pemilik 9 Des, putusan butir 2).
-- Aditif, NULL = transfer lama (perilaku lama = pengirim). Dipakai di balik flag gelap kasbank_biaya_transfer_v1. Tidak mengubah jurnal/saldo lama.
ALTER TABLE bank_transfers ADD COLUMN IF NOT EXISTS dibebankan_ke TEXT;
ALTER TABLE bank_transfers DROP CONSTRAINT IF EXISTS chk_bank_transfers_dibebankan_ke;
ALTER TABLE bank_transfers ADD CONSTRAINT chk_bank_transfers_dibebankan_ke CHECK (dibebankan_ke IS NULL OR dibebankan_ke IN ('pengirim', 'tujuan'));
