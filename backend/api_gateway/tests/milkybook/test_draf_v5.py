"""MilkyBook v5 draf terstruktur (KONTRAK-MILKYBOOK-DRAF-v5): pagar (a) saran harga hanya lewat pakai_saran, pagar (b) jenis barang lama
terkunci, angka = hitung server apa adanya, akan_dibuat teks server, idempotensi per kunci draf, versi basi."""
import pytest

from app.milkybook.paket import draf_v5 as D


def _draf():
    return {"versi": 1, "total_nota": 2821980, "pajak_nota": 0,
            "dokumen": {"pemasok": {"id": None, "nama": "Knitto Cabang Holis", "baru": True}, "no_nota": "OH031226189",
                        "tanggal": "2026-12-03", "jatuh_tempo": "2026-12-03", "pajak": "tanpa"},
            "baris": [
                {"barang": {"id": "b1", "nama": "Cotton Combed 30s Hitam", "baru": False}, "pendek": "Cotton", "qty": 9, "satuan": "kg", "harga": 123000, "dicatat_sebagai": "persediaan"},
                {"barang": {"id": None, "nama": "CVC Pique Hexagon 24s Navy", "baru": True}, "pendek": "CVC Pique", "qty": 13, "satuan": "kg", "harga": 120000, "dicatat_sebagai": "persediaan", "alasan": "kain produksi"},
                {"barang": {"id": None, "nama": "Krah CVC Pique 24s Navy", "baru": True}, "pendek": "Krah", "qty": 1.23, "satuan": "kg", "harga": None, "dicatat_sebagai": "persediaan"},
            ]}


HITUNG = {"items": [{"total": 1107000}, {"total": 1560000}], "subtotal": 2667000, "tax_amount": 0, "total_amount": 2667000}
AKUN = {"baris_0": {"kode": "1-1400", "nama": "Persediaan barang"}, "baris_1": {"kode": "1-1400", "nama": "Persediaan barang"},
        "utang": {"kode": "2-1100", "nama": "Utang usaha"}}


# ---- pagar (b) ----
def test_jenis_barang_lama_terkunci_409_nol_perubahan():
    d = _draf()
    with pytest.raises(D.GalatUbah) as e:
        D.terapkan_ubah(d, [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "biaya"}])
    assert e.value.kode == "JENIS_BARANG_LAMA" and e.value.status == 409
    assert d["baris"][0]["dicatat_sebagai"] == "persediaan"


def test_jenis_barang_baru_bebas_kecuali_biaya():
    d2 = D.terapkan_ubah(_draf(), [{"op": "set", "path": "baris[1].dicatat_sebagai", "nilai": "non_inventory"}])
    assert d2["baris"][1]["dicatat_sebagai"] == "non_inventory" and d2["versi"] == 2
    # pemilik LANGSUNG 4 Des: fokus pembelian, "Langsung biaya" disembunyikan untuk barang baru
    with pytest.raises(D.GalatUbah) as e:
        D.terapkan_ubah(_draf(), [{"op": "set", "path": "baris[1].dicatat_sebagai", "nilai": "biaya"}])
    assert e.value.kode == "NILAI_TAK_SAH"
    a = D.bentuk_amplop(_draf(), {"items": [], "total_amount": 0}, {}, "k")
    baru = [b for b in a["baris"] if not b["dicatat_sebagai"]["terkunci"]]
    assert baru and all("biaya" not in [x["nilai"] for x in b["dicatat_sebagai"]["pilihan"]] for b in baru)


def test_amplop_menandai_terkunci_barang_lama():
    a = D.bentuk_amplop(_draf(), HITUNG, AKUN, "k1")
    assert [b["dicatat_sebagai"]["terkunci"] for b in a["baris"]] == [True, False, False]


# ---- pagar (a) ----
def test_saran_dibuat_tapi_harga_tetap_kosong():
    a = D.bentuk_amplop(_draf(), HITUNG, AKUN, "k1")
    assert a["baris"][2]["harga"]["nilai"] is None
    s = a["perlu_diisi"][0]["saran"][0]
    assert s["nilai"] == 126000 and s["teks"] == "Pakai Rp 126.000"   # (2.821.980 − 1.107.000 − 1.560.000) / 1,23
    assert a["siap_simpan"] is False and a["blok"][0]["kode"] == "HARGA_KOSONG"


def test_pakai_saran_menerapkan():
    d2 = D.terapkan_ubah(_draf(), [{"op": "pakai_saran", "saran_id": "sar_2"}])
    assert d2["baris"][2]["harga"] == 126000


def test_tanpa_saran_bila_dua_harga_kosong():
    d = _draf(); d["baris"][1]["harga"] = None
    assert D.saran_harga(d["baris"], d["total_nota"]) == []


# ---- angka dari server ----
def test_angka_server_apa_adanya():
    a = D.bentuk_amplop(_draf(), HITUNG, AKUN, "k1")
    assert a["angka"]["total"]["nilai"] == 2667000
    assert a["baris"][1]["jumlah"]["nilai"] == 1560000
    assert a["angka"]["selisih_nota"]["nilai"] == 154980 and "Krah" in a["angka"]["selisih_nota"]["keterangan"]
    j = a["jurnal_rencana"]
    assert j["seimbang"] is False and j["baris"][-1]["kredit"]["nilai"] == 2667000


def test_jumlah_baris_bukan_rumus_paket():
    h = {**HITUNG, "items": [{"total": 1}, {"total": 2}]}
    a = D.bentuk_amplop(_draf(), h, AKUN, "k1")
    assert [b["jumlah"]["nilai"] for b in a["baris"][:2]] == [1, 2]


# ---- akan_dibuat + idempotensi + versi ----
def test_akan_dibuat_teks_server():
    a = D.bentuk_amplop(_draf(), HITUNG, AKUN, "k1")
    assert a["akan_dibuat"]["teks"] == "Akan dibuat: Pemasok baru Knitto Cabang Holis · Barang baru CVC Pique Hexagon 24s Navy, Krah CVC Pique 24s Navy"


def test_akan_dibuat_none_bila_semua_lama():
    d = _draf(); d["dokumen"]["pemasok"]["baru"] = False
    for b in d["baris"]:
        b["barang"]["baru"] = False
    assert D.akan_dibuat(d) is None


def test_kunci_langkah_stabil_lintas_kartu():
    assert D.kunci_langkah("dr1", "pemasok") == D.kunci_langkah("dr1", "pemasok")
    assert D.kunci_langkah("dr1", "barang", "1") != D.kunci_langkah("dr1", "barang", "2")


def test_versi_basi_409():
    with pytest.raises(D.GalatUbah) as e:
        D.terapkan_ubah(_draf(), [], versi=7)
    assert e.value.kode == "VERSI_BASI"


def test_path_tak_dikenal_422():
    with pytest.raises(D.GalatUbah) as e:
        D.terapkan_ubah(_draf(), [{"op": "set", "path": "baris[0].barang", "nilai": "x"}])
    assert e.value.status == 422


def test_peringatan_selisih_nota_hanya_bila_semua_harga_terisi():
    sel = {"nilai": 1009980, "teks": "Rp 1.009.980"}
    p = D.peringatan_selisih(sel, [])
    assert p and p[0]["kode"] == "SELISIH_NOTA" and "Rp 1.009.980 kurang dari total nota" in p[0]["pesan"]
    assert D.peringatan_selisih(sel, [{"path": "baris[1].harga"}]) == []          # harga kosong: belum salah
    assert D.peringatan_selisih({"nilai": 0, "teks": "Rp 0"}, []) == []
    assert "lebih dari" in D.peringatan_selisih({"nilai": -5000, "teks": "Rp 5.000"}, [])[0]["pesan"]


# --- TIKET (3) 11 Des: syarat bayar "N hari" -> jatuh tempo = tanggal + N ---
def test_termin_isi_jatuh_tempo_kosong():
    from app.milkybook.paket.draf_v5 import jatuh_tempo_dari_termin as f
    assert f("2026-12-06", None, 7) == "2026-12-13"
    assert f("2026-12-06", "", 30) == "2027-01-05"


def test_termin_ganti_jatuh_tempo_sama_tanggal():
    from app.milkybook.paket.draf_v5 import jatuh_tempo_dari_termin as f
    assert f("2026-12-06", "2026-12-06", 7) == "2026-12-13"


def test_termin_tanggal_tertulis_menang():
    from app.milkybook.paket.draf_v5 import jatuh_tempo_dari_termin as f
    assert f("2026-12-06", "2026-12-20", 7) == "2026-12-20"


def test_termin_tak_sah_tak_mengubah():
    from app.milkybook.paket.draf_v5 import jatuh_tempo_dari_termin as f
    for t in (None, 0, -3, 400, 7.5, True, "7"):
        assert f("2026-12-06", None, t) is None
    assert f(None, None, 7) is None
    assert f("06/12/2026", None, 7) is None


def test_termin_badan_bill_due_date():
    from app.milkybook.paket.pembelian import badan_v5
    out = badan_v5({"pemasok": {"nama": "UJI Toko"}, "tanggal": "2026-12-06", "termin_hari": 7,
                    "baris": [{"nama": "Kain", "qty": 1, "harga": 1000}]})
    assert out["due_date"] == "2026-12-13"
