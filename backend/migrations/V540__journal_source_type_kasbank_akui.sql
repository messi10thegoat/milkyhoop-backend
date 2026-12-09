-- V540: daftarkan source_type KASBANK_AKUI (BUG-510 pengakuan penangguhan) di journal_source_types (FK fk_je_source_type ON DELETE RESTRICT).
-- Tanpa baris ini INSERT journal_entries pengakuan -> ForeignKeyViolation (terbukti di salinan DB 10 Des). Data-only, aditif, idempoten.
INSERT INTO journal_source_types (source_type, description, is_active) VALUES
  ('KASBANK_AKUI', 'Pengakuan beban/pendapatan ditangguhkan (Kas & Bank, BUG-510)', true)
ON CONFLICT (source_type) DO NOTHING;
