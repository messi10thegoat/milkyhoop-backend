BEGIN;
DELETE FROM ter_rates WHERE effective_year = 2024;
INSERT INTO ter_rates SELECT * FROM ter_rates_bak_v528 WHERE effective_year = 2024;
COMMIT;
