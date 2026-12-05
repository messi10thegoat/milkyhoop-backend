"""MFA saat login (flag mfa_login_v1): token ditahan sampai kode benar, sekali pakai, 5 salah = buang, Redis mati = gagal-tertutup."""
import asyncio
import hashlib
import pathlib

import pyotp
import pytest
from fastapi import HTTPException

from app.services import mfa_login as M

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


class Redis:
    def __init__(self):
        self.d = {}

    async def set(self, k, v, ex=None):
        self.d[k] = v

    async def get(self, k):
        return self.d.get(k)

    async def delete(self, k):
        return 1 if self.d.pop(k, None) is not None else 0

    async def ttl(self, k):
        return 200


class Conn:
    def __init__(self, row, flag=True):
        self.row, self.flag, self.exec = row, flag, []

    async def fetchval(self, q, *a):
        return self.flag

    async def fetchrow(self, q, *a):
        return self.row

    async def execute(self, q, *a):
        self.exec.append((q, a))


class Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class Ctx:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return Ctx()


def _pasang(monkeypatch, row, flag=True, redis=None):
    c = Conn(row, flag)
    r = redis or Redis()

    async def pool():
        return Pool(c)

    async def rds():
        return r
    monkeypatch.setattr(M, "_pool", pool)
    monkeypatch.setattr(M, "_redis", rds)
    return c, r


def run(x):
    return asyncio.get_event_loop().run_until_complete(x) if False else asyncio.run(x)


def test_wajib_hanya_bila_flag_dan_mfa_aktif(monkeypatch):
    _pasang(monkeypatch, {"on_": True, "s": "ABC"})
    assert run(M.wajib("u", "t")) is True
    _pasang(monkeypatch, {"on_": True, "s": "ABC"}, flag=False)
    assert run(M.wajib("u", "t")) is False
    _pasang(monkeypatch, {"on_": False, "s": "ABC"})
    assert run(M.wajib("u", "t")) is False
    _pasang(monkeypatch, None)
    assert run(M.wajib("u", "t")) is False


def test_kode_totp_benar_salah_dan_cadangan_dibakar_sekali(monkeypatch):
    s = pyotp.random_base32()
    h = hashlib.sha256(b"ABCD1234").hexdigest()
    c, _ = _pasang(monkeypatch, {"s": s, "b": [h, "x"]})
    assert run(M.cek_kode("u", pyotp.TOTP(s).now())) == "totp"
    assert run(M.cek_kode("u", "000000" if pyotp.TOTP(s).now() != "000000" else "111111")) is None
    assert run(M.cek_kode("u", "abcd-1234")) == "cadangan"
    assert c.exec[-1][1][1] == [None, "x"]          # kode cadangan dibakar


def test_token_sekali_pakai_dan_lima_salah_dibuang(monkeypatch):
    _, r = _pasang(monkeypatch, {})
    tok = run(M.simpan_tunda({"result": {"user_id": "u"}}))
    d = run(M.ambil(tok))
    assert d["salah"] == 0 and "password" not in str(d)
    for i in range(4):
        assert run(M.catat_salah(tok, d)) == M.MAKS_SALAH - 1 - i
    assert run(M.catat_salah(tok, d)) == 0
    with pytest.raises(HTTPException) as e:
        run(M.ambil(tok))
    assert e.value.status_code == 401
    tok2 = run(M.simpan_tunda({"result": {}}))
    assert run(M.pakai(tok2)) is True and run(M.pakai(tok2)) is False   # balapan: hanya satu yang menang


def test_redis_mati_gagal_tertutup(monkeypatch):
    async def mati():
        raise ConnectionError("x")
    monkeypatch.setattr(M, "_redis", mati)
    with pytest.raises(HTTPException) as e:
        run(M.simpan_tunda({}))
    assert e.value.status_code == 503


def test_login_menahan_token_sebelum_menyelesaikan_dan_rute_publik():
    r = (APP / "routers" / "auth.py").read_text()
    i = r.index("async def login_user(")
    blok = r[i:r.index("@router.post", i)]
    assert blok.index("MFAL.wajib(") < blok.index("return await _selesaikan_login(")
    assert "access_token" not in blok[blok.index("MFAL.wajib("):blok.index("return await _selesaikan_login(")]
    assert 'model_dump(exclude={"password"})' in blok
    j = r.index("async def login_mfa(")
    mfa = r[j:r.index("@router.", j)]
    assert mfa.index("MFAL.cek_kode(") < mfa.index("MFAL.pakai(") < mfa.index("_selesaikan_login(")
    assert '"/api/auth/login/mfa"' in (APP / "middleware" / "auth_middleware.py").read_text()
    assert '"/api/auth/login/mfa"' in (APP / "middleware" / "rate_limit_middleware.py").read_text()
