"""bankfeed_aksi_v1: flag mati -> pratinjau & tulis aksi 403, tombol daftar tertutup; flag nyala -> diteruskan."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException

from app.routers import mutasi_bank as MR
from app.services import bankfeed_tersedia as TS


def _pasang(monkeypatch, flag):
    panggil = []

    class C:
        async def fetchval(self, sql, tid, fitur):
            assert fitur == "bankfeed_aksi_v1" and tid == "t"
            return flag

    class A:
        async def __aenter__(self):
            return C()

        async def __aexit__(self, *a):
            return False

    class P:
        def acquire(self):
            return A()

    async def pool():
        return P()

    async def pratinjau(*a):
        panggil.append("pratinjau")
        return {"ok": 1}

    async def siapkan(*a):
        panggil.append("tulis")
        raise HTTPException(status_code=418)

    monkeypatch.setattr(MR, "get_pool", pool)
    monkeypatch.setattr(MR, "get_user_context", lambda r: {"tenant_id": "t", "user_id": "u"})
    monkeypatch.setattr(MR.BA, "pratinjau", pratinjau)
    monkeypatch.setattr(MR.BA, "siapkan", siapkan)
    return panggil


def _panggil(tulis):
    req, body = NS(state=NS(user={})), NS(model_dump=lambda **k: {})
    f = MR._tulis_aksi(req, None, "r", "m", "catat", body) if tulis else MR._pratinjau_aksi(req, "r", "m", "catat", body)
    return asyncio.run(f)


@pytest.mark.parametrize("tulis", [False, True])
def test_flag_mati_403_tanpa_menyentuh_penulis(monkeypatch, tulis):
    panggil = _pasang(monkeypatch, False)
    with pytest.raises(HTTPException) as e:
        _panggil(tulis)
    assert e.value.status_code == 403 and e.value.detail["code"] == "BANKFEED_AKSI_BELUM_AKTIF" and panggil == []


def test_flag_nyala_diteruskan(monkeypatch):
    panggil = _pasang(monkeypatch, True)
    assert _panggil(False) == {"ok": 1}
    with pytest.raises(HTTPException) as e:
        _panggil(True)
    assert e.value.status_code == 418 and panggil == ["pratinjau", "tulis"]


def test_matikan_menutup_semua_tombol():
    h = TS.matikan({"catat": {"ok": True, "alasan": None}, "lepaskan": {"ok": False, "alasan": "x"}})
    assert all(v == {"ok": False, "alasan": TS.ALASAN_MATI} for v in h.values()) and set(h) == {"catat", "lepaskan"}


def test_daftar_flag_mati_tombol_tertutup():
    import inspect
    from app.services import bankfeed_daftar as BD
    s = inspect.getsource(BD)
    assert "hidup = await TS.aksi_aktif(conn, tid)" in s and "aksi if hidup else TS.matikan(aksi)" in s and "TS.DITINJAU and hidup else []" in s
