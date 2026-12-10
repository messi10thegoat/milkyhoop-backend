"""B4: ember laju auth (flag gelap AUTH_LAJU_V1) -- signup 5/mnt+20/jam, google 10/mnt, undangan 10/mnt per IP; 429 + Retry-After + badan berkode.
IP = X-Real-IP saja (nginx); XFF/CF-Connecting-IP kiriman klien diabaikan; login tak berubah; flag mati = perilaku lama persis."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.middleware import rate_limit_middleware as RLM
from app.services import auth_laju as AL

SIGNUP, GOOGLE, UNDANGAN, LOGIN = "/api/auth/signup/register", "/api/auth/google", "/api/invite/tok123/accept", "/api/auth/login"


def _klien(monkeypatch, flag=True):
    monkeypatch.setattr(settings, "AUTH_LAJU_V1", flag)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 100000)   # ember tulis umum dilonggarkan: yang diuji hanya ember laju
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_REQUESTS", 100000)
    monkeypatch.setattr(RLM.RateLimitMiddleware, "_initialized", True)
    monkeypatch.setattr(RLM.RateLimitMiddleware, "_redis_limiter", None)
    monkeypatch.setattr(RLM.RateLimitMiddleware, "_memory_limiter", RLM.InMemoryRateLimiter())
    app = FastAPI()
    app.add_middleware(RLM.RateLimitMiddleware)
    for p in (SIGNUP, GOOGLE, UNDANGAN, LOGIN, "/api/auth/signup/resend-code", "/api/auth/signup/verify-code"):
        app.add_api_route(p, lambda: {"ok": True}, methods=["POST"])
    return TestClient(app)


def _tembak(c, path, n, ip="1.1.1.1", **h):
    return [c.post(path, headers={"X-Real-IP": ip, **h}).status_code for _ in range(n)]


def test_signup_batas_5_per_menit_lalu_429_berkode_dan_retry_after(monkeypatch):
    c = _klien(monkeypatch)
    assert _tembak(c, SIGNUP, 5) == [200] * 5
    r = c.post(SIGNUP, headers={"X-Real-IP": "1.1.1.1"})
    j = r.json()
    assert r.status_code == 429 and j["code"] == "AUTH_LAJU" and j["bucket"] == "signup"
    assert int(r.headers["Retry-After"]) >= 1 and j["retry_after"] == int(r.headers["Retry-After"])
    assert "Terlalu banyak percobaan daftar" in j["message"] and "detik" in j["message"]


def test_register_dan_resend_code_berbagi_anggaran_signup(monkeypatch):
    c = _klien(monkeypatch)
    assert _tembak(c, SIGNUP, 3) == [200] * 3 and _tembak(c, "/api/auth/signup/resend-code", 2) == [200] * 2
    assert _tembak(c, "/api/auth/signup/resend-code", 1) == [429]


def test_google_dan_undangan_10_per_menit(monkeypatch):
    c = _klien(monkeypatch)
    assert _tembak(c, GOOGLE, 10) == [200] * 10 and _tembak(c, GOOGLE, 1) == [429]
    assert _tembak(c, UNDANGAN, 10) == [200] * 10 and _tembak(c, UNDANGAN, 1) == [429]


def test_dua_ip_berbeda_tak_saling_menahan(monkeypatch):
    c = _klien(monkeypatch)
    assert _tembak(c, SIGNUP, 6, ip="1.1.1.1")[-1] == 429
    assert _tembak(c, SIGNUP, 5, ip="2.2.2.2") == [200] * 5


def test_header_palsu_tak_dipercaya_kunci_hanya_x_real_ip(monkeypatch):
    c = _klien(monkeypatch)
    # penyerang memutar XFF / CF-Connecting-IP palsu tetapi X-Real-IP (ditulis nginx) tetap -> TETAP ditahan
    kode = [c.post(SIGNUP, headers={"X-Real-IP": "9.9.9.9", "X-Forwarded-For": f"10.0.0.{i}", "CF-Connecting-IP": f"11.0.0.{i}"}).status_code for i in range(6)]
    assert kode == [200] * 5 + [429]
    # dan korban tak terkunci oleh XFF yang menyebut IP-nya
    assert c.post(SIGNUP, headers={"X-Real-IP": "8.8.8.8", "X-Forwarded-For": "9.9.9.9"}).status_code == 200


def test_login_dan_verify_code_tak_berubah(monkeypatch):
    c = _klien(monkeypatch)
    assert _tembak(c, LOGIN, 30) == [200] * 30
    assert _tembak(c, "/api/auth/signup/verify-code", 30) == [200] * 30
    assert AL.aturan_untuk(LOGIN, "POST") == [] and AL.aturan_untuk("/api/auth/signup/verify-code", "POST") == []


def test_flag_mati_perilaku_lama_persis(monkeypatch):
    c = _klien(monkeypatch, flag=False)
    assert _tembak(c, SIGNUP, 30) == [200] * 30 and _tembak(c, GOOGLE, 30) == [200] * 30 and _tembak(c, UNDANGAN, 30) == [200] * 30


def test_signup_batas_20_per_jam(monkeypatch):
    c = _klien(monkeypatch)
    t = {"now": 1_000_000.0}
    monkeypatch.setattr(RLM.time, "time", lambda: t["now"])
    hasil = []
    for menit in range(7):          # 4/menit x 7 menit = 28 percobaan; per-menit (5) tak terlampaui, per-jam (20) terlampaui
        for _ in range(4):
            hasil.append(c.post(SIGNUP, headers={"X-Real-IP": "3.3.3.3"}).status_code)
        t["now"] += 61
    assert hasil[:20] == [200] * 20 and hasil[20] == 429


def test_hanya_metode_post_dan_jalur_tepat():
    assert AL.aturan_untuk(SIGNUP, "GET") == [] and AL.aturan_untuk("/api/auth/signup/register/x", "POST") == []
    assert [a[0] for a in AL.aturan_untuk(SIGNUP, "POST")] == ["signup", "signup"]
