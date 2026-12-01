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
