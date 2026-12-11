-- skema MINIMAL journal_entries (kolom live relevan; relkind 'r' di milkydb). TANPA data produksi.
CREATE TABLE journal_entries (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, journal_number text NOT NULL, journal_date date NOT NULL,
  description text NOT NULL, source_type text, status text NOT NULL DEFAULT 'POSTED',
  total_debit numeric(18,2) NOT NULL DEFAULT 0, total_credit numeric(18,2) NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT now());
INSERT INTO journal_entries (tenant_id, journal_number, journal_date, description, source_type, total_debit, total_credit)
SELECT 'ta', 'JV-' || g, date '2026-11-01' + g, 'sintetis ' || g, CASE WHEN g % 3 = 0 THEN 'MANUAL' ELSE 'INVOICE' END, 100 * g, 100 * g FROM generate_series(1, 300) g;
