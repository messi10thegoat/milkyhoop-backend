"""BG-2 pagar run & pembayaran gaji (4 Des 2026): periode terbuka saat terbit run + bayar, Hitung tolak gaji bersih negatif, tolak run tumpang-tindih saat terbit,
nomor run di bawah kunci penasihat; semua di balik flag gaji_pagar_periode_v1 (kecuali nomor run)."""
import asyncio
import inspect
from datetime import date
from uuid import uuid4

import pytest

from app.routers import payroll_payments as PP
from app.routers import payroll_runs as PR
from app.services import payroll_pagar_periode as BG
from app.services.galat_berkode import GalatBerkode

T = "t1"


class _C:
    def __init__(self, flag=True, periode=None, tumpang=None, dipakai=()):
        self.flag, self.periode, self.tumpang, self.dipakai, self.sql, self.args = flag, periode, tumpang, set(dipakai), [], []

    async def fetchval(self, sql, *a):
        self.sql.append(sql); self.args.append(a)
        if sql == BG.SQL_FLAG:
            return self.flag if a == (T, BG.FLAG) else False
        if sql == BG.SQL_NOMOR_ADA:
            return a[1] in self.dipakai
        raise AssertionError(sql)

    async def fetchrow(self, sql, *a):
        self.sql.append(sql); self.args.append(a)
        if sql == BG.SQL_PERIODE:
            return self.periode
        if sql == BG.SQL_TUMPANG:
            return self.tumpang
        raise AssertionError(sql)

    async def execute(self, sql, *a):
        self.sql.append(sql); self.args.append(a)


def run(c):
    return asyncio.run(c)


def test_flag_hanya_nyala_bila_tenant_features_nyala():
    assert run(BG.aktif(_C(flag=True), T)) is True
    assert run(BG.aktif(_C(flag=False), T)) is False


@pytest.mark.parametrize("st", ["CLOSED", "LOCKED"])
def test_periode_tertutup_ditolak_berkode(st):
    with pytest.raises(GalatBerkode) as e:
        run(BG.periode_terbuka(_C(periode={"period_name": "Des 2026", "status": st}), T, date(2026, 12, 31)))
    assert (e.value.status_code, e.value.code) == (403, "PERIODE_TERTUTUP") and "Des 2026" in e.value.detail


def test_periode_terbuka_atau_tak_ada_lolos():
    run(BG.periode_terbuka(_C(periode={"period_name": "Des 2026", "status": "OPEN"}), T, date(2026, 12, 31)))
    run(BG.periode_terbuka(_C(periode=None), T, date(2026, 12, 31)))


def test_tumpang_tindih_ditolak_menyebut_nomor_dan_karyawan():
    r = {"payroll_number": "PAY-2026-09-012", "period_start": date(2026, 9, 1), "period_end": date(2026, 9, 30), "name": "Budi"}
    run_ = {"id": uuid4(), "period_start": date(2026, 9, 15), "period_end": date(2026, 10, 14)}
    c = _C(tumpang=r)
    with pytest.raises(GalatBerkode) as e:
        run(BG.tolak_bila_tumpang_tindih(c, T, run_))
    assert (e.value.status_code, e.value.code) == (409, "RUN_GAJI_TUMPANG_TINDIH") and "Budi" in e.value.detail and "PAY-2026-09-012" in e.value.detail
    assert c.args[-1] == (T, run_["id"], run_["period_start"], run_["period_end"])      # irisan dihitung dari periode run INI
    run(BG.tolak_bila_tumpang_tindih(_C(tumpang=None), T, run_))


def test_sql_tumpang_hanya_run_terbit_lain_beririsan_dan_sekaryawan_dengan_tenant():
    s = BG.SQL_TUMPANG
    assert "r.status = 'posted'" in s and "r.id <> $2" in s and "r.period_start <= $4 AND r.period_end >= $3" in s
    assert "y.payroll_id = $2" in s and "x.employee_id" in s and "r.tenant_id = $1" in s and "y.tenant_id = r.tenant_id" in s


def test_bersih_negatif_menyebut_karyawan_dan_nol_lolos():
    BG.tolak_bila_bersih_negatif([])
    with pytest.raises(GalatBerkode) as e:
        BG.tolak_bila_bersih_negatif([("Siti", -150000), ("Andi", "-2500000.00")])
    assert (e.value.status_code, e.value.code) == (422, "GAJI_BERSIH_NEGATIF") and "Siti (Rp -150.000)" in e.value.detail and "Andi" in e.value.detail


def test_nomor_run_naik_bila_dipakai_dan_kunci_per_tenant_tahun():
    c = _C(dipakai={"PAY-2026-12-004", "PAY-2026-12-005"})
    assert run(BG.nomor_run(c, T, 2026, 12, 3)) == "PAY-2026-12-006"
    assert run(BG.nomor_run(_C(), T, 2026, 1, 0)) == "PAY-2026-01-001"
    c = _C()
    run(BG.kunci_nomor(c, T, 2026))
    assert c.args == [(f"PAYROLL_NO:{T}:2026",)] and "pg_advisory_xact_lock" in c.sql[0]


def _urut(src, *potongan):
    pos = [src.index(p) for p in potongan]
    assert pos == sorted(pos), potongan


def test_kabel_di_empat_titik():
    post = inspect.getsource(PR.post_payroll)
    _urut(post, 'run["status"] != "approved"', "BG2.aktif(", "BG2.periode_terbuka(", "BG2.tolak_bila_tumpang_tindih(", "slip_agg = await conn.fetch")
    assert 'run["period_end"]' in post.split("BG2.periode_terbuka(")[1].split("\n")[0]
    calc = inspect.getsource(PR.calculate_payroll)
    _urut(calc, "BG2.aktif(", "async with conn.transaction():", 'negatif.append((employee["name"], slip["net"]))', "BG2.tolak_bila_bersih_negatif(negatif)", '"PAYROLL_EMPTY_EMPLOYEES"')
    assert "if bg2:" in calc
    assert "_tulis_run_draf(conn, ctx, body)" in inspect.getsource(PR.create_payroll_run)
    assert "_tulis_run_draf(" in inspect.getsource(PR.salin_payroll_run)      # satu penulis run draf (nomor di bawah kunci yang sama)
    buat = inspect.getsource(PR._tulis_run_draf)
    _urut(buat, "BG2.kunci_nomor(", 'SELECT COUNT(*) FROM payroll_runs', "BG2.nomor_run(", "INSERT INTO payroll_runs")
    bayar = inspect.getsource(PP.post_payment)
    _urut(bayar, "BG.tolak_bila_ganda(", "BG2.aktif(", 'BG2.periode_terbuka(conn, ctx["tenant_id"], payment["payment_date"])', "INSERT INTO journal_entries")
