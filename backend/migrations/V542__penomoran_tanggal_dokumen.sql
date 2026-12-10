-- V542: penomoran seragam tahap 1 (A8) — nomor MENGIKUTI TANGGAL DOKUMEN bila pemanggil mengirim p_tanggal.
-- NETRAL untuk pemanggil lama: p_tanggal DEFAULT NULL = COALESCE(p_tanggal, tanggal_bisnis(tenant)) = perilaku sekarang. 13 fungsi; sumber badan = definisi HIDUP milkydb (10 Des 2026).
-- 5 fungsi yang tadinya TANPA pemeriksaan duplikat (bank_transfer, credit_note, customer_deposit, proforma, vendor_credit) + employee_advance mendapat PENYEMBUHAN-DIRI: loop melompati nomor yang sudah ada di tabel dokumen
-- (pola generate_sales_invoice_number) -> tanggal mundur ke bulan yang penghitungnya tertinggal tak menabrak unique-constraint. Tak mengubah nomor yang sudah terbit; tak menyentuh data.
-- vendor_deposit: penghitung tunggal global (monotonik) -> hanya bagian TAHUN nomor mengikuti tanggal dokumen; keunikan tetap terjamin penghitung.
-- DROP lama + CREATE baru atomik (apply_mig.sh memakai psql -1 = satu transaksi; berkas TANPA BEGIN/COMMIT sendiri; tanpa DROP: dua overload ambigu). ROLLBACK memulihkan definisi lama verbatim. Flag penomoran_tanggal_dokumen_v1 hanya di KODE pemanggil.

DROP FUNCTION IF EXISTS public.generate_sales_invoice_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_sales_invoice_number(p_tenant_id text, p_prefix character varying DEFAULT 'INV'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_invoice_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO sales_invoice_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = sales_invoice_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        v_invoice_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (
            SELECT 1 FROM sales_invoices WHERE tenant_id = p_tenant_id AND invoice_number = v_invoice_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_sales_invoice_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_invoice_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_sales_order_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_sales_order_number(p_tenant_id text, p_prefix character varying DEFAULT 'SO'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_order_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO sales_order_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = sales_order_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        v_order_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (
            SELECT 1 FROM sales_orders WHERE tenant_id = p_tenant_id AND order_number = v_order_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_sales_order_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_order_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_quote_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_quote_number(p_tenant_id text, p_prefix character varying DEFAULT 'QUO'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_quote_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO quote_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = quote_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        v_quote_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (
            SELECT 1 FROM quotes WHERE tenant_id = p_tenant_id AND quote_number = v_quote_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_quote_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_quote_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_purchase_order_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_purchase_order_number(p_tenant_id text, p_prefix character varying DEFAULT 'PO'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_po_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO purchase_order_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = purchase_order_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        -- Format: PO-YYMM-0001
        v_po_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (SELECT 1 FROM purchase_orders WHERE tenant_id = p_tenant_id AND po_number = v_po_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_purchase_order_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_po_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_bill_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_bill_number(p_tenant_id text, p_prefix character varying DEFAULT 'BILL'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_bill_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO bill_number_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = bill_number_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        -- Format: BILL-2501-0001
        v_bill_number := p_prefix || '-' || SUBSTRING(v_year_month, 3, 2) || SUBSTRING(v_year_month, 6, 2) || '-' ||
                         LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (SELECT 1 FROM bills WHERE tenant_id = p_tenant_id AND invoice_number = v_bill_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_bill_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_bill_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_purchase_bill_number(p_tenant_id text);
CREATE OR REPLACE FUNCTION public.generate_purchase_bill_number(p_tenant_id text, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_bill_number VARCHAR(50);
    v_tries INT := 0;
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');
    LOOP
        INSERT INTO bill_number_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, 'PB')
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = bill_number_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;

        -- Format: PB-2601-0001
        v_bill_number := 'PB-' || SUBSTRING(v_year_month, 3, 2) || SUBSTRING(v_year_month, 6, 2) || '-' ||
                         LPAD(v_next_number::TEXT, 4, '0');

        EXIT WHEN NOT EXISTS (SELECT 1 FROM bills WHERE tenant_id = p_tenant_id AND invoice_number = v_bill_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_purchase_bill_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_bill_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_bank_transfer_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_bank_transfer_number(p_tenant_id text, p_prefix character varying DEFAULT 'TRF'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tries INT := 0;
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_transfer_number VARCHAR(50);
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');

    LOOP
        INSERT INTO bank_transfer_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = bank_transfer_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;
        -- Format: TRF-YYMM-0001
        v_transfer_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM bank_transfers WHERE tenant_id = p_tenant_id AND transfer_number = v_transfer_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_bank_transfer_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_transfer_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_credit_note_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_credit_note_number(p_tenant_id text, p_prefix character varying DEFAULT 'CN'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tries INT := 0;
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_cn_number VARCHAR(50);
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');

    LOOP
        INSERT INTO credit_note_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = credit_note_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;
        v_cn_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM credit_notes WHERE tenant_id = p_tenant_id AND credit_note_number = v_cn_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_credit_note_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_cn_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_customer_deposit_number(p_tenant_id text, p_prefix character varying);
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

DROP FUNCTION IF EXISTS public.generate_proforma_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_proforma_number(p_tenant_id text, p_prefix character varying DEFAULT 'PRO'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tries INT := 0;
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_proforma_number VARCHAR(50);
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');

    LOOP
        INSERT INTO proforma_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = proforma_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;
        -- Format: PRO-YYMM-0001
        v_proforma_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM proformas WHERE tenant_id = p_tenant_id AND proforma_number = v_proforma_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_proforma_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_proforma_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_vendor_credit_number(p_tenant_id text, p_prefix character varying);
CREATE OR REPLACE FUNCTION public.generate_vendor_credit_number(p_tenant_id text, p_prefix character varying DEFAULT 'VC'::character varying, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tries INT := 0;
    v_year_month VARCHAR(7);
    v_next_number INT;
    v_vc_number VARCHAR(50);
BEGIN
    v_year_month := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY-MM');

    LOOP
        INSERT INTO vendor_credit_sequences (tenant_id, year_month, last_number, prefix)
        VALUES (p_tenant_id, v_year_month, 1, p_prefix)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = vendor_credit_sequences.last_number + 1, updated_at = NOW()
        RETURNING last_number INTO v_next_number;
        v_vc_number := p_prefix || '-' || TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYMM') || '-' || LPAD(v_next_number::TEXT, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM vendor_credits WHERE tenant_id = p_tenant_id AND credit_number = v_vc_number);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_vendor_credit_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_vc_number;
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_vendor_deposit_number(p_tenant_id text);
CREATE OR REPLACE FUNCTION public.generate_vendor_deposit_number(p_tenant_id text, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_number INTEGER;
    v_year TEXT;
BEGIN
    v_year := TO_CHAR(COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id)), 'YYYY');

    INSERT INTO vendor_deposit_sequences (tenant_id, last_number)
    VALUES (p_tenant_id, 1)
    ON CONFLICT (tenant_id)
    DO UPDATE SET last_number = vendor_deposit_sequences.last_number + 1
    RETURNING last_number INTO v_number;

    RETURN 'VD-' || v_year || '-' || LPAD(v_number::TEXT, 5, '0');
END;
$function$;

DROP FUNCTION IF EXISTS public.generate_employee_advance_number(p_tenant_id text);
CREATE OR REPLACE FUNCTION public.generate_employee_advance_number(p_tenant_id text, p_tanggal date DEFAULT NULL::date)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_tgl date := COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id));
    v_n   integer;
    v_no  varchar;
    v_tries integer := 0;
BEGIN
    LOOP
        INSERT INTO employee_advance_sequences (tenant_id, year_month, last_number)
        VALUES (p_tenant_id, to_char(v_tgl, 'YYYY-MM'), 1)
        ON CONFLICT (tenant_id, year_month)
        DO UPDATE SET last_number = employee_advance_sequences.last_number + 1, updated_at = now()
        RETURNING last_number INTO v_n;
        v_no := 'KSB-' || to_char(v_tgl, 'YYMM') || '-' || lpad(v_n::text, 4, '0');
        EXIT WHEN NOT EXISTS (SELECT 1 FROM employee_advances WHERE tenant_id = p_tenant_id AND advance_number = v_no);
        v_tries := v_tries + 1;
        IF v_tries > 100000 THEN
            RAISE EXCEPTION 'generate_employee_advance_number: gagal menemukan nomor bebas (% percobaan)', v_tries;
        END IF;
    END LOOP;
    RETURN v_no;
END;
$function$;

