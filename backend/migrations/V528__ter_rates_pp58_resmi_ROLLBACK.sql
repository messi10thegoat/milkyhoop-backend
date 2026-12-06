-- Kembalikan tabel TER sebelum V528 (jalankan manual dalam SATU transaksi: psql -1).
DELETE FROM ter_rates WHERE effective_year = 2024;
INSERT INTO ter_rates SELECT * FROM ter_rates_bak_v528 WHERE effective_year = 2024;
DELETE FROM schema_migrations WHERE version = 'V528__ter_rates_pp58_resmi.sql';
