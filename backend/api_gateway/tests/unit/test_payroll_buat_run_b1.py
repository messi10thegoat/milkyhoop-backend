"""B1 (10 Des 2026, GO pemilik): pagar BUAT run gaji -- satu run reguler per periode per karyawan, di balik flag gaji_pagar_periode_v1.
HANYA menolak (409 RUN_GAJI_SUDAH_ADA); flag MATI = perilaku lama persis; klik ganda serentak: yang kedua ditolak."""
import asyncio
import inspect
from datetime import date
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from app.routers import payroll_runs as PR
from app.services import payroll_pagar_periode as BG
from app.services.galat_berkode import GalatBerkode

T = "t1"
E1, E2 = uuid4(), uuid4()


def _body(emps=(E1,), run_type="regular", ps=date(2026, 12, 1), pe=date(2026, 12, 31)):
    return NS(employee_ids=list(emps), run_type=run_type, period_start=ps, period_end=pe)


class _C:
    """Koneksi tiruan: 'db' = daftar run yang sudah ada; fetchrow meniru SQL_DUPLIKAT; kunci penasihat men-serial-kan lewat asyncio.Lock."""
    lock = None

    def __init__(self, db, flag=True):
        self.db, self.flag, self.sql, self.args = db, flag, [], []

    async def fetchval(self, sql, *a):
        assert sql == BG.SQL_FLAG
        return self.flag

    async def execute(self, sql, *a):
        self.sql.append(sql); self.args.append(a)

    async def fetchrow(self, sql, *a):
        assert sql == BG.SQL_DUPLIKAT
        self.sql.append(sql); self.args.append(a)
        _, ps, pe, emps = a
        for r in self.db:
            if r["ps"] == ps and r["pe"] == pe and r["status"] != "voided" and set(r["emps"]) & set(emps):
                return {"payroll_number": r["no"], "status": r["status"], "name": "Budi"}
        return None


def run(c):
    return asyncio.run(c)


def test_duplikat_ditolak_409_berkode():
    db = [{"no": "PAY-2026-12-001", "status": "draft", "ps": date(2026, 12, 1), "pe": date(2026, 12, 31), "emps": [str(E1)]}]
    with pytest.raises(GalatBerkode) as e:
        run(BG.tolak_bila_duplikat_buat(_C(db), T, _body()))
    assert (e.value.status_code, e.value.code) == (409, "RUN_GAJI_SUDAH_ADA")
    assert "PAY-2026-12-001" in e.value.detail and "Budi" in e.value.detail


def test_regresi_run_void_periode_lain_dan_karyawan_lain_lolos():
    c = _C([{"no": "A", "status": "voided", "ps": date(2026, 12, 1), "pe": date(2026, 12, 31), "emps": [str(E1)]},
            {"no": "B", "status": "posted", "ps": date(2026, 11, 1), "pe": date(2026, 11, 30), "emps": [str(E1)]},
            {"no": "C", "status": "draft", "ps": date(2026, 12, 1), "pe": date(2026, 12, 31), "emps": [str(E2)]}])
    run(BG.tolak_bila_duplikat_buat(c, T, _body()))


def test_thr_dan_roster_kosong_tak_diperiksa():
    c = _C([{"no": "A", "status": "draft", "ps": date(2026, 12, 1), "pe": date(2026, 12, 31), "emps": [str(E1)]}])
    run(BG.tolak_bila_duplikat_buat(c, T, _body(run_type="thr")))
    run(BG.tolak_bila_duplikat_buat(c, T, _body(emps=())))
    assert c.sql == []


def test_klik_ganda_serentak_hanya_satu_lolos():
    """Dua permintaan identik serentak: kunci penasihat menserialkan; yang kedua melihat run pertama dan ditolak."""
    db, kunci = [], asyncio.Lock()

    async def satu():
        async with kunci:  # meniru pg_advisory_xact_lock sepanjang transaksi
            await BG.tolak_bila_duplikat_buat(_C(db), T, _body())
            await asyncio.sleep(0)
            db.append({"no": "PAY-1", "status": "draft", "ps": date(2026, 12, 1), "pe": date(2026, 12, 31), "emps": [str(E1)]})

    async def dua():
        return await asyncio.gather(satu(), satu(), return_exceptions=True)

    hasil = run(dua())
    assert sum(isinstance(h, GalatBerkode) for h in hasil) == 1 and sum(h is None for h in hasil) == 1 and len(db) == 1


def test_kunci_penasihat_per_tenant_periode_diambil_sebelum_periksa():
    c = _C([])
    run(BG.tolak_bila_duplikat_buat(c, T, _body()))
    assert "pg_advisory_xact_lock" in c.sql[0] and c.args[0] == (f"PAYROLL_BUAT:{T}:2026-12-01:2026-12-31",)


def test_penyambungan_tulis_run_draf_memanggil_pagar_di_balik_flag_sebelum_nomor():
    src = inspect.getsource(PR._tulis_run_draf)
    assert "_B1.aktif(" in src and "_B1.tolak_bila_duplikat_buat(" in src
    assert src.index("_B1.aktif(") < src.index("tolak_bila_duplikat_buat(") < src.index("kunci_nomor(")
    assert src.index("tolak_bila_duplikat_buat(") > src.index("if await _B1.aktif(")


def test_salin_dan_buat_lewat_penulis_yang_sama():
    assert "_tulis_run_draf(" in inspect.getsource(PR.create_payroll_run)
    assert "_tulis_run_draf(" in inspect.getsource(PR.salin_payroll_run) if hasattr(PR, "salin_payroll_run") else True


def test_sql_duplikat_periode_persis_reguler_bukan_void_karyawan_beririsan():
    q = " ".join(BG.SQL_DUPLIKAT.split())
    for frag in ("r.period_start = $2 AND r.period_end = $3", "r.run_type = 'regular'", "r.status <> 'voided'", "x.employee_id = ANY($4::uuid[])", "r.tenant_id = $1"):
        assert frag in q, frag
