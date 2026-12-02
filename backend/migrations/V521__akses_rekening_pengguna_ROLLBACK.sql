-- Pembalik V521. Menghapus daftar akses (pengguna kembali ke SEMUA rekening).
DROP TABLE IF EXISTS user_bank_account_access;
DELETE FROM schema_migrations WHERE version = 'V521__akses_rekening_pengguna.sql';
