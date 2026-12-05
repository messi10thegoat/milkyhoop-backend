-- Rollback V527: tabel baru tanpa ketergantungan; aman dihapus (token reset yang belum dipakai ikut hilang = pengguna minta ulang).
DROP TABLE IF EXISTS password_reset_tokens;
