"""Ekspor laporan = izin reports·E terpisah dari baca reports·R (putusan pemilik 6 Des, opsi A; V531)."""
from pathlib import Path

from app.middleware.permission_middleware import izin_untuk_jalur

MIG = Path(__file__).resolve().parents[3] / "migrations" / "V531__izin_ekspor_laporan_preset.sql"


def test_ekspor_get_dan_post_minta_E():
    for jalur in ("/api/reports/trial-balance/export", "/api/reports/psak/financial-statements/export",
                  "/api/reports/inventory-valuation/export"):
        assert izin_untuk_jalur(jalur, "GET") == ("reports", "E")
        assert izin_untuk_jalur(jalur, "POST") == ("reports", "E")


def test_baca_laporan_tetap_R():
    assert izin_untuk_jalur("/api/reports/trial-balance", "GET") == ("reports", "R")
    assert izin_untuk_jalur("/api/reports/export-history", "GET") == ("reports", "R")


def test_v531_beri_E_ke_7_preset_dan_menjaga():
    s = MIG.read_text()
    for kode in ("CASHIER", "HR_PAYROLL", "PRODUCTION_MGR", "PURCHASING", "SALES", "STORE_STAFF", "VIEWER"):
        assert f"'{kode}'" in s
    assert "array_append(rp.actions, 'E'::char)" in s and "RAISE EXCEPTION" in s
