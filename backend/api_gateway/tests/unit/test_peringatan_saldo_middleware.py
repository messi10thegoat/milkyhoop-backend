"""Butir 26 fase 2: middleware menyuntikkan `peringatan` ke respons pratinjau semua modul; tulis & respons yang sudah memuatnya tak berubah."""
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware.peringatan_saldo_middleware import PeringatanSaldoMiddleware
from app.services import kasbank_tulis as KT
from app.services.bayar_keluar_rencana import Blok


def _app():
    app = FastAPI()
    app.add_middleware(PeringatanSaldoMiddleware)

    def minus():
        KT._kas_minus(Blok(True), {"account_type": "bank", "account_name": "BCA", "saldo": Decimal(100)}, Decimal(500), False)

    @app.post("/api/x/preview")
    async def pv():
        minus()
        return {"blocks": [], "can_proceed": True}

    @app.post("/api/x/aman/preview")
    async def aman():
        return {"blocks": []}

    @app.post("/api/x/kb/preview")
    async def kb():
        minus()
        return {"success": True, "data": {"ok": True, "peringatan": [{"code": "SALDO_MINUS", "message": "sudah"}]}}

    @app.post("/api/expenses/calculate")
    async def calc():
        minus()
        return {"success": True, "blocks": []}

    @app.post("/api/x/tulis")
    async def tulis():
        minus()
        return {"ok": True}

    @app.get("/api/x/preview")
    async def get_pv():
        minus()
        return {"ok": True}

    return TestClient(app)


def test_pratinjau_disuntik_peringatan_saldo_minus():
    d = _app().post("/api/x/preview").json()
    assert d["can_proceed"] is True and [w["code"] for w in d["peringatan"]] == ["SALDO_MINUS"] and "BCA" in d["peringatan"][0]["message"]
    assert "akan menjadi" in d["peringatan"][0]["message"]


def test_calculate_biaya_juga_disuntik():
    assert [w["code"] for w in _app().post("/api/expenses/calculate").json()["peringatan"]] == ["SALDO_MINUS"]


def test_tanpa_minus_respons_tak_berubah():
    assert _app().post("/api/x/aman/preview").json() == {"blocks": []}


def test_kasbank_yang_sudah_memuat_tak_digandakan():
    d = _app().post("/api/x/kb/preview").json()
    assert "peringatan" not in d and d["data"]["peringatan"][0]["message"] == "sudah"


def test_tulis_dan_get_tak_tersentuh():
    c = _app()
    assert c.post("/api/x/tulis").json() == {"ok": True}
    assert c.get("/api/x/preview").json() == {"ok": True}


def test_tak_bocor_antar_request():
    c = _app()
    assert "peringatan" in c.post("/api/x/preview").json()
    assert c.post("/api/x/aman/preview").json() == {"blocks": []}
