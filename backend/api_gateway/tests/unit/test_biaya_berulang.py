"""B4 Biaya Berulang: flag gelap + pagar tabel, jadwal (pakai logika kasbank_berulang), generate = draf via penulis Salin/Buat dgn kunci idempotensi per jadwal, migrasi V539."""
import asyncio
import inspect
import pathlib
import types
from datetime import date
from uuid import uuid4

import pytest

from app.routers import biaya_berulang as R
from app.services import biaya_berulang as BB
from app.services.galat_berkode import GalatBerkode

MIG = pathlib.Path(__file__).resolve().parents[3] / "migrations"
T = "t1"


class C:
    def __init__(self, flag=True, tabel=True):
        self.flag, self.tabel = flag, tabel

    async def fetchval(self, sql, *a):
        if sql == BB.SQL_FLAG:
            assert a == (T, BB.FLAG)
            return self.flag
        if sql == BB.SQL_TABEL:
            return self.tabel
        raise AssertionError(sql)


def kode(c):
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(BB.siap(c, T))
    return e.value.status_code, e.value.code


def test_flag_mati_403_tabel_hilang_503_nyala_lolos():
    assert kode(C(flag=False)) == (403, "BIAYA_BERULANG_NONAKTIF")
    assert kode(C(tabel=False)) == (503, "BIAYA_BERULANG_TABEL_BELUM_ADA")
    asyncio.run(BB.siap(C(), T))


def test_flag_mati_tabel_tak_disentuh():
    class Mati(C):
        async def fetchval(self, sql, *a):
            assert sql == BB.SQL_FLAG, "tabel tak boleh dikueri bila flag mati"
            return False
    with pytest.raises(GalatBerkode):
        asyncio.run(BB.siap(Mati(), T))


def test_semua_rute_memanggil_siap_pertama():
    for n in ("daftar", "jatuh_tempo", "rincian", "buat", "ubah", "hapus", "_status", "lewati", "jalankan"):
        src = inspect.getsource(getattr(R, n))
        assert "BB.siap(" in src, n
        assert src.index("BB.siap(") < min((src.index(x) for x in ("conn.fetch", "conn.execute") if x in src), default=10**9), n


def test_rute_terdaftar_dan_metode():
    pasang = {(r.path, tuple(sorted(r.methods))) for r in R.router.routes}
    assert pasang == {("", ("GET",)), ("/due", ("GET",)), ("/{templat_id}", ("GET",)), ("", ("POST",)), ("/{templat_id}", ("PATCH",)), ("/{templat_id}", ("DELETE",)),
                      ("/{templat_id}/pause", ("POST",)), ("/{templat_id}/resume", ("POST",)), ("/{templat_id}/stop", ("POST",)), ("/{templat_id}/skip", ("POST",)),
                      ("/{templat_id}/generate", ("POST",))}


def test_generate_urutan_kunci_klik_ganda_draf_idempotensi_maju():
    src = inspect.getsource(R.jalankan)
    urut = ["BIAYA_BERULANG_SUDAH_DIBUAT", "BS.permintaan(", "EX.create_expense(", "RECUR-EXP:{templat_id}:{tanggal.isoformat()}", "BB.SQL_MAJU"]
    pos = [src.index(x) for x in urut]
    assert pos == sorted(pos)
    assert 'status": "draft"' not in src                 # statusnya dari penulis Salin (BS.permintaan: status='draft'), bukan diset di sini
    from app.services import biaya_salin as BS
    assert '"status": "draft"' in inspect.getsource(BS.permintaan)


def test_dengan_kunci_mengganti_header_idempotensi_dan_membagi_state():
    from starlette.requests import Request
    scope = {"type": "http", "method": "POST", "path": "/x", "headers": [(b"x-idempotency-key", b"lama"), (b"host", b"h")], "state": {"user": {"tenant_id": T}}}
    r0 = Request(scope)
    r1 = R._dengan_kunci(r0, "RECUR-EXP:a:2026-12-01")
    assert r1.headers["x-idempotency-key"] == "RECUR-EXP:a:2026-12-01" and r1.headers["host"] == "h"
    assert list(r1.headers.getlist("x-idempotency-key")) == ["RECUR-EXP:a:2026-12-01"]
    assert r1.state.user == {"tenant_id": T}


def test_perkaya_tanpa_sumber_medan_none():
    class K:
        async def fetch(self, sql, *a):
            return []
    r = {"id": uuid4(), "nama": "Sewa", "source_expense_id": uuid4(), "frequency": "monthly", "interval_count": 1, "start_date": date(2026, 12, 1), "end_date": None,
         "next_date": date(2026, 12, 1), "last_date": None, "last_expense_id": None, "status": "active", "jumlah_dibuat": 0}
    d = asyncio.run(BB.perkaya(K(), T, [r]))[0]
    assert d["amount"] is None and d["source_expense_number"] is None and d["frekuensi_text"]


def test_migrasi_v539_tabel_baru_rls_dan_rollback_menolak_bila_berisi():
    naik = (MIG / "V539__recurring_expense_templates.sql").read_text()
    turun = (MIG / "V539__recurring_expense_templates_ROLLBACK.sql").read_text()
    assert "CREATE TABLE recurring_expense_templates" in naik and "FORCE ROW LEVEL SECURITY" in naik and "UPDATE " not in naik and "DELETE " not in naik
    assert "REFERENCES expenses(id)" in naik
    assert "RAISE EXCEPTION" in turun and "DROP TABLE IF EXISTS recurring_expense_templates" in turun and "DELETE FROM schema_migrations" in turun
