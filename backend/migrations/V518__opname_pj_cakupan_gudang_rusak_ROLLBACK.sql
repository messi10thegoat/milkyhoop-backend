ALTER TABLE stock_opnames DROP COLUMN IF EXISTS penanggung_jawab_id;
ALTER TABLE stock_opnames DROP COLUMN IF EXISTS dikerjakan_oleh;
ALTER TABLE stock_opnames DROP COLUMN IF EXISTS cakupan_saring;
ALTER TABLE warehouses DROP COLUMN IF EXISTS is_damaged_goods;
