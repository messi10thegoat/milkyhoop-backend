-- V539 ROLLBACK: hapus tabel Biaya Berulang. GAGAL KERAS bila sudah berisi (tak menghapus data diam-diam).
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM recurring_expense_templates) THEN
    RAISE EXCEPTION 'V539 rollback: recurring_expense_templates sudah berisi data -- hentikan';
  END IF;
END $$;
DROP TABLE IF EXISTS recurring_expense_templates;
DELETE FROM schema_migrations WHERE version = 'V539__recurring_expense_templates.sql';
