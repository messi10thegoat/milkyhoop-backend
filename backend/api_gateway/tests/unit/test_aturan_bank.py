"""G14 aturan bank: penentu murni (cocok/prioritas/validasi) + ringkasan teks. Aturan hanya mengusulkan; tak ada posting."""
import pytest

from app.services import aturan_bank as AB


def A(syarat, logika="semua", arah=None, prioritas=100, aktif=True, jenis="uang_keluar", id="x"):
    return {"id": id, "syarat": syarat, "logika": logika, "arah": arah, "prioritas": prioritas, "aktif": aktif,
            "tindakan": {"jenis": jenis, "akun_id": None, "catatan": None}}


K = lambda op, v: {"medan": "keterangan", "op": op, "nilai": v}
N = lambda op, v: {"medan": "nominal", "op": op, "nilai": v}


def test_keterangan_ops_abaikan_huruf():
    ket = "BIAYA ADM Bulanan"
    assert AB.cocok(A([K("mengandung", "adm")]), ket, 6500, "keluar")
    assert AB.cocok(A([K("diawali", "biaya")]), ket, 6500, "keluar")
    assert AB.cocok(A([K("diakhiri", "bulanan")]), ket, 6500, "keluar")
    assert not AB.cocok(A([K("sama_dengan", "adm")]), ket, 6500, "keluar")


def test_nominal_ops():
    assert AB.cocok(A([N("antara", ["1000", "7000"])]), "x", 6500, "keluar")
    assert not AB.cocok(A([N("antara", ["1000", "5000"])]), "x", 6500, "keluar")
    assert AB.cocok(A([N("lebih_dari", "6000")]), "x", "6500.50", "keluar")
    assert AB.cocok(A([N("sama_dengan", "2500")]), "x", 2500, "keluar")


def test_logika_arah_aktif():
    s = [K("mengandung", "adm"), N("lebih_dari", "100000")]
    assert not AB.cocok(A(s, "semua"), "ADM", 6500, "keluar")
    assert AB.cocok(A(s, "salah_satu"), "ADM", 6500, "keluar")
    assert not AB.cocok(A([K("mengandung", "adm")], arah="masuk"), "ADM", 6500, "keluar")
    assert not AB.cocok(A([K("mengandung", "adm")], aktif=False), "ADM", 6500, "keluar")


def test_prioritas_pertama_menang():
    a = A([K("mengandung", "adm")], prioritas=50, id="a")
    b = A([K("mengandung", "adm")], prioritas=10, id="b")
    assert AB.pilih_aturan([a, b], "ADM", 1, "keluar")["id"] == "b"
    assert AB.pilih_aturan([a, b], "TRANSFER", 1, "keluar") is None


def test_periksa_tolak_salah():
    ok = {"jenis": "uang_keluar"}
    for syarat, logika, t, arah in [([], "semua", ok, None), ([K("regex", "x")], "semua", ok, None), ([K("mengandung", " ")], "semua", ok, None),
                                    ([N("antara", ["9", "1"])], "semua", ok, None), ([N("lebih_dari", "abc")], "semua", ok, None),
                                    ([K("mengandung", "a")], "xx", ok, None), ([K("mengandung", "a")], "semua", {"jenis": "transfer"}, None),
                                    ([K("mengandung", "a")], "semua", {"jenis": "uang_masuk"}, "keluar")]:
        with pytest.raises(AB.AturanTakSah):
            AB.periksa(syarat, logika, t, arah)


def test_periksa_normalkan():
    s, l, t, a = AB.periksa([K("mengandung", "  ADM ")], "semua", {"jenis": "pribadi", "akun_id": None, "catatan": " "}, "keluar")
    assert s == [K("mengandung", "ADM")] and t == {"jenis": "pribadi", "akun_id": None, "catatan": None}


def test_ringkas_text():
    a = A([K("mengandung", "ADM"), N("antara", ["1000", "7000"])])
    assert AB.ringkas_text(a) == 'Jika keterangan mengandung "ADM" dan nominal antara 1.000 dan 7.000 → Uang keluar'
