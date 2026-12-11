"""T27 (11 Des 2026): pagar periode fiskal untuk penulis jurnal ADJUSTMENT Kas & Bank, di balik flag kasbank_pagar_adjustment_v1.
Flag MATI = perilaku lama; nyala + CLOSED/LOCKED = 400 PERIODE_TERTUTUP; OPEN / tanpa periode = lolos. Kunci regresi: reklas + journals tetap berpagar."""
import asyncio
import inspect
from datetime import date

import pytest
from fastapi import HTTPException

from app.services import pagar_adjustment as PA
from app.services import kasbank_tulis as KT
from app.services import reklas_kelas_beban as RK
from app.routers import bank_accounts as BA
from app.routers import journals as JR

T = "t1"
TGL = date(2026, 11, 30)


class _C:
    def __init__(self, flag=True, periode=None):
        self.flag, self.periode, self.sql, self.args = flag, periode, [], []

    async def fetchval(self, sql, *a):
        self.sql.append(sql); self.args.append(a)
        if sql == PA.SQL_FLAG:
            return self.flag if a == (T, PA.FLAG) else False
        raise AssertionError(sql)

    async def fetchrow(self, sql, *a):
        self.sql.append(sql); self.args.append(a)
        if sql == PA.SQL_PERIODE:
            return self.periode
        raise AssertionError(sql)

    async def execute(self, sql, *a):
        self.sql.append(sql); self.args.append(a)


def run(c):
    return asyncio.run(c)


def tutup(st="CLOSED"):
    return {"period_name": "Nov 2026", "status": st}


@pytest.mark.parametrize("st", ["CLOSED", "LOCKED"])
def test_nyala_periode_tertutup_400(st):
    c = _C(periode=tutup(st))
    with pytest.raises(HTTPException) as e:
        run(PA.jaga(c, T, TGL))
    assert e.value.status_code == 400 and e.value.detail["code"] == "PERIODE_TERTUTUP" and "Nov 2026" in e.value.detail["message"]
    assert c.args[-1] == (T, TGL)   # diperiksa pada tanggal yang diberikan


@pytest.mark.parametrize("p", [{"period_name": "Nov 2026", "status": "OPEN"}, None])
def test_nyala_periode_terbuka_atau_tak_ada_lolos(p):
    run(PA.jaga(_C(periode=p), T, TGL))


def test_flag_mati_tak_memeriksa_periode():
    c = _C(flag=False, periode=tutup())
    run(PA.jaga(c, T, TGL))
    assert PA.SQL_PERIODE not in c.sql


def test_flag_milik_tenant_lain_tak_berlaku():
    c = _C(flag=True, periode=tutup())
    run(PA.jaga(c, "tenant-lain", TGL))
    assert PA.SQL_PERIODE not in c.sql


# --- penulis (2): tulis_void_manual ---
def _void(monkeypatch, sesuai, c):
    async def _tgl(conn, tid):
        return TGL
    monkeypatch.setattr(KT, "tanggal_dokumen", _tgl)
    monkeypatch.setattr(KT, "penyesuaian", lambda tx: sesuai)
    r = {"tx": {"bank_account_id": "ba", "journal_id": "j0"}, "je": {"journal_number": "JV-1"}, "jumlah": 1, "baris": []}
    return run(KT.tulis_void_manual(c, {"tenant_id": T, "user_id": "u"}, "tx1", "uji", r))


def test_void_penyesuaian_periode_tertutup_ditolak_sebelum_tulis(monkeypatch):
    c = _C(periode=tutup())
    with pytest.raises(HTTPException) as e:
        _void(monkeypatch, True, c)
    assert e.value.detail["code"] == "PERIODE_TERTUTUP"
    assert not any("INSERT INTO journal_entries" in s for s in c.sql)


def test_void_penyesuaian_periode_terbuka_lolos_menulis(monkeypatch):
    c = _C(periode={"period_name": "Nov 2026", "status": "OPEN"})
    try:
        _void(monkeypatch, True, c)
    except (AssertionError, KeyError, TypeError):
        pass   # langkah sesudah jurnal memakai kueri lain; yang diuji: jurnal pembalik ditulis
    assert any("INSERT INTO journal_entries" in s for s in c.sql)


def test_void_bukan_penyesuaian_tak_diperiksa(monkeypatch):
    c = _C(periode=tutup())
    try:
        _void(monkeypatch, False, c)
    except (AssertionError, KeyError, TypeError):
        pass
    assert PA.SQL_FLAG not in c.sql


# --- penulis (1): adjust_bank_balance (kabel) ---
def test_adjust_bank_balance_memanggil_pagar_sebelum_insert():
    src = inspect.getsource(BA.adjust_bank_balance)
    i = src.index("PA.jaga(conn, ctx[\"tenant_id\"], body.adjustment_date)")
    assert i < src.index("INSERT INTO journal_entries")


# --- kunci regresi: pagar yang sudah ada tetap ada ---
def test_reklas_tetap_berpagar():
    for f in (RK.jalankan, RK.balik):
        s = inspect.getsource(f)
        assert "PERIODE_TERTUTUP" in s and '("CLOSED", "LOCKED")' in s


def test_journals_tetap_berpagar():
    s = inspect.getsource(JR)
    assert s.count('in ("CLOSED", "LOCKED")') >= 4
