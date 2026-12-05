"""Lupa/atur ulang sandi (V527, flag reset_sandi_v1): tanpa orakel akun, hanya hash token disimpan, sekali pakai + kedaluwarsa,
sandi bcrypt baru, semua refresh token dicabut, token lama dibatalkan saat minta baru."""
import asyncio
import hashlib
import pathlib

import bcrypt
import pytest
from fastapi import HTTPException

from app.services import reset_sandi as RS

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
MIG = pathlib.Path(__file__).resolve().parents[3] / "migrations"


class Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *e):
        return False


class Conn:
    def __init__(self, user=None, flag=True, token_row=None):
        self.user, self.flag, self.token_row, self.exec, self.hash_baru = user, flag, token_row, [], None

    def transaction(self):
        return Tx()

    async def fetchrow(self, q, *a):
        if 'FROM "User"' in q:
            return self.user
        if "COUNT(*)" in q:
            return getattr(self, "terkini", {"n": 0, "baru": False})
        if "UPDATE password_reset_tokens" in q:
            self.exec.append((q, a))
            return self.token_row
        raise AssertionError(q)

    async def fetchval(self, q, *a):
        if "tenant_features" in q:
            return self.flag
        if 'UPDATE "User"' in q:
            self.hash_baru = a[1]
            return "e@x.id"
        raise AssertionError(q)

    async def execute(self, q, *a):
        self.exec.append((q, a))


def run(x):
    return asyncio.run(x)


def test_minta_token_hanya_hash_disimpan_dan_token_lama_dibatalkan():
    c = Conn(user={"id": "u1", "email": "e@x.id", "t": "kaos"})
    email, tok = run(RS.buat_token(c, " E@X.id ", "1.2.3.4"))
    assert email == "e@x.id" and len(tok) >= 40
    batal, sisip = c.exec
    assert "SET used_at = NOW() WHERE user_id = $1 AND used_at IS NULL" in batal[0]
    assert sisip[1][1] == hashlib.sha256(tok.encode()).hexdigest() and tok not in str(sisip[1])


@pytest.mark.parametrize("user,flag", [(None, True), ({"id": "u", "email": "e", "t": "kaos"}, False), ({"id": "u", "email": "e", "t": None}, True)])
def test_tanpa_akun_atau_flag_mati_tak_ada_token(user, flag):
    c = Conn(user=user, flag=flag)
    assert run(RS.buat_token(c, "e@x.id", None)) is None and not c.exec


def test_atur_ulang_sandi_bcrypt_dan_cabut_refresh():
    c = Conn(token_row={"user_id": "u1"})
    assert run(RS.atur_ulang(c, "TOK", "sandiBaru123")) == ("u1", "e@x.id")
    q, a = c.exec[0]
    assert "used_at IS NULL AND expires_at > NOW()" in q and a[0] == hashlib.sha256(b"TOK").hexdigest()
    assert bcrypt.checkpw(b"sandiBaru123", c.hash_baru.encode())
    assert any("UPDATE refresh_tokens SET revoked_at = NOW() WHERE user_id = $1" in x[0] for x in c.exec)


def test_token_tak_sah_dan_sandi_pendek_ditolak():
    with pytest.raises(HTTPException) as e:
        run(RS.atur_ulang(Conn(token_row=None), "TOK", "sandiBaru123"))
    assert e.value.status_code == 400 and e.value.detail["error_code"] == "RESET_TOKEN_TIDAK_SAH"
    c = Conn(token_row={"user_id": "u1"})
    with pytest.raises(HTTPException) as e:
        run(RS.atur_ulang(c, "TOK", "pendek"))
    assert e.value.status_code == 422 and not c.exec                 # token tak terbakar oleh sandi tak sah


def test_rute_jawaban_seragam_publik_dan_migrasi():
    r = (APP / "routers" / "auth.py").read_text()
    i = r.index("async def lupa_sandi(")
    blok = r[i:r.index("@router.", i)]
    assert blok.count("return AuthResponse(") == 1 and "RS.PESAN_UMUM" in blok        # satu jawaban untuk semua kasus
    j = r.index("async def atur_ulang_sandi(")
    blok2 = r[j:r.index("@router.", j)]
    assert "session_manager.revoke_all(user_id)" in blok2 and "KLA.berhasil(email)" in blok2
    am = (APP / "middleware" / "auth_middleware.py").read_text()
    assert '"/api/auth/forgot-password"' in am and '"/api/auth/reset-password"' in am
    rl = (APP / "middleware" / "rate_limit_middleware.py").read_text()
    assert '"/api/auth/forgot-password"' in rl and '"/api/auth/reset-password"' in rl
    sql = (MIG / "V527__password_reset_tokens.sql").read_text()
    assert "token_hash  TEXT NOT NULL UNIQUE" in sql and "DROP" not in sql
    assert "DROP TABLE IF EXISTS password_reset_tokens" in (MIG / "V527__password_reset_tokens_ROLLBACK.sql").read_text()


@pytest.mark.parametrize("terkini", [{"n": 1, "baru": True}, {"n": RS.MAKS_PER_JAM, "baru": False}])
def test_batas_per_akun_jeda_dan_kuota_jam(terkini):
    c = Conn(user={"id": "u1", "email": "e@x.id", "t": "kaos"})
    c.terkini = terkini
    assert run(RS.buat_token(c, "e@x.id", None)) is None and not c.exec      # tanpa token, tanpa email


def test_ember_laju_auth_10_per_menit_lalu_429(monkeypatch):
    import os
    os.environ.setdefault("OPENAI_API_KEY", "sk-boneka-unit-test-tanpa-jaringan")
    from app.middleware import rate_limit_middleware as RL
    monkeypatch.setattr(RL.settings, "RATE_LIMIT_AUTH_REQUESTS", 10)
    monkeypatch.setattr(RL.settings, "RATE_LIMIT_AUTH_WINDOW", 60)
    rl = RL.RateLimitMiddleware.__new__(RL.RateLimitMiddleware)
    src = (APP / "middleware" / "rate_limit_middleware.py").read_text()
    blok = src[src.index("self.auth_paths = {"):src.index("}", src.index("self.auth_paths = {"))]
    rl.auth_paths = {x for x in __import__("re").findall(r'"(/api/[^"]+)"', blok)}
    rl._redis_limiter, rl._memory_limiter = None, RL.InMemoryRateLimiter()
    for i, p in enumerate(("/api/auth/forgot-password", "/api/auth/reset-password", "/api/auth/login/mfa")):
        assert rl._bucket(p, "POST") == "auth" and rl._get_limits(p, "POST") == (10, 60)

        async def jalan():
            return [(await rl._check_rate_limit(f"ip:9.9.9.{i}", p, "POST"))[0] for _ in range(11)]
        hasil = asyncio.run(jalan())
        assert hasil[:10] == [False] * 10 and hasil[10] is True          # permintaan ke-11 = 429


def test_tautan_email_dari_base_url_konfigurasi_bukan_host_header(monkeypatch):
    import os
    os.environ.setdefault("OPENAI_API_KEY", "sk-boneka-unit-test-tanpa-jaringan")
    from app.routers import auth as A
    from app.services import email_service as ES
    tautan = []

    async def buat(conn, email, ip):
        return ("e@x.id", "TOKX")

    async def kirim(email, link):
        tautan.append(link)

    async def audit(**kw):
        pass

    class P:
        def acquire(self):
            class C:
                async def __aenter__(s):
                    return None

                async def __aexit__(s, *e):
                    return False
            return C()

    async def pool():
        return P()
    monkeypatch.setattr(RS, "buat_token", buat)
    monkeypatch.setattr(ES, "send_password_reset_email", kirim)
    monkeypatch.setattr(ES, "FRONTEND_URL", "https://milkyhoop.com")
    monkeypatch.setattr(A, "get_pool", pool)
    monkeypatch.setattr(A, "log_auth_event", audit)
    monkeypatch.setattr(A, "get_client_ip", lambda r: "1.2.3.4")

    class Req:
        headers = {"host": "evil.example", "Host": "evil.example", "X-Forwarded-Host": "evil.example", "user-agent": "x"}
        base_url = "https://evil.example/"
        url = "https://evil.example/api/auth/forgot-password"
    r = asyncio.run(A.lupa_sandi(A.LupaSandiRequest(email="e@x.id"), Req()))
    assert r.message == RS.PESAN_UMUM and tautan == ["https://milkyhoop.com/reset-sandi?token=TOKX"]
