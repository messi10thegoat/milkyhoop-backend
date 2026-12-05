"""aksi_tersedia ringkasan Kas&Bank: izin dari tabel rute middleware, mode dari flag aksipage_kasbank_v1."""
import asyncio
from types import SimpleNamespace

import pytest

from app.middleware import permission_middleware as PM
from app.services import kasbank_aksi_daftar as KAD

KUNCI = ["uang_masuk", "uang_keluar", "transfer", "hitung_fisik", "impor", "tambah"]


class Conn:
    def __init__(self, flag):
        self.flag = flag

    async def fetchval(self, sql, *a):
        assert a == ("t1", "aksipage_kasbank_v1")
        return self.flag


def _mesin(monkeypatch, boleh, aktif=True, gagal=False):
    diminta = []

    class PE:
        async def get_user_context(self, **kw):
            if gagal:
                raise RuntimeError("db")
            return SimpleNamespace(membership_active=aktif, business_role_id="r", business_role_code="STAFF")

        async def can(self, ctx, aksi, modul):
            diminta.append((modul, aksi))
            return (modul, aksi) in boleh

    monkeypatch.setattr(PM, "get_policy_engine", lambda: PE())
    return diminta


def _aksi(flag=True):
    halaman = asyncio.run(KAD.halaman_nyala(Conn(flag), "t1"))
    return asyncio.run(KAD.aksi_daftar({"user_id": "u", "tenant_id": "t1"}, halaman))


def test_setiap_jalur_terpetakan_kas_bank():
    for _, _, j in KAD.AKSI:
        assert PM.izin_untuk_jalur(j, "POST") is not None and PM.izin_untuk_jalur(j, "POST")[0] == "kas_bank", j


def test_peran_baca_saja_semua_tidak_boleh(monkeypatch):
    _mesin(monkeypatch, {("kas_bank", "R")})
    o = _aksi()
    assert list(o) == KUNCI and all(v["boleh"] is False and v["tersedia"] is False and v["alasan"] == KAD.ALASAN for v in o.values())


def test_peran_buat_saja_mengikuti_tabel_rute(monkeypatch):
    _mesin(monkeypatch, {("kas_bank", "C")})
    o = _aksi()
    for k, _, j in KAD.AKSI:
        assert o[k]["boleh"] is (PM.izin_untuk_jalur(j, "POST") == ("kas_bank", "C")), k
    assert o["transfer"]["boleh"] and o["uang_masuk"]["alasan"] is None and o["tambah"]["label"] == "Tambah rekening"


@pytest.mark.parametrize("flag,mode", [(True, "halaman"), (False, "contoh_chatbox"), (None, "contoh_chatbox")])
def test_flag_hanya_mengubah_mode(monkeypatch, flag, mode):
    _mesin(monkeypatch, {("kas_bank", a) for a in "CPUVADR"})
    o = _aksi(flag)
    assert all(v["boleh"] is True and v["mode"] == mode for v in o.values())


@pytest.mark.parametrize("kw,alasan", [(dict(aktif=False), KAD.ALASAN), (dict(gagal=True), KAD.ALASAN_GAGAL)])
def test_gagal_tertutup(monkeypatch, kw, alasan):
    _mesin(monkeypatch, {("kas_bank", "C")}, **kw)
    assert all(v["boleh"] is False and v["alasan"] == alasan for v in _aksi().values())


def test_izin_diperiksa_sesudah_koneksi_dilepas():
    import inspect
    from app.routers import bank_accounts as RB
    s = inspect.getsource(RB.ringkasan_kas_bank)
    assert "\n    aksi = await KAD.aksi_daftar(" in s  # 4 spasi = di luar blok pool.acquire
