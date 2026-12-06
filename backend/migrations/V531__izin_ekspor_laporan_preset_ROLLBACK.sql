-- Rollback V531: JALANKAN SESUDAH kode middleware dikembalikan (aturan R di atas E), kalau tidak 7 peran kehilangan ekspor.
UPDATE role_permissions rp SET actions = array_remove(rp.actions, 'E'::char)
FROM roles r
WHERE r.id = rp.role_id AND r.tenant_id = '__SYSTEM__' AND rp.module = 'REPORT'
  AND r.code IN ('CASHIER', 'HR_PAYROLL', 'PRODUCTION_MGR', 'PURCHASING', 'SALES', 'STORE_STAFF', 'VIEWER');
