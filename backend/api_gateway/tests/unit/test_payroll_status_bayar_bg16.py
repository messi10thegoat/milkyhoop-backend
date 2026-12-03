"""BG-16 status bayar run gaji (turunan). SQL dikunci tes teks + uji nyata PG (scripts/ops/uji-nyata-gaji-bg16.py)."""
import asyncio
import pathlib
import re
from decimal import Decimal as D

from app.services import payroll_status_bayar as SB

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def test_hitung_matriks():
    assert SB.hitung("draft", 100, 100) is None and SB.hitung("voided", 100, 0) is None and SB.hitung("approved", 100, 0) is None
    assert SB.hitung("posted", D("5000000"), 0) == "belum_dibayar"
    assert SB.hitung("posted", D("5000000"), D("5000000")) == "terbayar"
    assert SB.hitung("posted", D("5000000"), D("2000000")) == "sebagian"
    assert SB.hitung("posted", D("5000000.004"), D("5000000")) == "terbayar"          # selisih < 1 sen = lunas
    assert SB.hitung("posted", D("5000000.02"), D("5000000")) == "sebagian"
    assert SB.hitung("posted", 0, 0) == "belum_dibayar"                                # run neto 0 tanpa bayar: belum, bukan lunas palsu


class _Conn:
    def __init__(self, rows): self.rows, self.dipanggil = rows, 0
    async def fetch(self, sql, *a):
        self.dipanggil += 1
        assert a[0] == "t1" and set(a[1]) <= {"r1", "r2"}
        return self.rows


def test_peta_satu_kueri_hanya_run_terbit():
    c = _Conn([{"id": "r1", "neto": D("100"), "dibayar": D("100"), "jumlah": 1}, {"id": "r2", "neto": D("100"), "dibayar": D("0"), "jumlah": 0}])
    out = asyncio.run(SB.peta_status(c, "t1", [("r1", "posted"), ("r2", "posted"), ("r3", "draft")]))
    assert c.dipanggil == 1
    assert out["r1"] == {"status_bayar": "terbayar", "jumlah_pembayaran": 1}
    assert out["r2"] == {"status_bayar": "belum_dibayar", "jumlah_pembayaran": 0}
    assert out["r3"] == {"status_bayar": None, "jumlah_pembayaran": 0}


def test_peta_tanpa_run_terbit_tanpa_kueri():
    c = _Conn([])
    asyncio.run(SB.peta_status(c, "t1", [("r3", "draft")]))
    assert c.dipanggil == 0


def test_sql_hanya_terbit_gaji_tenant():
    s = re.sub(r"\s+", " ", SB.SQL_STATUS)
    assert s.count("pp.status = 'posted' AND pp.payment_type = 'salary'") == 2
    assert s.count("pp.tenant_id = pr.tenant_id") == 2 and "s.tenant_id = pr.tenant_id" in s and "pr.tenant_id = $1" in s
    assert "WHEN s.component_type = 'deduction' THEN -s.amount" in s and "WHEN s.component_type = 'earning' THEN s.amount" in s


def test_kabel_daftar_dan_detail_dan_tanpa_nominal():
    r = (APP / "routers" / "payroll_runs.py").read_text()
    assert r.count("peta_status_bayar(conn, ctx[\"tenant_id\"]") == 2                    # daftar + detail
    assert "**sb[str(r[\"id\"])]" in r
    assert set(SB.hitung.__code__.co_names) <= {"round", "float"}
    src = (APP / "services" / "payroll_status_bayar.py").read_text()
    assert '"status_bayar"' in src and '"jumlah_pembayaran"' in src and "neto\":" not in src.split("def peta_status")[1]   # nominal tak keluar
