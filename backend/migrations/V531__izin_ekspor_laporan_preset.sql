-- V531 (6 Des 2026, putusan pemilik LANGSUNG di sesi BACKEND 3: "approve semua" hak ekspor laporan terpisah + opsi "A"):
-- Aturan ^/api/reports/.*/export$ (reports·E) dipindah ke ATAS ^/api/reports (reports·R) di permission_middleware
-- (pencocokan = aturan pertama; dulu E tak pernah tercapai untuk GET). Supaya akses tak berubah saat itu aktif,
-- 7 preset sistem yang REPORT-nya tanpa E diberi E dulu.
-- Diukur 6 Des: REPORT hanya ada di 14 preset __SYSTEM__ (0 baris tenant, 0 user_permission_overrides REPORT).
-- 7 tanpa E: CASHIER, HR_PAYROLL, PRODUCTION_MGR, PURCHASING, SALES {R,P}; STORE_STAFF, VIEWER {R}.
-- Cache izin PolicyEngine tanpa pembatalan -> berlaku sesudah gateway di-restart.
UPDATE role_permissions rp SET actions = array_append(rp.actions, 'E'::char)
FROM roles r
WHERE r.id = rp.role_id AND r.tenant_id = '__SYSTEM__' AND rp.module = 'REPORT'
  AND r.code IN ('CASHIER', 'HR_PAYROLL', 'PRODUCTION_MGR', 'PURCHASING', 'SALES', 'STORE_STAFF', 'VIEWER')
  AND NOT ('E'::char = ANY (rp.actions));

DO $$
BEGIN
    IF (SELECT count(*) FROM role_permissions rp JOIN roles r ON r.id = rp.role_id
        WHERE rp.module = 'REPORT' AND NOT ('E'::char = ANY (rp.actions))) <> 0 THEN
        RAISE EXCEPTION 'V531: masih ada peran REPORT tanpa E';
    END IF;
END $$;
