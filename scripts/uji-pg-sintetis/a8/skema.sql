-- skema MINIMAL sintetis A8 (TANPA data produksi): tanggal_bisnis + get_next_journal_number V302 (verbatim, salinan be2-b8-sint) + generate_customer_deposit_number V542 (verbatim).
CREATE TABLE "Tenant" (id text PRIMARY KEY, timezone text);
CREATE TABLE tenant_features (tenant_id text, feature text, enabled boolean);
CREATE TABLE journal_entries (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, journal_number text NOT NULL);
CREATE TABLE journal_number_sequences (tenant_id text, prefix text, year int, month int, last_number int, updated_at timestamptz, PRIMARY KEY (tenant_id, prefix, year, month));
CREATE OR REPLACE FUNCTION public.tanggal_bisnis(p_tenant_id text, p_now timestamptz DEFAULT now())
 RETURNS date
 LANGUAGE plpgsql
 STABLE
AS $function$
DECLARE
    v_tz text;
BEGIN
    SELECT NULLIF(btrim(timezone), '') INTO v_tz FROM "Tenant" WHERE id = p_tenant_id;
    BEGIN
        RETURN (p_now AT TIME ZONE COALESCE(v_tz, 'Asia/Jakarta'))::date;
    EXCEPTION WHEN invalid_parameter_value THEN
        RETURN (p_now AT TIME ZONE 'Asia/Jakarta')::date;
    END;
END;
$function$;
CREATE OR REPLACE FUNCTION public.get_next_journal_number(p_tenant_id text, p_prefix text DEFAULT 'JV'::text, p_date date DEFAULT NULL::date)
 RETURNS text
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year         INTEGER := EXTRACT(YEAR  FROM COALESCE(p_date, tanggal_bisnis(p_tenant_id)))::INTEGER;
    v_month        INTEGER := EXTRACT(MONTH FROM COALESCE(p_date, tanggal_bisnis(p_tenant_id)))::INTEGER;
    v_yymm         TEXT    := to_char(COALESCE(p_date, tanggal_bisnis(p_tenant_id)), 'YYMM');
    v_actual_max   INTEGER;
    v_number       INTEGER;
BEGIN
    -- Highest numeric suffix already emitted for this tenant/prefix/yymm.
    -- Anchored pattern so 'JV' does not match 'JV-LB-...' etc.
    SELECT COALESCE(MAX((regexp_match(journal_number, '^' || p_prefix || '-' || v_yymm || '-([0-9]+)$'))[1]::int), 0)
      INTO v_actual_max
      FROM journal_entries
     WHERE tenant_id = p_tenant_id
       AND journal_number ~ ('^' || p_prefix || '-' || v_yymm || '-[0-9]+$');

    -- Upsert + self-heal: counter advances monotonically AND never falls behind
    -- the actual emitted max.
    INSERT INTO journal_number_sequences (tenant_id, prefix, year, month, last_number)
    VALUES (p_tenant_id, p_prefix, v_year, v_month, GREATEST(1, v_actual_max + 1))
    ON CONFLICT (tenant_id, prefix, year, month)
    DO UPDATE SET
        last_number = GREATEST(journal_number_sequences.last_number + 1, v_actual_max + 1),
        updated_at  = NOW()
    RETURNING last_number INTO v_number;

    RETURN p_prefix || '-' || v_yymm || '-' || lpad(v_number::TEXT, 4, '0');
END;
$function$;
CREATE TABLE customer_deposits (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, deposit_number varchar(50) NOT NULL);
CREATE TABLE customer_deposit_sequences (tenant_id text, year_month varchar(7), last_number int, prefix varchar(10), updated_at timestamptz, PRIMARY KEY (tenant_id, year_month));
CREATE OR REPLACE FUNCTION public.generate_customer_deposit_number(p_tenant_id text, p_prefix character varying DEFAULT 'DEP'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tries INT := 0;
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_deposit_number VARCHAR(50);
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');

    LOOP
        INSERT INTO customer_deposit_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = customer_deposit_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;
        -- Format: DEP-YYMM-0001
        v_deposit_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM customer_deposits WHERE tenant_id = p_tenant_id AND deposit_number = v_deposit_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_customer_deposit_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_deposit_number;
END;
$function$;
INSERT INTO "Tenant" VALUES ('uji-a8', 'Asia/Jakarta'), ('uji-a8-mati', 'Asia/Jakarta');
INSERT INTO tenant_features VALUES ('uji-a8', 'penomoran_tanggal_dokumen_v1', true);
