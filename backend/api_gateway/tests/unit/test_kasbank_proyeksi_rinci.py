"""Paritas Kas&Bank #21: proyeksi arus kas ber-horizon + rincian dokumen (flag gelap kasbank_proyeksi_rinci_v1)."""
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services import dashboard_izin as I
from app.services import kasbank_proyeksi as P

APP = Path(__file__).resolve().parents[2] / "app"
H = date(2026, 12, 5)


def _r(nomor, geser, nilai):
    return {"id": nomor, "nomor": nomor, "pihak": "UJI", "due_date": H + timedelta(days=geser), "outstanding": Decimal(nilai)}


def _susun(hari=7, piutang=(), utang=(), giro=(), saldo="1000"):
    return P.susun(Decimal(saldo), H, hari, list(piutang), list(utang), list(giro))


def test_saldo_berjalan_dan_total_hanya_dalam_jendela():
    d = _susun(piutang=[_r("A", 0, "500.50"), _r("B", 6, "100"), _r("LUAR", 7, "9999")], utang=[_r("C", 1, "2000")])
    assert len(d["rincian"]) == 7 and d["sampai"] == "2026-12-11"
    assert (d["total_masuk"], d["total_keluar"], d["saldo_akhir"]) == ("600.50", "2000.00", "-399.50")
    assert [h["saldo"] for h in d["rincian"][:2]] == ["1500.50", "-499.50"]
    assert d["peringatan"] == "Kas mungkin tidak cukup pada 2026-12-06"
    assert d["rincian"][1]["dokumen"][0] == {"jenis": "utang", "id": "C", "nomor": "C", "pihak": "UJI", "jatuh_tempo": "2026-12-06",
                                              "nominal": "2000.00", "nominal_text": "Rp 2.000"}


def test_horizon_panjang_memuat_dokumen_jauh():
    d = _susun(hari=30, piutang=[_r("LUAR", 29, "1")])
    assert len(d["rincian"]) == 30 and d["total_masuk"] == "1.00" and d["peringatan"] is None


def test_lewat_jatuh_tempo_tidak_masuk_saldo():
    d = _susun(piutang=[_r("T", -1, "700")], utang=[_r("U", -3, "50")])
    assert d["saldo_akhir"] == "1000.00" and d["total_masuk"] == "0.00"
    assert (d["lewat_jatuh_tempo"]["masuk"], d["lewat_jatuh_tempo"]["keluar"]) == ("700.00", "50.00")
    assert [x["nomor"] for x in d["lewat_jatuh_tempo"]["dokumen"]] == ["T", "U"]


def test_giro_hanya_informasi():
    g = {"id": "g", "nomor": "GR-1", "pihak": "UJI", "cheque_type": "incoming", "status": "pending", "cheque_date": H, "amount": Decimal("5000")}
    d = _susun(giro=[g])
    assert d["saldo_akhir"] == "1000.00" and d["total_masuk"] == "0.00"
    assert d["giro_belum_cair"]["dokumen"][0]["nominal"] == "5000.00"


def test_sql_tersaring_tenant_dan_satu_definisi_utang():
    assert P.SQL_UTANG.startswith(P.SQL_AP_CTE) and "b.tenant_id = $1" in P.SQL_AP_CTE
    assert "compute_ar_outstanding($1)" in P.SQL_PIUTANG and "WHERE tenant_id = $1" in P.SQL_GIRO
    assert "is_effective_journal" not in P.SQL_SALDO and "{efektif}" in P.SQL_SALDO
    src = (APP / "routers" / "dashboard.py").read_text()
    assert "ap_query = PR.SQL_AP_CTE +" in src and "kas_bank_query = PR.SQL_SALDO" in src


def test_rute_flag_mati_404_sebelum_data_dan_izin_salinan():
    src = (APP / "routers" / "dashboard.py").read_text()
    blok = src[src.index('"/cash-flow-projection/rinci"'):]
    blok = blok[:blok.index("# ─── Sales Daily Trends")]
    assert 'dependencies=[Depends(wajib_baca_rute("/cash-flow-projection/rinci"))]' in blok
    assert I.RUTE_MODUL["/cash-flow-projection/rinci"] == I.RUTE_MODUL["/cash-flow-projection"]
    assert "if not await PR.rinci_aktif(conn, tenant_id):\n            raise GalatBerkode(404" in blok
    assert blok.index("rinci_aktif") < blok.index("PR.rinci(conn")


@pytest.mark.asyncio
async def test_rinci_memakai_saldo_efektif_hanya_bila_flag_efektif():
    class C:
        def __init__(self, efektif):
            self.efektif, self.sql = efektif, []

        async def fetchval(self, sql, *a):
            if "tenant_features" in sql:
                return self.efektif
            self.sql.append(sql)
            return Decimal("10")

        async def fetch(self, sql, *a):
            assert a == ("t", H + timedelta(days=13))
            return []

    for efektif in (True, False):
        c = C(efektif)
        d = await P.rinci(c, "t", H, 14)
        assert d["saldo_awal"] == "10.00" and ("is_effective_journal" in c.sql[0]) is efektif
