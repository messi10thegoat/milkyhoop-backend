-- SABOTASE A8: kedua penghitung TANPA atomik (baca MAX lalu +1, tanpa kunci/UPSERT) -> balapan wajib menghasilkan nomor ganda (PASS harus jadi FAIL).
CREATE OR REPLACE FUNCTION public.get_next_journal_number(p_tenant_id text, p_prefix text DEFAULT 'JV', p_date date DEFAULT NULL)
 RETURNS text LANGUAGE plpgsql AS $f$
DECLARE v_yymm text := to_char(COALESCE(p_date, tanggal_bisnis(p_tenant_id)), 'YYMM'); v int;
BEGIN
  SELECT COALESCE(MAX((regexp_match(journal_number, '-([0-9]+)$'))[1]::int), 0) + 1 INTO v FROM journal_entries
   WHERE tenant_id = p_tenant_id AND journal_number LIKE p_prefix || '-' || v_yymm || '-%';
  RETURN p_prefix || '-' || v_yymm || '-' || lpad(v::text, 4, '0');
END $f$;
CREATE OR REPLACE FUNCTION public.generate_customer_deposit_number(p_tenant_id text, p_prefix character varying DEFAULT 'DEP', p_tanggal date DEFAULT NULL)
 RETURNS character varying LANGUAGE plpgsql AS $f$
DECLARE v_yymm text := to_char(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM'); v int;
BEGIN
  SELECT COUNT(*) + 1 INTO v FROM customer_deposits WHERE tenant_id = p_tenant_id AND split_part(deposit_number, '-', 2) = v_yymm;
  RETURN p_prefix || '-' || v_yymm || '-' || lpad(v::text, 4, '0');
END $f$;
