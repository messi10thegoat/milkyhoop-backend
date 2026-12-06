-- ROLLBACK V533. Menolak bila akun Beban Angkut Pembelian buatan V533 sudah berjurnal, atau kode PPN-JASA-KIRIM-IN sudah dipakai baris tagihan.
-- Hapus HANYA yang ditulis V533 (peran notes 'V533%', akun deskripsi 'V533%' tanpa peran lain, kode pajak deskripsi 'V533%', fungsi).
-- CHECK role_key dibiarkan (nilai tambahan tak berbahaya; pola ROLLBACK V479/V522).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM journal_lines jl JOIN account_roles a ON a.account_id = jl.account_id
               WHERE a.role_key = 'FREIGHT_IN_PURCHASE' AND a.notes LIKE 'V533%') THEN
        RAISE EXCEPTION 'ROLLBACK V533 ditolak: akun jasa angkut sudah berjurnal';
    END IF;
    IF EXISTS (SELECT 1 FROM bill_items bi JOIN tax_codes t ON t.id = bi.tax_code_id
               WHERE t.code = 'PPN-JASA-KIRIM-IN' AND t.description LIKE 'V533%') THEN
        RAISE EXCEPTION 'ROLLBACK V533 ditolak: kode PPN-JASA-KIRIM-IN sudah dipakai tagihan';
    END IF;
END $$;
CREATE TEMP TABLE v533_akun AS SELECT a.account_id FROM account_roles a WHERE a.role_key = 'FREIGHT_IN_PURCHASE' AND a.notes LIKE 'V533%';
DELETE FROM account_roles WHERE role_key = 'FREIGHT_IN_PURCHASE' AND notes LIKE 'V533%';
UPDATE products SET purchase_account_id = NULL WHERE purchase_account_id IN (SELECT account_id FROM v533_akun);
DELETE FROM chart_of_accounts c USING v533_akun v WHERE c.id = v.account_id AND c.description LIKE 'V533%'
  AND NOT EXISTS (SELECT 1 FROM account_roles a WHERE a.account_id = c.id);
DROP TABLE v533_akun;
DELETE FROM tax_codes WHERE code = 'PPN-JASA-KIRIM-IN' AND description LIKE 'V533%';
DROP FUNCTION IF EXISTS pastikan_jasa_angkut(text);
