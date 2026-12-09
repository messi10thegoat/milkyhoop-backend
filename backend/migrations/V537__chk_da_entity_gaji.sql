-- V537: LAMPIRAN penggajian + pembayaran gaji (B3, 9 Des 2026; GO pemilik LANGSUNG via MASTER) -- izinkan entity_type payroll_run & payroll_payment
-- di document_attachments (pabrik routers/lampiran_induk). Hanya MENAMBAH dua nilai pada CHECK; nol baris berubah (pola V493). Pembalik: ..._ROLLBACK.sql.
ALTER TABLE document_attachments DROP CONSTRAINT IF EXISTS chk_da_entity;
ALTER TABLE document_attachments ADD CONSTRAINT chk_da_entity CHECK (entity_type IN (
  'sales_invoice','bill','expense','customer','vendor','item','journal','quote',
  'purchase_order','sales_order','sales_receipt','payment','credit_note','vendor_credit',
  'stock_adjustment','stock_transfer','employee','asset','project','contract',
  'chat_message','other','customer_deposit','proforma','delivery',
  'goods_receipt','vendor_deposit',
  'bank_transaction','bank_transfer','employee_advance','mutasi_bank_impor',
  'payroll_run','payroll_payment'
));
