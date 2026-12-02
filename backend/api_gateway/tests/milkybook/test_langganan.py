"""Mode LANGGANAN (pekerja Mac) — putusan pemilik LANGSUNG 1 Des 2026; kontrak rantai/KONTRAK-milkybook-langganan-mac-20261201.md (GO MASTER).
Mac = model saja; loop/pagar di server. Nol HTTP/LLM/Redis (antrean palsu)."""
import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.milkybook.inti import aliran
from app.milkybook.inti import langganan as LG
from app.milkybook.inti.audit import AuditMemori
from app.milkybook.inti.model import GalatModel
from app.milkybook.inti.putaran import PESAN_GALAT_MODEL, Putaran, Sesi
from app.milkybook.inti.registri import Registri
from app.milkybook.inti.router import buat_router
from app.milkybook.paket import semua

from .conftest import BEPalsu, izin_semua

TOKEN = "tok-uji-" + "x" * 24


class AntreanPalsu:
    """Pekerja Mac palsu: `jawab(tugas)` -> hasil (dict) | None (diam = lambat)."""

    def __init__(self, jawab=None, detak=True, jam=1000.0, cli_ok=True):
        self.jawab, self.tugas, self.jam = jawab, [], jam
        self.d = {"t": jam, "cli_ok": cli_ok, "cli": "2.1.333"} if detak else None
        self.hasil = {}

    async def detak_terakhir(self):
        return self.d

    async def detak(self, info):
        self.d = {**info, "t": self.jam}

    async def taruh(self, id_, tugas):
        self.tugas.append({"id": id_, **tugas})
        if self.jawab:
            h = self.jawab(tugas)
            if h is not None:
                self.hasil[id_] = h

    async def ambil(self, tunggu):
        return self.tugas.pop(0) if self.tugas else None

    async def ack(self, id_):   # BUG-506
        self.diack = getattr(self, "diack", []) + [id_]

    async def kirim_hasil(self, id_, hasil):
        self.hasil[id_] = hasil

    async def tunggu_hasil(self, id_, detik):
        return self.hasil.get(id_)


def _pem(antrean, jam=1000.0):
    return LG.PemanggilLangganan(antrean, model="sonnet", jam=lambda: jam)


def _panggil(p, messages=None, tools=None):
    return asyncio.run(p(system=[{"type": "text", "text": "SISTEM"}], messages=messages or [{"role": "user", "content": "halo"}],
                         tools=tools or [{"name": "cari_vendor", "description": "Cari", "input_schema": {"type": "object"}}]))


def test_mac_mati_galat_segera_tanpa_tugas():
    a = AntreanPalsu(detak=False)
    with pytest.raises(GalatModel) as g:
        _panggil(_pem(a))
    assert g.value.jenis == "mac_mati" and a.tugas == []
    a2 = AntreanPalsu(jam=1000.0)
    with pytest.raises(GalatModel) as g2:
        _panggil(_pem(a2, jam=1000.0 + LG.BATAS_DETAK_DTK + 1))                          # detak basi
    assert g2.value.jenis == "mac_mati"
    assert "mati atau tidur" in PESAN_GALAT_MODEL["mac_mati"]


def test_keluaran_jadi_tool_use_dan_teks():
    a = AntreanPalsu(lambda t: {"keluaran": {"teks": "Saya cari dulu.", "panggil": [{"nama": "cari_vendor", "masukan": {"search": "Benang"}}]}})
    h = _panggil(_pem(a))
    assert h.stop_reason == "tool_use" and h.teks == "Saya cari dulu."
    assert [(c.nama, c.masukan) for c in h.tool_calls] == [("cari_vendor", {"search": "Benang"})]
    t = a.tugas[0]
    assert "SISTEM" in t["system"] and "Protokol pekerja" in t["system"] and t["alat"][0]["nama"] == "cari_vendor"
    assert t["skema_keluaran"] == LG.SKEMA_KELUARAN and t["kedaluwarsa"] == 1000.0 + LG.BATAS_LANGKAH_DTK


def test_lambat_rusak_dan_galat_pekerja():
    with pytest.raises(GalatModel) as g:
        _panggil(_pem(AntreanPalsu(lambda t: None)))
    assert g.value.jenis == "mac_lambat"
    with pytest.raises(GalatModel) as g:
        _panggil(_pem(AntreanPalsu(lambda t: {"keluaran": "bukan json objek"})))
    assert g.value.jenis == "lain"
    with pytest.raises(GalatModel) as g:
        _panggil(_pem(AntreanPalsu(lambda t: {"galat": "claude -p rc=1"})))
    assert g.value.jenis == "lain"


def test_transkrip_berkas_hanya_di_tugas_dan_alur_tool():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "[lampiran_id: ab · n.pdf]"},
                                         {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "UERG"}},
                                         {"type": "text", "text": "catat"}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "rahasia"}, {"type": "tool_use", "id": "tu1", "name": "cari_vendor", "input": {"search": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "[]", "is_error": False}]}]
    teks, berkas = LG.transkrip(msgs)
    assert berkas == [{"nama": "berkas-1.pdf", "jenis": "application/pdf", "data_b64": "UERG"}]
    assert "berkas-1.pdf" in teks and "[Asisten memanggil cari_vendor id=tu1]" in teks and "[hasil tool id=tu1]" in teks
    assert "rahasia" not in teks


def test_cek_otentikasi():
    assert asyncio.run(_pem(AntreanPalsu()).cek_otentikasi()) == "ok"
    assert asyncio.run(_pem(AntreanPalsu(detak=False)).cek_otentikasi()) == "galat:mac_mati"
    assert asyncio.run(_pem(AntreanPalsu(cli_ok=False)).cek_otentikasi()).startswith("galat:cli:")


def test_putaran_mode_langganan_progres_langkah_dan_mac_mati_jujur():
    a = AntreanPalsu(lambda t: {"keluaran": {"teks": "Halo, ada yang bisa dibantu?", "panggil": []}})
    p = Putaran(Registri(semua()), _pem(a), AuditMemori())
    s = Sesi("sL", "kaos-biru-konveksi", "u1")
    al = aliran.Aliran()
    tok = aliran.pasang(al)
    try:
        ev = asyncio.run(p.giliran(s, "halo", BEPalsu({}), izin_semua))
    finally:
        aliran.lepas(tok)
    langkah = [e for e in al._rujukan if e.get("jenis") == "langkah" and e.get("nama") == "model"]
    assert [e["status"] for e in langkah] == ["mulai", "selesai"] and langkah[0]["label"] == "Berpikir (langkah 1)"
    assert any(e.get("jenis") == "teks" and "Halo" in e.get("teks", "") for e in ev)
    p2 = Putaran(Registri(semua()), _pem(AntreanPalsu(detak=False)), AuditMemori())
    ev2 = asyncio.run(p2.giliran(Sesi("sM", "kaos-biru-konveksi", "u1"), "halo", BEPalsu({}), izin_semua))
    assert any(e.get("kode") == "model_mac_mati" and e.get("pesan") == PESAN_GALAT_MODEL["mac_mati"] for e in ev2)


# ---------------------------------------------------------------- rute MESIN
def _app_mesin(antrean, token=TOKEN):
    app = FastAPI()
    app.include_router(buat_router(lambda: None, None, app_fn=lambda: app, izin_fn_untuk=lambda u: izin_semua,
                                   flag_fn=None, hari_ini_fn=None, antrean_fn=lambda: antrean, token_pekerja_fn=lambda: token),
                       prefix="/api/milkybook")
    return TestClient(app)


def test_rute_mesin_token_wajib_dan_alur_ambil_hasil():
    a = AntreanPalsu()
    c = _app_mesin(a)
    assert c.post("/api/milkybook/pekerja/detak", json={"cli_ok": True}).status_code == 401                   # tanpa token
    assert c.post("/api/milkybook/pekerja/detak", json={}, headers={"X-Pekerja-Token": TOKEN + "x"}).status_code == 401
    h = {"X-Pekerja-Token": TOKEN}
    assert c.post("/api/milkybook/pekerja/detak", json={"cli_ok": True, "cli": "2.1.333"}, headers=h).json() == {"ok": True}
    assert a.d["cli_ok"] is True
    a.tugas.append({"id": "a" * 32, "transkrip": "x"})
    assert c.post("/api/milkybook/pekerja/ambil", headers=h).json()["tugas"]["id"] == "a" * 32
    assert c.post("/api/milkybook/pekerja/hasil/" + "b" * 32, json={"keluaran": {"teks": "ok", "panggil": []}}, headers=h).json() == {"ok": True}
    assert a.hasil["b" * 32]["keluaran"]["teks"] == "ok"
    assert c.post("/api/milkybook/pekerja/hasil/zzz", json={}, headers=h).status_code == 422


def test_bug506_rute_ack_token_wajib_id_32hex_dan_regex_berjangkar():
    import re
    from app.middleware import permission_middleware as PM
    a = AntreanPalsu()
    c = _app_mesin(a)
    assert c.post("/api/milkybook/pekerja/ack/" + "a" * 32).status_code == 401                               # tanpa token
    assert c.post("/api/milkybook/pekerja/ack/" + "a" * 32, headers={"X-Pekerja-Token": TOKEN + "x"}).status_code == 401
    h = {"X-Pekerja-Token": TOKEN}
    assert c.post("/api/milkybook/pekerja/ack/zzz", headers=h).status_code == 422                           # id bukan 32-hex
    assert c.post("/api/milkybook/pekerja/ack/" + "A" * 32, headers=h).status_code == 422
    assert c.post("/api/milkybook/pekerja/ack/" + "a" * 32, headers=h).json() == {"ok": True} and a.diack == ["a" * 32]
    assert _app_mesin(AntreanPalsu(), token="").post("/api/milkybook/pekerja/ack/" + "a" * 32, headers={"X-Pekerja-Token": ""}).status_code == 404
    pola = r"^/api/milkybook/pekerja/(ambil|detak|hasil/[^/]+|ack/[^/]+)$"
    assert pola in PM.SKIP_PATTERNS and pola in [p for p, _ in PM.WRITE_EXEMPT]
    for j in ("/api/milkybook/pekerja/ack", "/api/milkybook/pekerja/ack/a/b", "/x/api/milkybook/pekerja/ack/a", "/api/milkybook/pekerja/ack/a/", "/api/milkybook/sesi/ack/a"):
        assert not re.match(pola, j), j                                                                       # berjangkar: tak menangkap rute lain


def test_rute_mesin_mati_tanpa_token_terpasang_dan_banding_waktu_konstan():
    assert _app_mesin(AntreanPalsu(), token="").post("/api/milkybook/pekerja/ambil", headers={"X-Pekerja-Token": ""}).status_code == 404
    import inspect
    import app.milkybook.inti.router as R
    src = inspect.getsource(R)
    assert "if not hmac.compare_digest(diberi.encode(), token.encode()):" in src         # banding WAKTU-KONSTAN = satu-satunya pemeriksa
    assert "diberi != token" not in src and "diberi == token" not in src
