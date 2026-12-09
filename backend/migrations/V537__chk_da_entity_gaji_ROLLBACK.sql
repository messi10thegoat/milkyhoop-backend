-- V537 ROLLBACK: kembali ke nilai V494-era. GAGAL KERAS bila sudah ada lampiran payroll_run / payroll_payment (tak menghapus data diam-diam).
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM document_attachments WHERE entity_type IN ('payroll_run','payroll_payment')) THEN
    RAISE EXCEPTION 'V537 rollback: masih ada lampiran payroll_run/payroll_payment';
  END IF;
END $$;
ALTER TABLE document_attachments DROP CONSTRAINT IF EXISTS chk_da_entity;
ALTER TABLE document_attachments ADD CONSTRAINT chk_da_entity CHECK (entity_type IN (
  'sales_invoice','bill','expense','customer','vendor','item','journal','quote',
  'purchase_order','sales_order','sales_receipt','payment','credit_note','vendor_credit',
  'stock_adjustment','stock_transfer','employee','asset','project','contract',
  'chat_message','other','customer_deposit','proforma','delivery',
  'goods_receipt','vendor_deposit',
  'bank_transaction','bank_transfer','employee_advance','mutasi_bank_impor'
));
DELETE FROM schema_migrations WHERE version = 'V537__chk_da_entity_gaji.sql';
