-- seed SINTETIS di atas skema-saja milkydb (lookup kosong): nonaktifkan pemicu pengguna hanya di sesi seed agar baris sintetis masuk; 300 jurnal.
SET session_replication_role = replica;
INSERT INTO journal_source_types (source_type, description) SELECT x, x FROM unnest(ARRAY['MANUAL','INVOICE']) x ON CONFLICT DO NOTHING;
INSERT INTO journal_entries (tenant_id, journal_number, journal_date, description, source_type, total_debit, total_credit)
SELECT 'ta', 'JV-' || g, date '2026-11-01' + g, 'sintetis ' || g, CASE WHEN g % 3 = 0 THEN 'MANUAL' ELSE 'INVOICE' END, 100 * g, 100 * g FROM generate_series(1, 300) g;
SET session_replication_role = DEFAULT;
