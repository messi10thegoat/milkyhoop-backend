-- ROLLBACK V522. Menolak bila sudah ada penerimaan bermetode giro atau baris jurnal di akun giro V522 (fakta buku).
-- Hapus HANYA yang ditulis V522 (peran notes 'V522%', akun 1-10480/2-10160 bernama giro tanpa peran lain, baris semai, nilai CHECK giro).
-- CHECK role_key dibiarkan (nilai tambahan tak berbahaya; pola ROLLBACK V479).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM receive_payments WHERE payment_method = 'giro')
       OR EXISTS (SELECT 1 FROM journal_lines jl JOIN chart_of_accounts c ON c.id = jl.account_id
                  WHERE (c.account_code = '1-10480' AND c.name = 'Giro Diterima') OR (c.account_code = '2-10160' AND c.name = 'Giro Diberikan')) THEN
        RAISE EXCEPTION 'ROLLBACK V522 ditolak: sudah ada penerimaan giro / baris jurnal di akun giro';
    END IF;
END $$;

-- akun giro yang dibuat MALAS (pastikan_akun_giro, deskripsi 'V522%') + perannya; akun tanpa baris jurnal saja (dicek di atas)
CREATE TEMP TABLE v522_akun AS SELECT a.account_id FROM account_roles a WHERE a.role_key IN ('CHEQUE_RECEIVABLE', 'CHEQUE_PAYABLE') AND a.notes LIKE 'V522%';
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM journal_lines jl JOIN v522_akun v ON v.account_id = jl.account_id) THEN
        RAISE EXCEPTION 'ROLLBACK V522 ditolak: akun giro malas sudah berjurnal';
    END IF;
END $$;
DELETE FROM account_roles WHERE role_key IN ('CHEQUE_RECEIVABLE', 'CHEQUE_PAYABLE') AND notes LIKE 'V522%';
DELETE FROM chart_of_accounts c USING v522_akun v WHERE c.id = v.account_id AND c.description LIKE 'V522%'
  AND NOT EXISTS (SELECT 1 FROM account_roles a WHERE a.account_id = c.id);
DROP TABLE v522_akun;
DROP FUNCTION IF EXISTS pastikan_akun_giro(text, text);

ALTER TABLE receive_payments DROP CONSTRAINT IF EXISTS chk_rcv_payment_method;
ALTER TABLE receive_payments ADD CONSTRAINT chk_rcv_payment_method
  CHECK (payment_method::text = ANY (ARRAY['cash', 'bank_transfer', 'e_wallet']));

DO $$
DECLARE v_def text; v_baru text;
BEGIN
    v_def := pg_get_functiondef('seed_default_coa(text)'::regprocedure);
    IF v_def LIKE '%''1-10480'', ''Giro Diterima''%' THEN
        v_baru := replace(v_def, E'\n        (p_tenant_id, ''1-10480'', ''Giro Diterima'', ''ASSET'', ''DEBIT'', ''1-10000'', 2, false),', '');
        v_baru := replace(v_baru, E'\n        (p_tenant_id, ''2-10160'', ''Giro Diberikan'', ''LIABILITY'', ''CREDIT'', ''2-10000'', 2, false),', '');
        IF v_baru LIKE '%1-10480%' OR v_baru LIKE '%2-10160%' THEN RAISE EXCEPTION 'ROLLBACK V522: baris giro tak terhapus dari seed_default_coa'; END IF;
        v_baru := replace(v_baru, 'v_count := v_count + 21;', 'v_count := v_count + 20;');
        v_baru := replace(v_baru, 'v_count := v_count + 18;', 'v_count := v_count + 17;');
        EXECUTE v_baru;
    END IF;
    v_def := pg_get_functiondef('seed_default_account_roles(text)'::regprocedure);
    IF v_def LIKE '%V522 Giro%' THEN
        v_baru := replace(v_def, E'\n            (''CHEQUE_RECEIVABLE'',          ''1-10480'', false, ''V522 Giro Diterima (giro mundur pelanggan, belum cair).''),', '');
        v_baru := replace(v_baru, E'\n            (''CHEQUE_PAYABLE'',             ''2-10160'', false, ''V522 Giro Diberikan (giro mundur ke pemasok, belum cair).''),', '');
        IF v_baru LIKE '%V522 Giro%' THEN RAISE EXCEPTION 'ROLLBACK V522: baris peran giro tak terhapus'; END IF;
        EXECUTE v_baru;
    END IF;
END $$;
