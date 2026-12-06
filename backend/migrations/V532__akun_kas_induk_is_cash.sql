-- V532: akun bawaan 1-10100 Kas, 1-10200 Bank, 1-10300 Kas Kecil = akun kas (putusan pemilik LANGSUNG 6 Des, pilihan D).
-- Tanpa menyentuh jurnal. Efek: saldo ketiganya masuk kas & setara kas; mutasinya tak lagi muncul sebagai butir Arus Kas. Tanpa BEGIN/COMMIT (apply_mig).
CREATE TABLE coa_bak_v532 AS SELECT id, tenant_id, account_code, is_cash FROM chart_of_accounts
WHERE account_type = 'ASSET' AND COALESCE(is_header, false) = false AND is_cash IS DISTINCT FROM true
  AND (account_code, lower(btrim(name))) IN (('1-10100', 'kas'), ('1-10200', 'bank'), ('1-10300', 'kas kecil'));
UPDATE chart_of_accounts c SET is_cash = true FROM coa_bak_v532 b WHERE c.id = b.id AND c.tenant_id = b.tenant_id;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM chart_of_accounts WHERE account_type = 'ASSET' AND COALESCE(is_header, false) = false AND is_cash IS DISTINCT FROM true
  AND (account_code, lower(btrim(name))) IN (('1-10100', 'kas'), ('1-10200', 'bank'), ('1-10300', 'kas kecil'))) THEN RAISE EXCEPTION 'V532: masih ada akun bawaan belum ditandai'; END IF;
END $$;
