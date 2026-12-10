"""T5 (TESTER 2, 10 Des 2026) — uji B2 THR/bonus dari rantai/AUDIT-kelasB-uji-be-20261210.md. Hanya tests/; tanpa ubah kode app.
Unit murni (conn palsu). Kelompok: 1 flag · 2 hak THR · 3 nominal ketik · 4 tanpa BPJS/kasbon · 5 PPh emas dua arah · 6 pagar urutan terbit · 7 migrasi V536.
BUTUH DB NYATA (tidak ada di sini): jurnal Dr Beban Gaji / Cr Hutang Gaji / Cr Utang PPh 21 seimbang; void THR = jurnal balik; izin pay-group; submit/approve/post idempoten."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.routers import payroll_runs as PR
from app.services import payroll_pph168 as P168
from app.services import payroll_thr as T
from app.services.galat_berkode import GalatBerkode

MIG = Path(__file__).resolve().parents[3] / "migrations"
PADA = date(2027, 3, 31)


def _jalan(c):
    return asyncio.run(c)


# ------------------------------------------------------------------ 1. flag
class _Body:
    def __init__(self, run_type):
        self.run_type = run_type


class _CFlag:
    def __init__(self, nilai):
        self.nilai, self.args = nilai, None

    async def fetchval(self, sql, *a):
        self.args = (sql, a)
        return self.nilai


@pytest.mark.parametrize("jenis", ["thr", "bonus"])
@pytest.mark.parametrize("nilai", [False, None, 0, 1, "t"])
def test_flag_bukan_True_persis_403_THR_NONAKTIF(jenis, nilai):
    """Hanya bool True yang membuka THR/bonus; truthy non-bool (1, 't') TIDAK."""
    c = _CFlag(nilai)
    with pytest.raises(HTTPException) as e:
        _jalan(PR._tulis_run_draf(c, {"tenant_id": "t1"}, _Body(jenis)))
    assert e.value.status_code == 403 and e.value.detail["code"] == "THR_NONAKTIF"
    assert c.args == (T.SQL_FLAG, ("t1", T.FLAG))                    # dibaca per tenant


def test_run_reguler_tak_membaca_flag_thr():
    class C:
        async def fetchval(self, *a):
            raise AssertionError("run reguler tak boleh membaca flag THR")

    # lolos pagar → baru gagal di body.period_start (badan palsu tanpa tanggal): bukti pagar dilewati TANPA menyentuh flag
    with pytest.raises(AttributeError):
        _jalan(PR._tulis_run_draf(C(), {"tenant_id": "t1"}, _Body("regular")))


def test_flag_sql_memeriksa_tenant_dan_enabled():
    assert "tenant_id = $1" in T.SQL_FLAG and "enabled" in T.SQL_FLAG and T.FLAG == "gaji_thr_v1"


# ------------------------------------------------------------------ 2. hak THR
@pytest.mark.parametrize("masuk,bulan", [
    (date(2026, 4, 30), 11),   # 11 bulan 1 hari
    (date(2026, 3, 31), 12),   # tepat 12 bulan
    (date(2026, 3, 1), 12),
    (date(2020, 1, 1), 12),    # tertutup di 12 (min)
    (date(2027, 3, 1), 0),     # 30 hari
    (date(2027, 3, 31), 0),    # masuk di tanggal acuan
    (date(2027, 4, 1), 0),     # masuk SESUDAH tanggal acuan
])
def test_batas_masa_kerja(masuk, bulan):
    assert min(T.bulan_kerja(masuk, PADA), 12) == bulan
    assert T.thr_hak(6000000, masuk, PADA) == (D(6000000) * bulan / 12).quantize(D("1"))


def test_sebelas_bulan_sebelas_per_dua_belas():
    assert T.thr_hak(6000000, date(2026, 4, 30), PADA) == D(5500000)


def test_pembulatan_half_up_bukan_bankers():
    # 10 x 3/12 = 2,5 -> HALF_UP 3 (banker's akan 2); 10 x 9/12 = 7,5 -> 8 (banker's 8)
    assert T.thr_hak(10, date(2026, 12, 31), PADA) == D(3)
    assert T.thr_hak(10, date(2026, 6, 30), PADA) == D(8)


def test_tanpa_tanggal_masuk_dianggap_karyawan_lama_penuh():
    assert T.thr_hak(3600000, None, PADA) == D(3600000)


def test_upah_nol_hak_nol():
    assert T.thr_hak(0, date(2020, 1, 1), PADA) == D(0)


# ------------------------------------------------------------------ conn palsu untuk slip
class _CPajak:
    """TER palsu: <=5,4jt 0 · <=6,1jt 0,75% · <=12,1jt 4% · selebihnya 5%. lain=(bruto,pph21) run terbit lain di bulan itu."""

    def __init__(self, lain=(0, 0)):
        self.lain, self.dipanggil = lain, []

    async def fetchrow(self, sql, *a):
        self.dipanggil.append(sql)
        if sql == T.SQL_BULAN_LAIN:
            return {"bruto": self.lain[0], "pph21": self.lain[1]}
        if sql == P168.SQL_TARIF_TER:
            b = a[2]
            return {"rate": D("0") if b <= 5400000 else D("0.0075") if b <= 6100000 else D("0.04") if b <= 12100000 else D("0.05")}
        raise AssertionError("SQL tak terduga: " + sql[:60])


KARY = {"id": "11111111-1111-1111-1111-111111111111", "name": "Budi", "join_date": date(2020, 1, 1), "ptkp_status": "TK0"}
AWAL, AKHIR = date(2027, 3, 1), date(2027, 3, 31)


def _slip(conn, jenis="thr", kary=None, upah=6000000, ketik=None):
    return _jalan(T.slip(conn, "t1", jenis, kary or KARY, upah, ketik, AWAL, AKHIR, 2027))


# ------------------------------------------------------------------ 3. nominal ketik
def test_nominal_ketik_menang_atas_hitungan():
    s = _slip(_CPajak(), ketik=1000000)
    assert s["gross"] == 1000000.0 and s["earnings"][0]["amount"] == 1000000.0


def test_nominal_ketik_dibulatkan_half_up():
    assert _slip(_CPajak(), ketik="1000000.5")["gross"] == 1000001.0


@pytest.mark.parametrize("ketik", [0, -5000, "0"])
def test_nominal_nol_atau_negatif_slip_kosong_tanpa_pajak(ketik):
    c = _CPajak()
    s = _slip(c, ketik=ketik)
    assert s["earnings"] == [] and s["deductions"] == [] and s["gross"] == s["net"] == 0.0
    assert c.dipanggil == []                                          # tak ada kueri pajak untuk slip kosong


def test_bonus_tanpa_nominal_ketik_nol():
    assert _slip(_CPajak(), jenis="bonus")["gross"] == 0.0


def test_thr_tanpa_ketik_memakai_hak_per_tanggal_akhir_periode():
    k = dict(KARY, join_date=date(2026, 12, 31))                      # 3 bulan sampai 31 Mar 2027
    assert _slip(_CPajak(), kary=k, upah=4000000)["gross"] == 1000000.0


# ------------------------------------------------------------------ 4. tanpa BPJS dan tanpa kasbon
def test_slip_thr_hanya_komponen_thr_dan_pph21():
    s = _slip(_CPajak(), ketik=6000000)
    assert [(e["component_category"], e["component_name"]) for e in s["earnings"]] == [("thr", "THR")]
    assert {d["component_category"] for d in s["deductions"]} <= {"pph21"}
    assert s["employer_costs"] == []                                  # tanpa iuran perusahaan (BPJS)
    blob = repr(s).lower()
    assert "bpjs" not in blob and "kasbon" not in blob and "advance" not in blob


def test_slip_bonus_berlabel_bonus():
    s = _slip(_CPajak(), jenis="bonus", ketik=2000000)
    assert s["earnings"][0]["component_category"] == "bonus" and s["earnings"][0]["component_name"] == "Bonus"


def test_metode_nett_pph_jadi_biaya_perusahaan_net_penuh():
    s = _slip(_CPajak(), ketik=6000000, kary=dict(KARY, tax_method="nett"))
    assert s["deductions"] == [] and s["net"] == s["gross"] == 6000000.0
    assert [c["component_category"] for c in s["employer_costs"]] == ["pph21_employer"] and s["employer_costs"][0]["amount"] == 45000.0


def test_pph_negatif_menjadi_pengembalian_menambah_net():
    s = _slip(_CPajak(lain=(0, 1000000)), ketik=6000000)             # 45.000 - 1.000.000
    assert s["deductions"][0]["component_name"] == "Pengembalian PPh 21" and s["deductions"][0]["amount"] == -955000.0
    assert s["net"] == 6955000.0


# ------------------------------------------------------------------ 5. PPh uji emas (rancangan: 45.243 + 436.053 = 481.296)
def test_emas_thr_sesudah_gaji():
    c = _CPajak(lain=(6032400, 45243))
    s = _slip(c, ketik=6000000)
    assert s["deductions"][0]["amount"] == 436053.0 and s["net"] == 6000000.0 - 436053.0
    assert 45243 + 436053 == 481296 == int(D(12032400) * D("0.04"))   # = TER atas 12.032.400


def test_emas_gaji_dulu_lalu_thr_dan_sebaliknya_total_sama():
    gaji, thr = D(6032400), D(6000000)
    c = _CPajak()
    g1 = _jalan(T.pph_bulan(c, "TK0", gaji, (D(0), D(0)), 2027))
    t2 = _jalan(T.pph_bulan(c, "TK0", thr, (gaji, g1), 2027))
    t1 = _jalan(T.pph_bulan(c, "TK0", thr, (D(0), D(0)), 2027))
    g2 = _jalan(T.pph_bulan(c, "TK0", gaji, (thr, t1), 2027))
    assert (g1, t2) == (D(45243), D(436053))
    assert g1 + t2 == t1 + g2 == D(481296)


def test_dua_thr_di_bulan_sama_total_ter_atas_gabungan():
    c = _CPajak()
    p1 = _jalan(T.pph_bulan(c, "TK0", D(6000000), (D(0), D(0)), 2027))                    # 45.000
    p2 = _jalan(T.pph_bulan(c, "TK0", D(6000000), (D(6000000), p1), 2027))                # TER 12 jt - 45.000
    assert p1 + p2 == D(480000)


def test_bulan_lain_memperhitungkan_regular_thr_bonus_dan_tenant():
    c = _CPajak()
    _jalan(T.bulan_lain(c, "t1", KARY["id"], AWAL, ("regular", "thr", "bonus")))
    assert "pr.status = 'posted'" in T.SQL_BULAN_LAIN                 # hanya yang TERBIT
    assert "psl.tenant_id = $1" in T.SQL_BULAN_LAIN and "pr.tenant_id = $1" in T.SQL_BULAN_LAIN
    assert "EXTRACT(YEAR" in T.SQL_BULAN_LAIN and "EXTRACT(MONTH" in T.SQL_BULAN_LAIN


def test_masa_terakhir_memakai_hitung_setahun_bukan_ter(monkeypatch):
    panggil = {}

    async def palsu(conn, tid, employee, awal, nominal, nol):
        panggil["a"] = (tid, nominal, nol)
        return D(123456)

    monkeypatch.setattr(P168, "masa_terakhir", lambda *a: True)
    monkeypatch.setattr(P168, "pph_masa_terakhir", palsu)
    s = _slip(_CPajak(), ketik=6000000, kary=dict(KARY, resign_date=date(2027, 3, 31)))
    assert panggil["a"] == ("t1", D(6000000), D(0)) and s["deductions"][0]["amount"] == 123456.0


# ------------------------------------------------------------------ 6. pagar urutan terbit
class _CBasi:
    def __init__(self, nomor):
        self.nomor, self.args = nomor, None

    async def fetchval(self, sql, *a):
        self.args = (sql, a)
        return self.nomor


def test_tolak_bila_basi_409_GAJI_HITUNG_ULANG():
    c = _CBasi("PAY-2027-03-002")
    with pytest.raises(GalatBerkode) as e:
        _jalan(T.tolak_bila_basi(c, "t1", "run-1"))
    assert e.value.status_code == 409 and e.value.code == "GAJI_HITUNG_ULANG" and "PAY-2027-03-002" in e.value.detail
    assert c.args == (T.SQL_BASI, ("t1", "run-1"))


def test_tidak_basi_lolos():
    assert _jalan(T.tolak_bila_basi(_CBasi(None), "t1", "run-1")) is None


def test_sql_basi_hanya_run_terbit_lain_tenant_sama_dan_bukan_reguler_semua():
    s = T.SQL_BASI
    assert "o.status = 'posted'" in s and "o.id <> r.id" in s and "o.tenant_id = r.tenant_id" in s
    assert "o.run_type <> 'regular' OR r.run_type <> 'regular'" in s   # dua reguler tak saling membasikan
    assert "date_trunc('month', o.period_start) = date_trunc('month', r.period_start)" in s
    assert "payroll_run_employees" in s and "o.posted_at >" in s        # karyawan sama & terbit SESUDAH dihitung


def test_kunci_bulan_advisory_per_tenant_dan_bulan():
    assert "pg_advisory_xact_lock" in T.SQL_KUNCI_BULAN and "tenant_id" in T.SQL_KUNCI_BULAN and "YYYY-MM" in T.SQL_KUNCI_BULAN


def test_pagar_dikabel_di_alur_terbit():
    src = inspect.getsource(PR)
    assert src.count("tolak_bila_basi") >= 1 and src.count("SQL_KUNCI_BULAN") >= 1


# ------------------------------------------------------------------ 7. migrasi V536
def test_v536_aditif_default_reguler_dan_cek_tiga_nilai():
    s = (MIG / "V536__gaji_jenis_run_thr.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS run_type TEXT NOT NULL DEFAULT 'regular'" in s
    assert "CHECK (run_type IN ('regular', 'thr', 'bonus'))" in s
    assert "DROP TABLE" not in s.upper() and "DELETE" not in s.upper()


def test_v536_rollback_menolak_bila_ada_thr_atau_bonus():
    s = (MIG / "V536__gaji_jenis_run_thr_ROLLBACK.sql").read_text()
    assert "run_type <> 'regular'" in s and "RAISE EXCEPTION" in s
    assert s.index("RAISE EXCEPTION") < s.index("DROP COLUMN")        # penolakan SEBELUM kolom dibuang
