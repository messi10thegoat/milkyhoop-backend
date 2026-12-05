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


# ---------- jalur login LAMA (flag mfa_login_v1 MATI) — syarat GO MASTER: perilaku tak berubah ----------
import os  # noqa: E402
os.environ.setdefault("OPENAI_API_KEY", "sk-boneka-unit-test-tanpa-jaringan")


def _login_rig(monkeypatch, hasil, wajib=False):
    from app.routers import auth as A
    catat = {"selesai": [], "gagal": 0, "berhasil": 0, "wajib": 0, "audit": []}

    class Klien:
        async def login_user(self, **kw):
            return dict(hasil)

        async def disconnect(self):
            pass

    async def cek(email):
        pass

    async def gagal(email):
        catat["gagal"] += 1
        return False

    async def berhasil(email):
        catat["berhasil"] += 1

    async def wj(u, t):
        catat["wajib"] += 1
        return wajib

    async def selesai(result, request, http_request, device_id, device_type):
        catat["selesai"].append(result)
        return A.AuthResponse(success=True, message="Login successful", data={"access_token": result["access_token"]})

    async def audit(**kw):
        catat["audit"].append(kw.get("error_message"))
    monkeypatch.setattr(A, "auth_client", Klien())
    monkeypatch.setattr(A.KLA, "cek", cek)
    monkeypatch.setattr(A.KLA, "gagal", gagal)
    monkeypatch.setattr(A.KLA, "berhasil", berhasil)
    monkeypatch.setattr(A.MFAL, "wajib", wj)
    monkeypatch.setattr(A, "_selesaikan_login", selesai)
    monkeypatch.setattr(A, "log_auth_event", audit)
    monkeypatch.setattr(A, "get_client_ip", lambda r: "1.2.3.4")
    return A, catat


class _Req:
    headers = {"User-Agent": "x", "user-agent": "x"}
    client = None


def test_login_flag_mati_sukses_lewat_jalur_lama(monkeypatch):
    A, c = _login_rig(monkeypatch, {"success": True, "user_id": "u", "tenant_id": "t", "access_token": "AT", "refresh_token": "RT", "email": "e"})
    r = run(A.login_user(A.LoginRequest(email="e@x.id", password="p"), _Req()))
    assert r.data["access_token"] == "AT" and len(c["selesai"]) == 1 and c["berhasil"] == 1 and c["wajib"] == 1


def test_login_flag_mati_sandi_salah_401_dan_hitung_kunci(monkeypatch):
    A, c = _login_rig(monkeypatch, {"success": False, "message": "Invalid email or password"})
    with pytest.raises(HTTPException) as e:
        run(A.login_user(A.LoginRequest(email="e@x.id", password="salah"), _Req()))
    assert e.value.status_code == 401 and e.value.detail["error_code"] == "INVALID_CREDENTIALS"
    assert c["gagal"] == 1 and c["wajib"] == 0 and not c["selesai"]       # MFA tak disentuh saat sandi salah


def test_login_akun_terkunci_429_sebelum_sandi(monkeypatch):
    A, c = _login_rig(monkeypatch, {"success": True})

    async def terkunci(email):
        raise A.KLA.galat_terkunci(60)
    monkeypatch.setattr(A.KLA, "cek", terkunci)
    with pytest.raises(HTTPException) as e:
        run(A.login_user(A.LoginRequest(email="e@x.id", password="p"), _Req()))
    assert e.value.status_code == 429 and not c["selesai"] and c["wajib"] == 0


def test_login_flag_nyala_tahan_token(monkeypatch):
    A, c = _login_rig(monkeypatch, {"success": True, "user_id": "u", "tenant_id": "t", "access_token": "AT", "refresh_token": "RT", "email": "e"}, wajib=True)

    async def simpan(d):
        assert "password" not in d["login"]
        return "TOK"
    monkeypatch.setattr(A.MFAL, "simpan_tunda", simpan)
    r = run(A.login_user(A.LoginRequest(email="e@x.id", password="p"), _Req()))
    assert r.message == "MFA_REQUIRED" and r.data["mfa_token"] == "TOK" and "access_token" not in r.data and not c["selesai"]
