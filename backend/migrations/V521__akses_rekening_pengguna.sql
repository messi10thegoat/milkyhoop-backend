-- V521: AKSES REKENING per pengguna (B5 Kas & Bank, ikut Accurate; GO pemilik LANGSUNG 2 Des 2026 ±20:2x di sesi BACKEND 3). Pola V516 (akses gudang).
-- ADITIF, 0 data, tanpa backfill: pengguna TANPA baris = SEMUA rekening (perilaku lama utuh). OWNER/ADMIN selalu semua (penentu
-- services/akses_rekening). Pembatasan hanya berlaku bila flag gelap akses_rekening_v1 NYALA di tenant.
-- Pembalik: V521__akses_rekening_pengguna_ROLLBACK.sql. Tanpa BEGIN/COMMIT (apply_mig).
CREATE TABLE user_bank_account_access (
    tenant_id       TEXT NOT NULL,
    user_id         UUID NOT NULL,
    bank_account_id UUID NOT NULL REFERENCES bank_accounts(id) ON DELETE CASCADE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by      UUID,
    PRIMARY KEY (tenant_id, user_id, bank_account_id)
);
CREATE INDEX idx_ubaa_tenant_rekening ON user_bank_account_access (tenant_id, bank_account_id);
ALTER TABLE user_bank_account_access ENABLE ROW LEVEL SECURITY;
CREATE POLICY rls_user_bank_account_access ON user_bank_account_access FOR ALL USING (tenant_id = current_setting('app.tenant_id', true));
