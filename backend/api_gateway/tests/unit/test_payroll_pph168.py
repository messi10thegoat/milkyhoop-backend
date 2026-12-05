"""PPh 21 PP58/PMK168 (flag gelap gaji_pph21_pmk168_v1). Tiruan tak mengevaluasi SQL: teks SQL dikunci; SQL diuji nyata di PG (ROLLBACK)."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal as D

import pytest

from app.routers import payroll_runs as PR
from app.services import payroll_calc as C
from app.services import payroll_pph168 as P

TER_A = [(0, 5400000, 0), (5400000, 5650000, .0025), (9650000, 10050000, .02), (10050000, 10350000, .02), (10350000, 10700000, .0225)]
PASAL = [(0, 60000000, .05), (60000000, 250000000, .15), (250000000, None, .25)]
BPJS = {"kes": {"employee_rate": 1, "employer_rate": 4, "ceiling_amount": 12000000},
        "jht": {"employee_rate": 2, "employer_rate": 3.7, "ceiling_amount": None},
        "jp": {"employee_rate": 1, "employer_rate": 2, "ceiling_amount": 10547400}}


class Conn:
    def __init__(self, ytd=None):
        self.ytd, self.arg = ytd, None

    async def fetchrow(self, sql, *a):
        if sql == P.SQL_YTD:
            self.arg = a
            return self.ytd
        if "ter_rates" in sql:
            assert a[0] == "A"
            ketat = "income_from < $3" in sql
            x = D(str(a[2]))
            for lo, hi, r in TER_A:
                if (lo < x <= hi) if ketat else (lo <= x < hi):
                    return {"rate": r}
            return None
        assert "ptkp_rates" in sql and a[0] == "TK0"
        return {"annual_amount": 54000000}

    async def fetch(self, sql, *a):
        return [{"income_from": f, "income_to": t, "rate": r} for f, t, r in PASAL]

    async def fetchval(self, sql, *a):
        return True


def slip(gaji, bulan, pmk, ytd=None, resign=None, tax="gross", ptkp="TK0"):
    emp = {"id": "00000000-0000-0000-0000-000000000001", "name": "UJI", "ptkp_status": ptkp, "tax_method": tax,
           "resign_date": resign, "jkk_risk_level": 1}
    comps = {"c": {"id": "c", "name": "Gaji", "type": "earning", "category": "gaji_pokok", "calculation_method": "fixed",
                   "is_fixed": False, "is_taxable": True, "sort_order": 1}}
    akhir = date(2026, bulan, 28)
    return asyncio.run(C.calculate_employee_slip(Conn(ytd), "t", emp, [{"component_id": "c", "amount": gaji}], comps, BPJS,
                                                 date(2026, bulan, 1), akhir, bulan, {}, None, None, pmk168=pmk))


def ytd(n, pph_per=235215):
    return {"bruto": 10454000 * n, "pph21": pph_per * n, "iuran": 300000 * n, "bulan": list(range(1, n + 1))}


def baris(s, cat, jenis="deductions"):
    return [x for x in s[jenis] if x["component_category"] == cat]


def test_ter_memakai_bruto_dengan_premi_perusahaan():
    s = slip(10000000, 3, True)
    assert s["pph21_amount"] == 235215.0          # 10.454.000 x 2,25%
    assert slip(10000000, 3, False)["pph21_amount"] == 200000.0   # lama: 10 jt x 2%


@pytest.mark.parametrize("st", ["K0", "KI0", "TK1"])
def test_kategori_k0_ki0_masuk_a(st):
    assert P.KATEGORI[P.status_potong(st)] == "A"


def test_kategori_k2_b_k3_c():
    assert [P.KATEGORI[P.status_potong(x)] for x in ("K2", "KI2", "K3", "KI3", "K1", "TK3")] == ["B", "B", "C", "C", "B", "B"]


def test_batas_lapisan_sampai_dengan():
    assert asyncio.run(P.pph_ter(Conn(), "TK0", D(5400000), 2024)) == 0
    assert asyncio.run(P.pph_ter(Conn(), "TK0", D(5400001), 2024)) == 13500


def test_desember_setahun_penuh():
    s = slip(10000000, 12, True, ytd(11))
    assert s["pph21_amount"] == 689835.0          # 3.277.200 - 2.587.365


def test_berhenti_tengah_tahun_lebih_potong_dikembalikan():
    s = slip(10000000, 6, True, ytd(5), resign=date(2026, 6, 28))
    assert s["pph21_amount"] == -979875.0         # 196.200 - 1.176.075
    [r] = baris(s, "pph21")
    assert r["amount"] == -979875.0 and r["component_name"] == "Pengembalian PPh 21"
    assert s["net"] == pytest.approx(s["gross"] - s["total_deductions"]) and s["total_deductions"] < 0 + 400000


def test_nett_lebih_potong_jadi_biaya_perusahaan_negatif():
    s = slip(10000000, 6, True, ytd(5), resign=date(2026, 6, 28), tax="nett")
    assert not baris(s, "pph21") and baris(s, "pph21_employer", "employer_costs")[0]["amount"] == -979875.0


def test_pkp_bulat_ribuan_dan_jabatan_per_bulan():
    assert P.pkp_bulat(D("57924999.9"), D(54000000)) == 3924000 and P.pkp_bulat(D(1), D(2)) == 0
    assert P.neto_setahun(D(100000000), D(0), 2) == 99000000 and P.neto_setahun(D(200000000), D(0), 12) == 194000000
    assert P.neto_setahun(D(1000000), D(0), 1) == 950000


@pytest.mark.parametrize("gaji,bulan,harap", [(10000000, 3, 200000.0), (5400000, 3, 13500.0), (10000000, 12, 2215000.0)])
def test_flag_mati_angka_lama_terkunci(gaji, bulan, harap):
    emp = {"id": "x", "name": "U", "ptkp_status": "TK0", "tax_method": "gross", "resign_date": None, "jkk_risk_level": 1}
    comps = {"c": {"id": "c", "name": "G", "type": "earning", "category": "gaji_pokok", "calculation_method": "fixed",
                   "is_fixed": False, "is_taxable": True, "sort_order": 1}}
    s = asyncio.run(C.calculate_employee_slip(Conn(), "t", emp, [{"component_id": "c", "amount": gaji}], comps, BPJS, date(2026, bulan, 1),
                                              date(2026, bulan, 28), bulan, {}, {"gross_ytd": gaji * 11, "pph21_ytd": 1000000, "jp_ee_ytd": 500000}))
    assert s["pph21_amount"] == harap


def test_sql_kunci_tenant_terbit_dan_kabel_router():
    assert "psl.tenant_id = $1" in P.SQL_YTD and "pr.status = 'posted'" in P.SQL_YTD and "bpjs_jht_ee" in P.SQL_YTD
    src = inspect.getsource(PR)
    assert "pmk168=pmk168" in src and "await P168.aktif(conn, ctx[\"tenant_id\"])" in src
    post = inspect.getsource(PR.post_payroll)
    assert "Lebih potong PPh 21" in post and "amount <> 0" in post


@pytest.mark.parametrize("ee,er", [(100, 0), (-100, 0), (0, 100), (0, -100), (100, -30), (30, -100), (-100, 30), (-30, 100), (-50, -50), (100, -100)])
def test_jurnal_seimbang_semua_tanda(ee, er):
    """Meniru rumus post_payroll: header debit = Σ debit baris = Σ kredit baris."""
    E, ERB, bee = 10000, 500, 100
    net = E - bee - ee
    dr = E + ERB + max(er, 0) + max(-(ee + er), 0)
    cr = net + max(ee + er, 0) + max(-er, 0) + bee + ERB
    header = E + ERB + max(er, 0) + max(-(ee + er), 0)
    assert dr == cr == header
    assert "total_pph21_balik = max(-(total_pph21_ee + total_pph21_er), 0)\n" in inspect.getsource(PR.post_payroll)
