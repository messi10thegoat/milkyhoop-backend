"""BUG-506 (GO MASTER 2 Des): reliable queue pekerja — BLMOVE antre->sewa + lease 15 dtk + ack + penuai ulang SATU kali.
Redis palsu dengan jam terkendali (nol jaringan). Syarat MASTER: hasil sudah masuk -> TIDAK diulang; ulang maks 1 + baris log."""
import asyncio
import json
import logging
import time

import pytest

from app.milkybook.inti import langganan as LG
from app.milkybook.inti.langganan import AntreanRedis


class RedisJam:
    def __init__(self):
        self.d, self.exp, self.t = {}, {}, 1000.0

    def _hidup(self, k):
        if k in self.exp and self.exp[k] <= self.t:
            self.d.pop(k, None); self.exp.pop(k, None)
        return k in self.d

    async def rpush(self, k, v):
        self.d.setdefault(k, []).append(v)

    async def lpush(self, k, v):
        self.d.setdefault(k, []).insert(0, v)

    async def expire(self, k, s):
        pass

    async def blmove(self, src, dst, timeout, a, b):
        if self.d.get(src):
            v = self.d[src].pop(0); self._kosong(src)
            self.d.setdefault(dst, []).append(v)
            return v
        return None

    def _kosong(self, k):   # Redis nyata: daftar kosong = kunci hilang
        if k in self.d and self.d[k] == []:
            del self.d[k]

    async def blpop(self, k, timeout=0):
        if not self.d.get(k):
            return None
        v = (k, self.d[k].pop(0)); self._kosong(k); return v

    async def lrange(self, k, a, b):
        return list(self.d.get(k, []))

    async def lrem(self, k, n, v):
        if v in self.d.get(k, []):
            self.d[k].remove(v); self._kosong(k)

    async def set(self, k, v, ex=None):
        self.d[k] = v
        if ex:
            self.exp[k] = self.t + ex

    async def exists(self, k):
        return 1 if self._hidup(k) else 0


ID = "a" * 32


def _siap(monkeypatch):
    r = RedisJam()
    monkeypatch.setattr(LG.time, "time", lambda: r.t)
    a = AntreanRedis(r)
    return r, a


def _jalan(c):
    return asyncio.run(c)


def test_u1_ambil_ack_tak_diulang(monkeypatch):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 45}))
    t = _jalan(a.ambil(1))
    assert t["id"] == ID and r.d[LG.KUNCI_SEWA_DAFTAR]
    _jalan(a.ack(ID))
    r.t += 20
    assert _jalan(a.tuai()) == 0 and not r.d.get(LG.KUNCI_ANTRE)


def test_u2_tanpa_ack_sewa_habis_diulang_tepat_sekali(monkeypatch, caplog):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 45}))
    _jalan(a.ambil(1))                                   # respons hilang -> tanpa ack
    r.t += 10
    assert _jalan(a.tuai()) == 0                          # sewa masih berlaku
    r.t += 6
    with caplog.at_level(logging.WARNING):
        t2 = _jalan(a.ambil(1))                           # penuai di dalam ambil mengembalikan ke depan antre
    assert t2["id"] == ID and t2["ulang"] == 1
    assert "sewa_ulang id=" + ID in caplog.text


def test_u3_ulang_kedua_dibuang_dan_dicatat(monkeypatch, caplog):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 45}))
    _jalan(a.ambil(1)); r.t += 16
    _jalan(a.ambil(1)); r.t += 16                        # ulang=1 juga tanpa ack
    with caplog.at_level(logging.WARNING):
        assert _jalan(a.tuai()) == 0
    assert not r.d.get(LG.KUNCI_ANTRE) and "sewa_hilang id=" + ID in caplog.text


def test_u4_basi_tak_diulang(monkeypatch):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 20}))
    _jalan(a.ambil(1)); r.t += 25
    assert _jalan(a.tuai()) == 0 and not r.d.get(LG.KUNCI_ANTRE)


def test_u5_ack_idempoten(monkeypatch):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 45}))
    _jalan(a.ambil(1))
    _jalan(a.ack(ID)); _jalan(a.ack(ID))
    assert not r.d.get(LG.KUNCI_SEWA_DAFTAR)


def test_syarat_master_ack_hilang_tapi_hasil_sudah_masuk_tidak_diulang(monkeypatch):
    r, a = _siap(monkeypatch)
    _jalan(a.taruh(ID, {"kedaluwarsa": r.t + 45}))
    _jalan(a.ambil(1))                                   # ack hilang
    _jalan(a.kirim_hasil(ID, {"keluaran": {"teks": "x"}, "galat": None}))
    _jalan(a.tunggu_hasil(ID, 1))                        # penunggu sudah mengambil hasil (daftar hasil kosong lagi)
    r.d.setdefault(LG.KUNCI_SEWA_DAFTAR, []).append(json.dumps({"id": ID, "kedaluwarsa": r.t + 45}))   # sisa sewa yatim
    r.t += 16
    assert _jalan(a.tuai()) == 0 and not r.d.get(LG.KUNCI_ANTRE)   # penanda selesai mencegah ulang


def test_u6_pekerja_ack_sesudah_ambil_gagal_ack_tetap_kerja():
    import threading
    import importlib.util
    import os
    akar = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    spec = importlib.util.spec_from_file_location("pekerja506", os.path.join(akar, "ops", "milkybook_pekerja", "pekerja.py"))
    PK = importlib.util.module_from_spec(spec); spec.loader.exec_module(PK)
    antre = [{"id": ID, "transkrip": "x"}]
    urutan = []

    def kirim(url, token, jalur, badan, batas=35):
        if jalur == "ambil":
            return {"tugas": antre.pop(0) if antre else None}
        urutan.append(jalur)
        if jalur.startswith("ack/"):
            raise ConnectionResetError("ack putus")
        return {"ok": True}

    berhenti = threading.Event()
    th = threading.Thread(target=PK.loop_pekerja, args=(1, "u", "t", "c", berhenti, kirim, lambda t, c: {"keluaran": {"teks": "x"}}))
    th.start(); t0 = time.time()
    while len(urutan) < 2 and time.time() - t0 < 5:
        time.sleep(0.05)
    berhenti.set(); th.join(3)
    assert urutan[:2] == ["ack/" + ID, "hasil/" + ID]
