-- REVISI 3 Des (MASTER): SKEMA SAJA -- nol baris akun/peran tenant lama (grapgrap tak tersentuh); akun dibuat malas saat giro dipakai.
-- V522 (3 Des 2026, BACKEND 3; nomor diklaim di kejadian.log 2 Des): B1a GIRO. Putusan pemilik LANGSUNG di sesi BE3 2 Des ±20:2x
-- ("GO B1": migrasi peran akun giro + seed akun, jurnal ikut Accurate) + GO MASTER 3 Des (bertahap, giro = METODE BAYAR penerimaan).
-- Diukur 2 Des: kode lama cheques.py 1-10600 / 2-10500 di CoA semai = Persediaan / Uang Muka Pelanggan (bertabrakan) -> kode BARU.
-- Pola V479 (JALANKAN dengan psql -v ON_ERROR_STOP=1 -1 lewat apply_mig.sh; tanpa BEGIN/COMMIT di berkas):
--   1. CHECK account_roles.role_key += CHEQUE_RECEIVABLE, CHEQUE_PAYABLE;
--   2. (dihapus) akun per tenant -- dibuat malas oleh aplikasi, kode bebas berikutnya bila 1-10480 / 2-10160 terpakai;
--   3. semai tenant BARU: seed_default_coa (anchor 1-10450 / 2-10150, penghitung +1) + seed_default_account_roles (anchor PURCHASE_ROUNDING);
--   4. CHECK receive_payments.payment_method += 'giro' (B1a; bill_payments_v2 menyusul B1c);
--   5. penjaga akhir: akun LAIN tak berubah, peran LAIN tak berubah, jumlah jurnal SAMA, penerimaan lama tak berubah.
-- Nol jurnal, nol dokumen diubah. Pembalik: V522__akun_peran_giro_ROLLBACK.sql.

CREATE TEMP TABLE v522_sebelum AS
SELECT (SELECT md5(string_agg(tenant_id || ':' || id::text || ':' || account_code || ':' || name || ':' || account_type || ':'
                              || is_header::text, '|' ORDER BY tenant_id, account_code, id))
          FROM chart_of_accounts) AS coa_lain,
       (SELECT md5(string_agg(tenant_id || ':' || role_key || ':' || account_id::text || ':' || coalesce(notes, ''), '|'
                              ORDER BY tenant_id, role_key))
          FROM account_roles) AS peran_lain,
       (SELECT count(*) FROM journal_entries) AS n_jurnal,
       (SELECT md5(coalesce(string_agg(id::text || ':' || payment_method, '|' ORDER BY id), '')) FROM receive_payments) AS rp_lama;

-- 1. CHECK role_key
DO $$
DECLARE v_def text;
BEGIN
    SELECT pg_get_constraintdef(oid) INTO v_def FROM pg_constraint WHERE conname = 'account_roles_role_key_check';
    IF v_def IS NULL THEN RAISE EXCEPTION 'V522: account_roles_role_key_check tidak ditemukan'; END IF;
    IF v_def NOT LIKE '%ARRAY[%' THEN RAISE EXCEPTION 'V522: bentuk CHECK tak dikenal: %', left(v_def, 120); END IF;
    IF v_def NOT LIKE '%''CHEQUE_RECEIVABLE''%' THEN
        EXECUTE 'ALTER TABLE account_roles DROP CONSTRAINT account_roles_role_key_check';
        EXECUTE 'ALTER TABLE account_roles ADD CONSTRAINT account_roles_role_key_check '
                || replace(v_def, 'ARRAY[', 'ARRAY[''CHEQUE_RECEIVABLE''::text, ''CHEQUE_PAYABLE''::text, ');
    END IF;
    v_def := (SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'account_roles_role_key_check');
    IF v_def NOT LIKE '%''CHEQUE_RECEIVABLE''%' OR v_def NOT LIKE '%''CHEQUE_PAYABLE''%' OR v_def NOT LIKE '%''PURCHASE_ROUNDING''%'
       OR v_def NOT LIKE '%''AR_TRADE''%' THEN
        RAISE EXCEPTION 'V522: CHECK role_key tidak memuat nilai lama + baru';
    END IF;
END $$;

-- 2. (DIHAPUS atas arahan MASTER 3 Des) NOL akun/peran untuk tenant lama -- dibuat MALAS oleh services/giro_akun.pastikan_akun_giro
--    saat tenant pertama kali memakai giro (flag aksipage_giro_v1 nyala = putusan pemilik per tenant).

-- 2b. fungsi aktivasi MALAS (idempoten; satu-satunya pembuat akun giro tenant lama). Dipanggil MASTER sesudah menyalakan
--     aksipage_giro_v1 di tenant (SELECT pastikan_akun_giro('<tenant>', 'CHEQUE_RECEIVABLE')) DAN oleh aplikasi pada giro pertama.
--     Kode pilihan bila bebas, selain itu kode bebas berikutnya di rentang grup (tak pernah menimpa). Tanpa induk header -> NULL.
CREATE OR REPLACE FUNCTION pastikan_akun_giro(p_tenant_id text, p_peran text) RETURNS uuid
LANGUAGE plpgsql AS $fn$
DECLARE
    v_kode text; v_nama text; v_tipe text; v_saldo text; v_induk text; v_sejenis text; v_awal int; v_akhir int; v_pre text;
    v_ada uuid; v_level int; v_n int; v_id uuid;
BEGIN
    IF p_peran = 'CHEQUE_RECEIVABLE' THEN
        v_pre := '1'; v_awal := 10480; v_akhir := 10499; v_nama := 'Giro Diterima'; v_tipe := 'ASSET'; v_saldo := 'DEBIT';
        v_induk := '1-10000'; v_sejenis := '1-10450';
    ELSIF p_peran = 'CHEQUE_PAYABLE' THEN
        v_pre := '2'; v_awal := 10160; v_akhir := 10199; v_nama := 'Giro Diberikan'; v_tipe := 'LIABILITY'; v_saldo := 'CREDIT';
        v_induk := '2-10000'; v_sejenis := '2-10150';
    ELSE
        RAISE EXCEPTION 'pastikan_akun_giro: peran tak dikenal %', p_peran;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('GIRO_AKUN:' || p_tenant_id || ':' || p_peran));
    SELECT account_id INTO v_ada FROM account_roles WHERE tenant_id = p_tenant_id AND role_key = p_peran;
    IF v_ada IS NOT NULL THEN RETURN v_ada; END IF;
    SELECT level INTO v_level FROM chart_of_accounts WHERE tenant_id = p_tenant_id AND account_code = v_induk AND is_header;
    IF v_level IS NULL THEN RETURN NULL; END IF;
    FOR v_n IN v_awal..v_akhir LOOP
        v_kode := v_pre || '-' || v_n::text;
        EXIT WHEN NOT EXISTS (SELECT 1 FROM chart_of_accounts WHERE tenant_id = p_tenant_id AND account_code = v_kode);
        v_kode := NULL;
    END LOOP;
    IF v_kode IS NULL THEN RETURN NULL; END IF;
    INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance, parent_code, level, is_header,
                                   is_detail, is_system, is_cash, is_bank_account, cash_flow_category, psak_sub_category, category,
                                   is_active, description)
    SELECT p_tenant_id, v_kode, v_nama, v_tipe, v_saldo, v_induk, v_level + 1, false, COALESCE(s.is_detail, false), false, false,
           false, COALESCE(s.cash_flow_category, 'NONE'), s.psak_sub_category, s.category, true,
           'V522 ' || v_nama || ' (dibuat saat giro diaktifkan)'
    FROM (SELECT 1) x LEFT JOIN chart_of_accounts s ON s.tenant_id = p_tenant_id AND s.account_code = v_sejenis
    RETURNING id INTO v_id;
    INSERT INTO account_roles (tenant_id, role_key, account_id, is_interim, notes)
    VALUES (p_tenant_id, p_peran, v_id, false, 'V522 ' || v_nama || ' (giro mundur, belum cair).');
    RETURN v_id;
END $fn$;

-- 3. semai tenant BARU (anchor gagal-keras; lewati bila sudah ada)
DO $$
DECLARE v_def text; v_baru text;
BEGIN
    v_def := pg_get_functiondef('seed_default_coa(text)'::regprocedure);
    IF v_def NOT LIKE '%1-10480%' THEN
        v_baru := replace(v_def, E'(p_tenant_id, ''1-10450'', ''Piutang Karyawan (Kasbon)'', ''ASSET'', ''DEBIT'', ''1-10000'', 2, false),',
                          E'(p_tenant_id, ''1-10450'', ''Piutang Karyawan (Kasbon)'', ''ASSET'', ''DEBIT'', ''1-10000'', 2, false),\n'
                          '        (p_tenant_id, ''1-10480'', ''Giro Diterima'', ''ASSET'', ''DEBIT'', ''1-10000'', 2, false),');
        IF v_baru = v_def THEN RAISE EXCEPTION 'V522: anchor 1-10450 tak ditemukan di seed_default_coa'; END IF;
        IF (length(v_baru) - length(replace(v_baru, 'v_count := v_count + 20;', ''))) / length('v_count := v_count + 20;') <> 1 THEN
            RAISE EXCEPTION 'V522: penghitung blok 1-xxxx (v_count + 20) tak tunggal';
        END IF;
        v_baru := replace(v_baru, 'v_count := v_count + 20;', 'v_count := v_count + 21;');
        v_def := v_baru;
        v_baru := replace(v_def, E'(p_tenant_id, ''2-10150'', ''Barang Diterima Belum Ditagih'', ''LIABILITY'', ''CREDIT'', ''2-10000'', 2, false),',
                          E'(p_tenant_id, ''2-10150'', ''Barang Diterima Belum Ditagih'', ''LIABILITY'', ''CREDIT'', ''2-10000'', 2, false),\n'
                          '        (p_tenant_id, ''2-10160'', ''Giro Diberikan'', ''LIABILITY'', ''CREDIT'', ''2-10000'', 2, false),');
        IF v_baru = v_def THEN RAISE EXCEPTION 'V522: anchor 2-10150 tak ditemukan di seed_default_coa'; END IF;
        IF (length(v_baru) - length(replace(v_baru, 'v_count := v_count + 17;', ''))) / length('v_count := v_count + 17;') <> 1 THEN
            RAISE EXCEPTION 'V522: penghitung blok 2-xxxx (v_count + 17) tak tunggal';
        END IF;
        v_baru := replace(v_baru, 'v_count := v_count + 17;', 'v_count := v_count + 18;');
        EXECUTE v_baru;
    END IF;
    v_def := pg_get_functiondef('seed_default_account_roles(text)'::regprocedure);
    IF v_def NOT LIKE '%CHEQUE_RECEIVABLE%' THEN
        v_baru := replace(v_def, E'(''PURCHASE_ROUNDING'',          ''5-90100'', false, ''V479 Pembulatan total dokumen pembelian ke rupiah penuh.''),',
                          E'(''PURCHASE_ROUNDING'',          ''5-90100'', false, ''V479 Pembulatan total dokumen pembelian ke rupiah penuh.''),\n'
                          '            (''CHEQUE_RECEIVABLE'',          ''1-10480'', false, ''V522 Giro Diterima (giro mundur pelanggan, belum cair).''),\n'
                          '            (''CHEQUE_PAYABLE'',             ''2-10160'', false, ''V522 Giro Diberikan (giro mundur ke pemasok, belum cair).''),');
        IF v_baru = v_def THEN RAISE EXCEPTION 'V522: anchor PURCHASE_ROUNDING tak ditemukan di seed_default_account_roles'; END IF;
        EXECUTE v_baru;
    END IF;
    IF pg_get_functiondef('seed_default_coa(text)'::regprocedure) NOT LIKE '%''1-10480'', ''Giro Diterima''%'
       OR pg_get_functiondef('seed_default_coa(text)'::regprocedure) NOT LIKE '%''2-10160'', ''Giro Diberikan''%'
       OR pg_get_functiondef('seed_default_coa(text)'::regprocedure) NOT LIKE '%v_count := v_count + 21;%'
       OR pg_get_functiondef('seed_default_coa(text)'::regprocedure) NOT LIKE '%v_count := v_count + 18;%'
       OR pg_get_functiondef('seed_default_coa(text)'::regprocedure) NOT LIKE '%''1-10450'', ''Piutang Karyawan (Kasbon)''%'
       OR pg_get_functiondef('seed_default_account_roles(text)'::regprocedure) NOT LIKE '%(''CHEQUE_RECEIVABLE'',          ''1-10480''%'
       OR pg_get_functiondef('seed_default_account_roles(text)'::regprocedure) NOT LIKE '%(''CHEQUE_PAYABLE'',             ''2-10160''%'
       OR pg_get_functiondef('seed_default_account_roles(text)'::regprocedure) NOT LIKE '%(''PURCHASE_ROUNDING'',%' THEN
        RAISE EXCEPTION 'V522: fungsi semai tidak memuat baris lama + baru';
    END IF;
END $$;

-- 4. metode bayar penerimaan += giro
ALTER TABLE receive_payments DROP CONSTRAINT IF EXISTS chk_rcv_payment_method;
ALTER TABLE receive_payments ADD CONSTRAINT chk_rcv_payment_method
  CHECK (payment_method::text = ANY (ARRAY['cash', 'bank_transfer', 'e_wallet', 'giro']));

-- 5. penjaga akhir
DO $$
DECLARE n int; s record;
BEGIN
    SELECT * INTO s FROM v522_sebelum;
    -- skema saja: md5 SELURUH akun + SELURUH peran sebelum = sesudah (nol baris tenant ditulis; aman diulang sesudah aktivasi)
    IF s.coa_lain IS DISTINCT FROM (SELECT md5(string_agg(tenant_id || ':' || id::text || ':' || account_code || ':' || name || ':'
                                                          || account_type || ':' || is_header::text, '|' ORDER BY tenant_id, account_code, id))
                                      FROM chart_of_accounts) THEN
        RAISE EXCEPTION 'V522: chart_of_accounts BERUBAH (migrasi skema-saja)';
    END IF;
    IF s.peran_lain IS DISTINCT FROM (SELECT md5(string_agg(tenant_id || ':' || role_key || ':' || account_id::text || ':'
                                                            || coalesce(notes, ''), '|' ORDER BY tenant_id, role_key))
                                        FROM account_roles) THEN
        RAISE EXCEPTION 'V522: account_roles BERUBAH (migrasi skema-saja)';
    END IF;
    IF (SELECT count(*) FROM journal_entries) <> s.n_jurnal THEN RAISE EXCEPTION 'V522: jumlah jurnal berubah'; END IF;
    IF s.rp_lama IS DISTINCT FROM (SELECT md5(coalesce(string_agg(id::text || ':' || payment_method, '|' ORDER BY id), ''))
                                     FROM receive_payments) THEN
        RAISE EXCEPTION 'V522: receive_payments lama BERUBAH';
    END IF;
END $$;

DROP TABLE v522_sebelum;
