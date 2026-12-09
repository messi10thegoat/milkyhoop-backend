"""Laporan pembanding periode (Akuntansi AMAN (2), BE3 9 Des 2026): rentang periode, padanan baris, selisih, akun hanya-pembanding, rute."""
import inspect
import re
from decimal import Decimal

import pytest

from app.middleware import permission_middleware as PM
from app.routers import psak_reports as PR
from app.services.report_engine import pembanding as PB

fmt = lambda x: f"F{Decimal(x).quantize(Decimal('1'))}"


@pytest.mark.parametrize("jenis,as_of,ps,kini,lalu", [
    ("bulan_lalu", "2026-12-09", None, ("2026-12-01", "2026-12-09"), ("2026-11-01", "2026-11-09")),
    ("bulan_lalu", "2026-03-31", None, ("2026-03-01", "2026-03-31"), ("2026-02-01", "2026-02-28")),
    ("bulan_lalu", "2026-11-30", None, ("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-31")),
    ("bulan_lalu", "2026-01-15", None, ("2026-01-01", "2026-01-15"), ("2025-12-01", "2025-12-15")),
    ("tahun_lalu", "2026-12-09", None, ("2026-01-01", "2026-12-09"), ("2025-01-01", "2025-12-09")),
    ("tahun_lalu", "2028-02-29", "2028-02-01", ("2028-02-01", "2028-02-29"), ("2027-02-01", "2027-02-28")),
])
def test_rentang(jenis, as_of, ps, kini, lalu):
    assert PB.rentang(jenis, as_of, ps) == (kini, lalu)


def test_rentang_mulai_sesudah_akhir_ditolak():
    with pytest.raises(ValueError):
        PB.rentang("tahun_lalu", "2026-01-05", "2026-02-01")


def _akun(aid, nilai, label=None):
    return {"jenis": "akun", "kunci": "akun", "label": label or aid, "nilai": nilai, "nilai_tampil": fmt(nilai), "account_id": aid, "account_code": aid}


def _tot(kunci, nilai):
    return {"jenis": "total", "kunci": kunci, "label": kunci, "nilai": nilai, "nilai_tampil": fmt(nilai)}


def test_gabung_selisih_persen_dan_akun_hanya_pembanding():
    judul = {"jenis": "judul", "kunci": "pendapatan", "label": "Pendapatan", "nilai": None}
    kini = [judul, _akun("A", "150.00"), _tot("total_pendapatan", "150.00")]
    lalu = [judul, _akun("A", "100.00"), _akun("B", "40.00"), _tot("total_pendapatan", "140.00")]
    out = PB.gabung(kini, lalu, fmt)
    assert [r["label"] for r in out] == ["Pendapatan", "A", "B", "total_pendapatan"]
    j, a, b, t = out
    assert j["selisih"] is None and j["nilai_pembanding"] is None
    assert (a["nilai_pembanding"], a["selisih"], a["selisih_persen"]) == ("100.00", "50.00", "50.0")
    assert (b["nilai"], b["nilai_pembanding"], b["selisih"], b["selisih_persen"]) == ("0.00", "40.00", "-40.00", "-100.0")
    assert (t["selisih"], t["selisih_persen"]) == ("10.00", "7.1")
    # Σ selisih akun == selisih total (tak ada selisih yang hilang)
    assert Decimal(a["selisih"]) + Decimal(b["selisih"]) == Decimal(t["selisih"])


def test_gabung_pembanding_nol_persen_none_dan_akun_baru():
    out = PB.gabung([_akun("A", "10.00")], [], fmt)
    assert (out[0]["nilai_pembanding"], out[0]["selisih"], out[0]["selisih_persen"]) == ("0.00", "10.00", None)


def test_gabung_persen_terhadap_nilai_mutlak_pembanding_negatif():
    out = PB.gabung([_tot("laba_bersih", "50.00")], [_tot("laba_bersih", "-100.00")], fmt)
    assert out[0]["selisih_persen"] == "150.0"


def test_rute_berflag_gelap_loader_sama_izin_baca():
    src = inspect.getsource(PR.bandingkan_financial_statements)
    assert "PB.FLAG" in src and "FITUR_BELUM_AKTIF" in src and src.count("get_financial_statements(") == 2
    assert PB.FLAG == "laporan_pembanding_v1"
    path = "/api/reports/psak/financial-statements/compare"
    hit = next(r for r in PM.ROUTE_PERMISSIONS if re.match(r[0], path) and "GET" in r[1])
    assert (hit[2], hit[3]) == ("reports", "R")
