"""TIKET-keamanan-kode-kontrol-akun: penguncian login PER AKUN (Redis, bersama antar-worker), bukan hanya per IP."""
import asyncio
import inspect

import pytest
from fastapi import HTTPException

from pathlib import Path
from app.services import kunci_login_akun as K


class _R:
    def __init__(self, mati=False):
        self.d, self.ttl_, self.mati = {}, {}, mati

    def _c(self):
        if self.mati:
            raise ConnectionError("x")

    async def incr(self, k):
        self._c(); self.d[k] = int(self.d.get(k, 0)) + 1; return self.d[k]

    async def expire(self, k, s):
        self.ttl_[k] = s

    async def set(self, k, v, ex=None):
        self.d[k] = v; self.ttl_[k] = ex

    async def delete(self, k):
        self._c(); self.d.pop(k, None); self.ttl_.pop(k, None)

    async def ttl(self, k):
        self._c(); return self.ttl_.get(k, -2) if k in self.d else -2


@pytest.fixture
def r(monkeypatch):
    x = _R()

    async def f():
        return x
    monkeypatch.setattr(K, "_redis", f)
    return x


def _j(c):
    return asyncio.run(c)


def test_terkunci_sesudah_maks_gagal_lintas_ip(r):
    for _ in range(K.MAKS_GAGAL - 1):
        _j(K.gagal("Owner@Contoh.id"))
    _j(K.cek("owner@contoh.id"))  # belum terkunci
    _j(K.gagal(" OWNER@contoh.id "))  # email dinormalkan: satu akun
    with pytest.raises(HTTPException) as e:
        _j(K.cek("owner@contoh.id"))
    assert e.value.status_code == 429 and e.value.detail["error_code"] == "ACCOUNT_LOCKED"
    assert e.value.headers["Retry-After"] == str(K.KUNCI_DTK)
    assert not any("contoh" in k for k in r.d)  # email mentah tak disimpan


def test_sukses_mengosongkan_penghitung(r):
    for _ in range(K.MAKS_GAGAL - 1):
        _j(K.gagal("a@b.id"))
    _j(K.berhasil("a@b.id"))
    _j(K.gagal("a@b.id"))
    _j(K.cek("a@b.id"))


def test_akun_lain_tak_terdampak(r):
    for _ in range(K.MAKS_GAGAL):
        _j(K.gagal("a@b.id"))
    _j(K.cek("c@d.id"))


def test_redis_mati_gagal_terbuka(monkeypatch):
    x = _R(mati=True)

    async def f():
        return x
    monkeypatch.setattr(K, "_redis", f)
    _j(K.gagal("a@b.id")); _j(K.cek("a@b.id")); _j(K.berhasil("a@b.id"))


def test_login_memanggil_pagar_di_tempat_benar():
    t = (Path(__file__).resolve().parents[2] / "app/routers/auth.py").read_text()
    s = t[t.index("async def login_user("):t.index("\n@router", t.index("async def login_user("))]
    assert s.index("KLA.cek(request.email)") < s.index("auth_client.login_user(")
    assert "if _status == status.HTTP_401_UNAUTHORIZED and await KLA.gagal(request.email):" in s
    assert '"akun_dikunci": True' in s and "AuditEventType.FAILED_LOGIN" in s
    assert "await KLA.berhasil(request.email)" in s


def test_gagal_mengembalikan_true_hanya_saat_mengunci(r):
    hasil = [_j(K.gagal("x@y.id")) for _ in range(K.MAKS_GAGAL)]
    assert hasil == [False] * (K.MAKS_GAGAL - 1) + [True]


def test_pagar_hanya_di_login_bukan_jalur_reset_sandi():
    app = Path(__file__).resolve().parents[2] / "app"
    pemakai = sorted(str(f.relative_to(app)) for f in app.rglob("*.py")
                     if "kunci_login_akun" in f.read_text(errors="ignore") and f.name != "kunci_login_akun.py")
    assert pemakai == ["routers/auth.py"], pemakai
    t = (app / "routers/auth.py").read_text()
    assert t.count("KLA.cek(") == 1 and t.count("KLA.gagal(") == 1
