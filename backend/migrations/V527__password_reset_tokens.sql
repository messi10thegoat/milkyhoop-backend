-- V527 — token reset sandi (TIKET-keamanan-kode-kontrol-akun; GO pemilik LANGSUNG 5 Des 2026). Aditif: satu tabel baru, tanpa ubah data.
-- Hanya HASH token (sha256) yang disimpan; token asli hanya ada di tautan email. Sekali pakai (used_at), kedaluwarsa 30 mnt (diatur aplikasi).
-- Tabel auth sistem (seperti refresh_tokens): tanpa RLS tenant; hanya dibaca/ditulis rute /api/auth/forgot-password & /reset-password.
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     TEXT NOT NULL REFERENCES "User"("id") ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    ip_address  VARCHAR(45),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user ON password_reset_tokens (user_id, created_at DESC);
