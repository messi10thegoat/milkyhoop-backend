"""Pekerja Mac MilkyBook (backend/api_gateway/ops/milkybook_pekerja/pekerja.py): dir sementara DIHAPUS, log TANPA isi pengguna (syarat MASTER 1 Des)."""
import importlib.util
import io
import json
import os
import contextlib

AKAR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_spec = importlib.util.spec_from_file_location("pekerja", os.path.join(AKAR, "ops", "milkybook_pekerja", "pekerja.py"))
PK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(PK)

RAHASIA = "UJI-RAHASIA-PENGGUNA-CV-Benang-Jaya-0812"
TUGAS = {"id": "a" * 32, "system": "s", "alat": [], "transkrip": f"[Pengguna] {RAHASIA}", "model": "sonnet",
         "berkas": [{"nama": "berkas-1.pdf", "jenis": "application/pdf", "data_b64": "JVBERi0xLjc="}], "skema_keluaran": {}}


def test_dir_sementara_dihapus_ok_galat_dan_pengecualian(tmp_path):
    dilihat = []

    def jalan_ok(claude, tugas, cwd):
        dilihat.append(sorted(os.listdir(cwd)))
        assert open(os.path.join(cwd, "berkas-1.pdf"), "rb").read().startswith(b"%PDF")
        return {"keluaran": {"teks": "ok", "panggil": []}}

    assert PK.kerjakan(TUGAS, "claude", jalan_ok, dasar_tmp=str(tmp_path)) == {"keluaran": {"teks": "ok", "panggil": []}}
    assert dilihat == [["berkas-1.pdf"]] and os.listdir(tmp_path) == []
    def jalan_meledak(claude, tugas, cwd):
        raise RuntimeError("x")
    assert "galat" in PK.kerjakan(TUGAS, "claude", jalan_meledak, dasar_tmp=str(tmp_path)) and os.listdir(tmp_path) == []


def test_log_tanpa_isi_pengguna():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        PK.log(peristiwa="tugas", id=TUGAS["id"], durasi_ms=5, status="ok", ukuran=len(json.dumps(TUGAS)),
               transkrip=TUGAS["transkrip"], teks=RAHASIA, berkas=TUGAS["berkas"])
    keluar = buf.getvalue()
    assert RAHASIA not in keluar and "JVBERi0" not in keluar and TUGAS["id"] in keluar


def test_claude_tanpa_simpan_sesi_dan_hanya_read(tmp_path, monkeypatch):
    tangkap = {}

    class R:
        returncode, stdout, stderr = 0, json.dumps({"is_error": False, "structured_output": {"teks": "", "panggil": []}}), ""

    def palsu_run(arg, **kw):
        tangkap["arg"], tangkap["kw"] = arg, kw
        return R()
    monkeypatch.setattr(PK.subprocess, "run", palsu_run)
    assert PK.jalankan_claude("claude", TUGAS, str(tmp_path)) == {"keluaran": {"teks": "", "panggil": []}}
    a = tangkap["arg"]
    assert "--no-session-persistence" in a and a[a.index("--tools") + 1] == "Read" and tangkap["kw"]["cwd"] == str(tmp_path)
    assert RAHASIA in tangkap["kw"]["input"] and RAHASIA not in " ".join(a)            # isi lewat stdin, bukan argumen proses



def test_paralel_tiga_slot_mengerjakan_bersamaan():
    import threading
    import time
    antre = [{"id": f"{i:032x}", "transkrip": "x"} for i in range(3)]
    kunci = threading.Lock()
    hasil, aktif, puncak = {}, [0], [0]

    def kirim_palsu(url, token, jalur, badan, batas=35):
        with kunci:
            if jalur == "ambil":
                return {"tugas": antre.pop(0) if antre else None}
            if jalur.startswith("ack/"):   # BUG-506: ack bukan hasil
                return {"ok": True}
            hasil[jalur] = badan
            return {"ok": True}

    def kerjakan_palsu(t, claude):
        with kunci:
            aktif[0] += 1
            puncak[0] = max(puncak[0], aktif[0])
        time.sleep(0.4)
        with kunci:
            aktif[0] -= 1
        return {"keluaran": {"teks": t["id"], "panggil": []}}

    berhenti = threading.Event()
    th = [threading.Thread(target=PK.loop_pekerja, args=(i + 1, "u", "t", "c", berhenti, kirim_palsu, kerjakan_palsu)) for i in range(3)]
    t0 = time.time()
    for x in th:
        x.start()
    while len(hasil) < 3 and time.time() - t0 < 3:
        time.sleep(0.02)
    berhenti.set()
    for x in th:
        x.join(2)
    assert len(hasil) == 3 and puncak[0] == 3                                    # 3 tugas, dikerjakan BERSAMAAN
    assert {b["keluaran"]["teks"] for b in hasil.values()} == {f"{i:032x}" for i in range(3)}   # tiap tugas tepat sekali


def test_jumlah_paralel_dibatasi():
    assert PK.jumlah_paralel({}) == 3 and PK.jumlah_paralel({"PEKERJA_PARALEL": "5"}) == 5
    assert PK.jumlah_paralel({"PEKERJA_PARALEL": "99"}) == PK.MAKS_PARALEL and PK.jumlah_paralel({"PEKERJA_PARALEL": "0"}) == 1
    assert PK.jumlah_paralel({"PEKERJA_PARALEL": "x"}) == 1



# ---------------------------------------------------------------- BUG-505: kirim hasil diulang (putus saat restart BE / SWAP FE)
def _kirim_putus(n_putus, catat):
    def kirim(url, token, jalur, badan, batas=35):
        catat.append((jalur, batas))
        if len(catat) <= n_putus:
            raise ConnectionResetError("putus")
        return {"ok": True}
    return kirim


def _log_tangkap(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn()
    return r, [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]


def test_bug505_putus_satu_dua_kali_hasil_tetap_tiba():
    for n in (1, 2):
        catat, tidur = [], []
        ok, log = _log_tangkap(lambda: PK.kirim_hasil_ulang(_kirim_putus(n, catat), "u", "t", "a" * 32, {"keluaran": {}}, 1, tidur=tidur.append))
        assert ok and len(catat) == n + 1 and tidur == list(PK.UNDUR_HASIL[:n])
        assert [x["peristiwa"] for x in log] == ["hasil_ulang"] * n and all(b == PK.BATAS_HASIL_DTK for _j, b in catat)


def test_bug505_putus_terus_galat_jujur_dan_total_di_bawah_batas_gateway():
    catat, tidur = [], []
    ok, log = _log_tangkap(lambda: PK.kirim_hasil_ulang(_kirim_putus(99, catat), "u", "t", "a" * 32, {"keluaran": {}}, 2, tidur=tidur.append))
    assert not ok and len(catat) == 1 + len(PK.UNDUR_HASIL)
    akhir = log[-1]
    assert akhir["peristiwa"] == "hasil_gagal" and akhir["status"] == "ConnectionResetError" and akhir["percobaan"] == 4
    assert len(catat) * PK.BATAS_HASIL_DTK + sum(PK.UNDUR_HASIL) < 45   # batas tunggu gateway (BATAS jawaban mac_lambat 45 dtk)


def test_bug505_loop_pekerja_memakai_ulang_hasil():
    import threading
    antre = [{"id": "b" * 32, "transkrip": "x"}]
    tiba, gagal_sekali = [], [True]

    def kirim(url, token, jalur, badan, batas=35):
        if jalur == "ambil":
            return {"tugas": antre.pop(0) if antre else None}
        if gagal_sekali[0]:
            gagal_sekali[0] = False
            raise ConnectionResetError("putus")
        tiba.append(jalur)
        return {"ok": True}

    berhenti = threading.Event()
    th = threading.Thread(target=PK.loop_pekerja, args=(1, "u", "t", "c", berhenti, kirim, lambda t, c: {"keluaran": {"teks": "x"}}))
    th.start()
    import time
    t0 = time.time()
    while not tiba and time.time() - t0 < 5:
        time.sleep(0.05)
    berhenti.set()
    th.join(3)
    assert tiba == ["hasil/" + "b" * 32]


def test_bug505_kiriman_ganda_aman_di_handler_server_nyata():
    """Handler NYATA AntreanRedis.kirim_hasil/tunggu_hasil (redis palsu minimal rpush/expire/blpop): hasil dikirim 2x -> penunggu
    menerima SATU hasil (yang pertama); sisa kedaluwarsa (expire 120)."""
    import asyncio
    import sys
    sys.path.insert(0, AKAR)
    from app.milkybook.inti.langganan import AntreanRedis

    class RedisPalsu:
        def __init__(self):
            self.d, self.ttl = {}, {}

        async def rpush(self, k, v):
            self.d.setdefault(k, []).append(v)

        async def expire(self, k, s):
            self.ttl[k] = s

        async def blpop(self, k, timeout=0):
            if self.d.get(k):
                return (k, self.d[k].pop(0))
            return None

        async def set(self, k, v, ex=None):   # BUG-506: penanda selesai (tak dihitung di ttl daftar)
            self.d[k] = v

        async def lrange(self, k, a, b):
            return list(self.d.get(k, []))

        async def lrem(self, k, n, v):
            if v in self.d.get(k, []):
                self.d[k].remove(v)

    async def jalan():
        r = RedisPalsu()
        a = AntreanRedis(r)
        await a.kirim_hasil("c" * 32, {"keluaran": {"teks": "1"}, "galat": None})
        await a.kirim_hasil("c" * 32, {"keluaran": {"teks": "1"}, "galat": None})
        h = await a.tunggu_hasil("c" * 32, 1)
        return h, r
    h, r = asyncio.run(jalan())
    assert h == {"keluaran": {"teks": "1"}, "galat": None} and list(r.ttl.values()) == [120]
