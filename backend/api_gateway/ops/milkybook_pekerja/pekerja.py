#!/usr/bin/env python3
"""Pekerja Mac MilkyBook (mode LANGGANAN; putusan pemilik LANGSUNG 1 Des 2026; kontrak rantai/KONTRAK-milkybook-langganan-mac-20261201.md).
Mac = HANYA model: ambil tugas dari server -> `claude -p` (langganan Claude, tanpa simpan sesi) -> kirim JSON {teks, panggil[]}.
Stdlib saja. Data pengguna: berkas dokumen HANYA di dir sementara selama satu tugas, DIHAPUS di finally; log hanya id/durasi/status/ukuran.
Konfig: ~/.config/milkybook-pekerja/env (chmod 600): MILKYBOOK_URL=https://milkyhoop.com, MILKYBOOK_PEKERJA_TOKEN=..., opsional CLAUDE_BIN.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

KONFIG = os.path.expanduser("~/.config/milkybook-pekerja/env")
DETAK_DTK = 30
BATAS_CLAUDE_DTK = 40  # < batas langkah server 45 dtk


def baca_konfig(jalur: str = KONFIG) -> dict:
    k = {}
    with open(jalur, encoding="utf-8") as f:
        for b in f:
            b = b.strip()
            if b and not b.startswith("#") and "=" in b:
                kunci, nilai = b.split("=", 1)
                k[kunci.strip()] = nilai.strip()
    return k


def log(**medan) -> None:
    """HANYA medan aman (id, durasi, status, ukuran, versi) — tak pernah isi tugas/transkrip/berkas/teks."""
    aman = {k: v for k, v in medan.items() if k in ("peristiwa", "id", "durasi_ms", "status", "ukuran", "versi", "rc", "slot", "paralel",
                                                      "ke", "jeda", "percobaan")}
    print(json.dumps({"t": int(time.time()), **aman}), flush=True)


def kirim(url: str, token: str, jalur: str, badan: dict, batas: int = 35) -> dict:
    req = urllib.request.Request(url.rstrip("/") + "/api/milkybook/pekerja/" + jalur, data=json.dumps(badan).encode(),
                                 headers={"Content-Type": "application/json", "X-Pekerja-Token": token}, method="POST")
    with urllib.request.urlopen(req, timeout=batas) as r:
        return json.loads(r.read() or b"{}")


# BUG-505 (2 Des): sambungan pekerja->gateway putus sesaat saat restart BE / SWAP FE. Dulu hasil dikirim SEKALI -> hasil model hilang ->
# gateway menunggu sampai batas (45 dtk) -> "MilkyBook sedang lambat". Kini ulang 3x (jeda 2/4/8 dtk, batas 6 dtk/percobaan;
# total terburuk 4x6 + 14 = 38 dtk < 45). Server menyimpan hasil per id (rpush + blpop): kiriman ganda AMAN (yang pertama dipakai).
UNDUR_HASIL = (2, 4, 8)
BATAS_HASIL_DTK = 6


def kirim_hasil_ulang(kirim_fn, url: str, token: str, id_: str, hasil: dict, slot: int, tidur=time.sleep) -> bool:
    terakhir = None
    for ke, jeda in enumerate((0,) + UNDUR_HASIL):
        if jeda:
            log(peristiwa="hasil_ulang", slot=slot, id=id_, ke=ke, jeda=jeda, status=terakhir)
            tidur(jeda)
        try:
            kirim_fn(url, token, "hasil/" + id_, hasil, batas=BATAS_HASIL_DTK)
            return True
        except Exception as e:  # noqa: BLE001
            terakhir = type(e).__name__
    log(peristiwa="hasil_gagal", slot=slot, id=id_, status=terakhir, percobaan=1 + len(UNDUR_HASIL))
    return False


def versi_cli(claude: str) -> tuple:
    try:
        r = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=15)
        return r.returncode == 0, (r.stdout or r.stderr).strip()[:60]
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__


def jalankan_claude(claude: str, tugas: dict, cwd: str) -> dict:
    """Satu langkah model. -> {"keluaran": {...}} | {"galat": "..."}."""
    alat = json.dumps(tugas.get("alat") or [], ensure_ascii=False)
    sistem = (tugas.get("system") or "") + "\n\n# Alat (JANGAN dijalankan; tulis di `panggil`)\n" + alat
    arg = [claude, "-p", "--no-session-persistence", "--output-format", "json",
           "--json-schema", json.dumps(tugas.get("skema_keluaran") or {}), "--system-prompt", sistem,
           "--tools", "Read", "--allowedTools", "Read", "--permission-mode", "default", "--model", tugas.get("model") or "sonnet"]
    r = subprocess.run(arg, input=tugas.get("transkrip") or "", cwd=cwd, capture_output=True, text=True, timeout=BATAS_CLAUDE_DTK)
    if r.returncode != 0:
        return {"galat": f"claude rc={r.returncode}"}
    try:
        out = json.loads(r.stdout)
    except ValueError:
        return {"galat": "keluaran claude bukan JSON"}
    if out.get("is_error"):
        return {"galat": f"claude galat: {out.get('subtype', '')}"[:120]}
    so = out.get("structured_output")
    if not isinstance(so, dict):
        return {"galat": "tanpa structured_output"}
    return {"keluaran": so}


def kerjakan(tugas: dict, claude: str, jalankan=jalankan_claude, dasar_tmp=None) -> dict:
    """Tulis berkas ke dir SEMENTARA, jalankan model, HAPUS dir (finally). -> hasil untuk server."""
    d = tempfile.mkdtemp(prefix="mbp-", dir=dasar_tmp)
    try:
        for b in tugas.get("berkas") or []:
            nama = os.path.basename(b.get("nama") or "berkas.bin")
            with open(os.path.join(d, nama), "wb") as f:
                f.write(base64.b64decode(b.get("data_b64") or ""))
        return jalankan(claude, tugas, d)
    except subprocess.TimeoutExpired:
        return {"galat": "claude melewati batas waktu"}
    except Exception as e:  # noqa: BLE001
        return {"galat": type(e).__name__}
    finally:
        shutil.rmtree(d, ignore_errors=True)


def loop_detak(url, token, claude, berhenti: threading.Event):
    while not berhenti.is_set():
        ok, v = versi_cli(claude)
        try:
            kirim(url, token, "detak", {"cli_ok": ok, "cli": v, "versi": "pekerja-1"}, batas=15)
        except Exception as e:  # noqa: BLE001
            log(peristiwa="detak_gagal", status=type(e).__name__)
        berhenti.wait(DETAK_DTK)


MAKS_PARALEL = 8


def jumlah_paralel(k: dict) -> int:
    """PEKERJA_PARALEL di konfig (putusan pemilik 1 Des: mulai 3). Dibatasi 1..MAKS_PARALEL; rusak = 1."""
    try:
        n = int(k.get("PEKERJA_PARALEL", "3"))
    except ValueError:
        return 1
    return max(1, min(MAKS_PARALEL, n))


def loop_pekerja(slot: int, url: str, token: str, claude: str, berhenti: threading.Event, kirim_fn=None, kerjakan_fn=None) -> None:
    """Satu SLOT: ambil (long-poll) -> kerjakan -> kirim hasil, sampai `berhenti`. Banyak slot aman: antrean server = Redis BLPOP
    (satu tugas hanya diambil satu slot). Tiap tugas punya dir sementara sendiri (mkdtemp), jadi slot tak berbagi berkas."""
    kirim_fn = kirim_fn or kirim
    kerjakan_fn = kerjakan_fn or kerjakan
    while not berhenti.is_set():
        try:
            t = kirim_fn(url, token, "ambil", {}, batas=35).get("tugas")
        except Exception as e:  # noqa: BLE001
            log(peristiwa="ambil_gagal", slot=slot, status=type(e).__name__)
            berhenti.wait(5)
            continue
        if not t:
            continue
        try:  # BUG-506: ack SEGERA (sewa 15 dtk di server); gagal ack = tetap kerjakan (hasil ganda aman, server ambil yang pertama)
            kirim_fn(url, token, "ack/" + t["id"], {}, batas=10)
        except Exception as e:  # noqa: BLE001
            log(peristiwa="ack_gagal", slot=slot, id=t.get("id"), status=type(e).__name__)
        mulai = time.time()
        hasil = kerjakan_fn(t, claude)
        kirim_hasil_ulang(kirim_fn, url, token, t["id"], hasil, slot, tidur=lambda d: berhenti.wait(d))
        log(peristiwa="tugas", slot=slot, id=t.get("id"), durasi_ms=int((time.time() - mulai) * 1000),
            status="galat" if hasil.get("galat") else "ok", ukuran=len(json.dumps(t)))


def utama() -> int:
    k = baca_konfig()
    url, token = k["MILKYBOOK_URL"], k["MILKYBOOK_PEKERJA_TOKEN"]
    claude = k.get("CLAUDE_BIN") or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    n = jumlah_paralel(k)
    berhenti = threading.Event()
    threading.Thread(target=loop_detak, args=(url, token, claude, berhenti), daemon=True).start()
    log(peristiwa="mulai", versi="pekerja-2", paralel=n)
    slot = [threading.Thread(target=loop_pekerja, args=(i + 1, url, token, claude, berhenti), daemon=True) for i in range(n)]
    for th in slot:
        th.start()
    for th in slot:
        th.join()
    return 0


if __name__ == "__main__":
    sys.exit(utama())
