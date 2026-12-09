"""Tiket ReDoS WAF: teks dipindai dibatasi 64 KB; badan 1 MB selesai cepat."""
import time

from app.middleware.waf_middleware import WAFMiddleware as W


def _w():
    w = W.__new__(W)
    w.strict_mode = True
    return w


def test_batas_64kb():
    assert W.MAX_INSPEKSI_BODY == 64 * 1024


BATAS_DETIK = 0.2     # ReDoS nyata = detik..menit (kuadratik/eksponensial pada 64 KB); 0.2 menyerap beban server tanpa menutup deteksi
ULANG = 5


def _median_detik(fn, n=ULANG):
    """Median n kali: satu lonjakan beban server (kontainer lain) tak membuat uji merah; regresi pola rakus tetap lambat di SEMUA ulangan."""
    ukur = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ukur.append(time.perf_counter() - t)
    return sorted(ukur)[n // 2]


def test_badan_1mb_pola_terburuk_cepat():
    w = _w()
    for s in (" " * (1 << 20), "SELECT " + "a " * (1 << 19), "-" * (1 << 20),
              "OR " + "1" * (1 << 20), " on" * (1 << 19), "<script " * (1 << 17)):
        potong = s[: W.MAX_INSPEKSI_BODY]
        assert _median_detik(lambda: w._detect_threat(potong, "Body")) < BATAS_DETIK


def test_pengukur_tetap_menangkap_pola_rakus_nyata():
    """Kontrol sabotase: regex katastrofik harus melampaui batas pada pengukur yang sama (uji ini tak boleh jadi 'selalu hijau')."""
    import re
    rakus = re.compile(r"(a+)+$")
    assert _median_detik(lambda: rakus.match("a" * 24 + "!"), n=3) > BATAS_DETIK


def test_ancaman_awal_tetap_terdeteksi():
    assert _w()._detect_threat("x UNION SELECT 1", "Body") == "SQL Injection"
