-- V533: PEMBELIAN GENERIK — jasa angkut pembelian (freight-in) + PPN jasa pengiriman 1,1% (GO pemilik LANGSUNG 6 Des via MASTER: a-b-c).
-- Pola MALAS V522: migrasi ini TIDAK menyentuh data tenant mana pun. Ia hanya:
--   1. menambah nilai role_key FREIGHT_IN_PURCHASE ke CHECK account_roles;
--   2. membuat fungsi aktivasi pastikan_jasa_angkut(tenant) — dipanggil MASTER sesudah menyalakan milkybook_jasa_v1 di tenant
--      (putusan pemilik per tenant; grapgrap = tanya pemilik) DAN oleh aplikasi saat kartu jasa angkut pertama.
-- Fungsi (idempoten, advisory lock per tenant):
--   a. akun "Beban Angkut Pembelian" di KELOMPOK HPP (induk 5-10000, PSAK 14 freight-in; putusan pemilik): pakai akun yang SUDAH ADA
--      bila namanya cocok (angkut/ongkos kirim pembelian, freight) di bawah 5-10000; selain itu buat kode bebas pertama 5-10500..5-10599
--      (pagar kode: tak pernah menimpa kode terpakai). Induk 5-10000 tak ada / namanya bukan kelompok HPP -> GALAT jelas (tanpa tulis).
--   b. peran FREIGHT_IN_PURCHASE -> akun itu.
--   c. kode pajak PPN-JASA-KIRIM-IN "PPN Jasa Pengiriman 1,1% Masukan": ppn input, tarif 11, DPP 10/100 (PMK 71/2022 jasa pengiriman,
--      DPP nilai lain 10%) — akun/coa pajak DISALIN dari PPN-11-IN tenant (bukan ditulis keras). Kode sudah ada -> dibiarkan.
-- Non-PKP: tak ada perlakuan khusus di sini — posting tagihan sudah mengkapitalisasi PPN ke baris (resolve_account_id_by_role_if_pkp).
-- Law 19/2: nol jurnal disentuh. Rollback: V533__pembelian_jasa_angkut_ROLLBACK.sql (tolak bila akun/kode sudah dipakai).

DO $$
DECLARE v_def text;
BEGIN
    SELECT pg_get_constraintdef(oid) INTO v_def FROM pg_constraint WHERE conname = 'account_roles_role_key_check';
    IF v_def IS NULL THEN RAISE EXCEPTION 'V533: account_roles_role_key_check tidak ditemukan'; END IF;
    IF v_def NOT LIKE '%ARRAY[%' THEN RAISE EXCEPTION 'V533: bentuk CHECK tak dikenal: %', left(v_def, 120); END IF;
    IF v_def NOT LIKE '%''FREIGHT_IN_PURCHASE''%' THEN
        EXECUTE 'ALTER TABLE account_roles DROP CONSTRAINT account_roles_role_key_check';
        EXECUTE 'ALTER TABLE account_roles ADD CONSTRAINT account_roles_role_key_check '
                || replace(v_def, 'ARRAY[', 'ARRAY[''FREIGHT_IN_PURCHASE''::text, ');
    END IF;
    v_def := (SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'account_roles_role_key_check');
    IF v_def NOT LIKE '%''FREIGHT_IN_PURCHASE''%' OR v_def NOT LIKE '%''COGS_SERVICE''%' OR v_def NOT LIKE '%''AP_TRADE''%' THEN
        RAISE EXCEPTION 'V533: CHECK role_key tidak memuat nilai lama + baru';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION pastikan_jasa_angkut(p_tenant_id text) RETURNS uuid
LANGUAGE plpgsql AS $fn$
DECLARE
    v_ada uuid; v_level int; v_kode text; v_n int; v_id uuid; v_ppn record;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('JASA_ANGKUT:' || p_tenant_id));
    SELECT account_id INTO v_ada FROM account_roles WHERE tenant_id = p_tenant_id AND role_key = 'FREIGHT_IN_PURCHASE';
    IF v_ada IS NULL THEN
        SELECT level INTO v_level FROM chart_of_accounts WHERE tenant_id = p_tenant_id AND account_code = '5-10000' AND is_header;
        IF v_level IS NULL THEN
            RAISE EXCEPTION 'pastikan_jasa_angkut(%): induk 5-10000 (header) tidak ada — tak menebak induk', p_tenant_id;
        END IF;
        -- pagar NAMA grup (pola pagar induk akun BE2): 5-10000 harus benar-benar kelompok HPP
        IF NOT EXISTS (SELECT 1 FROM chart_of_accounts WHERE tenant_id = p_tenant_id AND account_code = '5-10000'
                       AND (name ILIKE '%harga pokok%' OR name ILIKE '%hpp%' OR name ILIKE '%cost of goods%' OR name ILIKE '%beban pokok%')) THEN
            RAISE EXCEPTION 'pastikan_jasa_angkut(%): nama induk 5-10000 bukan kelompok HPP — tak membuat akun', p_tenant_id;
        END IF;
        -- akun yang sudah ada di kelompok HPP dengan nama cocok (jangan gandakan)
        SELECT id INTO v_id FROM chart_of_accounts
         WHERE tenant_id = p_tenant_id AND parent_code = '5-10000' AND NOT is_header AND COALESCE(is_active, true)
           AND (name ILIKE '%angkut%pembelian%' OR name ILIKE '%ongkos kirim pembelian%' OR name ILIKE '%biaya kirim pembelian%'
                OR name ILIKE '%freight%')
         ORDER BY account_code LIMIT 1;
        IF v_id IS NULL THEN
            FOR v_n IN 10500..10599 LOOP
                v_kode := '5-' || v_n::text;
                EXIT WHEN NOT EXISTS (SELECT 1 FROM chart_of_accounts WHERE tenant_id = p_tenant_id AND account_code = v_kode);
                v_kode := NULL;
            END LOOP;
            IF v_kode IS NULL THEN RETURN NULL; END IF;
            INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance, parent_code, level, is_header,
                                           is_detail, is_system, is_cash, is_bank_account, cash_flow_category, psak_sub_category, category,
                                           is_active, description)
            SELECT p_tenant_id, v_kode, 'Beban Angkut Pembelian', s.account_type, s.normal_balance, '5-10000', v_level + 1, false,
                   COALESCE(s.is_detail, false), false, false, false, COALESCE(s.cash_flow_category, 'NONE'), s.psak_sub_category,
                   s.category, true, 'V533 Beban Angkut Pembelian (freight-in, kelompok HPP; dibuat saat jasa angkut diaktifkan)'
            FROM chart_of_accounts s WHERE s.tenant_id = p_tenant_id AND s.account_code = '5-10100'
            RETURNING id INTO v_id;
            IF v_id IS NULL THEN RETURN NULL; END IF;   -- tanpa akun sejenis 5-10100: tak menebak tipe akun
        END IF;
        INSERT INTO account_roles (tenant_id, role_key, account_id, is_interim, notes)
        VALUES (p_tenant_id, 'FREIGHT_IN_PURCHASE', v_id, false, 'V533 jasa angkut pembelian (freight-in, HPP).');
        v_ada := v_id;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM tax_codes WHERE tenant_id = p_tenant_id AND code = 'PPN-JASA-KIRIM-IN') THEN
        SELECT * INTO v_ppn FROM tax_codes WHERE tenant_id = p_tenant_id AND code = 'PPN-11-IN' LIMIT 1;
        IF FOUND THEN
            INSERT INTO tax_codes (tenant_id, code, name, rate, tax_type, is_inclusive, sales_tax_account, purchase_tax_account, description,
                                   is_active, is_default, direction, ppn_type, close_class, coa_id, is_withholding, coretax_tax_code,
                                   dpp_factor_num, dpp_factor_den)
            VALUES (p_tenant_id, 'PPN-JASA-KIRIM-IN', 'PPN Jasa Pengiriman 1,1% Masukan', 11, 'ppn', v_ppn.is_inclusive,
                    v_ppn.sales_tax_account, v_ppn.purchase_tax_account,
                    'V533 PPN jasa pengiriman/ekspedisi: tarif 11% x DPP nilai lain 10% = 1,1% (PMK 71/2022).',
                    true, false, 'input', v_ppn.ppn_type, v_ppn.close_class, v_ppn.coa_id, false, v_ppn.coretax_tax_code, 10, 100);
        END IF;
    END IF;
    RETURN v_ada;
END $fn$;
