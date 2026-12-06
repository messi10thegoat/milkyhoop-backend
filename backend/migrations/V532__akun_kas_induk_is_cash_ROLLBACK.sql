-- jalankan manual: psql -1 -v ON_ERROR_STOP=1
UPDATE chart_of_accounts c SET is_cash = b.is_cash FROM coa_bak_v532 b WHERE c.id = b.id AND c.tenant_id = b.tenant_id;
DELETE FROM schema_migrations WHERE version = 'V532__akun_kas_induk_is_cash.sql';
