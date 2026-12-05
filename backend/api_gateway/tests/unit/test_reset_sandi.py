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
