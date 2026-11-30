"""Kamus satuan per barang untuk parser FE (kenaliSatuan): nama ATAU singkatan -> satu entri; dua satuan senama -> id unik + ambigu; aditif."""
import inspect

from app.services import satuan_dasar as SD

KAMUS = [{"id": "u1", "name": "Pcs", "abbreviation": "pcs"}, {"id": "u2", "name": "Lusin", "abbreviation": "lsn"},
         {"id": "u3", "name": "Dus", "abbreviation": "Lusin"}]   # u3: SINGKATAN 'Lusin' sama dgn nama u2 (kasus kaos: dua satuan 'Lusin')


def test_nama_dan_singkatan_satu_entri_dasar_dulu():
    r = SD.satuan_barang("pcs", [("lsn", 12)], KAMUS)
    assert [x["nama"] for x in r] == ["Pcs", "Lusin"] and r[0]["dasar"] is True and r[0]["faktor_ke_dasar"] == "1"
    assert r[1]["id"] == "u2" and r[1]["singkatan"] == "lsn" and r[1]["faktor_ke_dasar"] == "12" and r[1]["dasar"] is False and r[1]["ambigu"] is False


def test_senama_ambigu_dan_id_unik():
    r = SD.satuan_barang("Pcs", [("Lusin", "12.5")], KAMUS)
    assert r[1]["ambigu"] is True and r[1]["id"] == "u2" and r[1]["faktor_ke_dasar"] == "12.5"   # nama persis didahulukan; FE minta pilih


def test_tanpa_kamus_dan_dedupe():
    r = SD.satuan_barang("Pcs", [("pcs", 1), ("Karton", 24)], [])
    assert [x["nama"] for x in r] == ["Pcs", "Karton"] and r[1]["id"] is None and r[1]["singkatan"] is None


def test_terpasang_di_daftar_dan_detail():
    from app.routers import items as R
    assert "SD_.satuan_barang(" in inspect.getsource(R.list_items) and '"satuan": SD_.satuan_barang(' in inspect.getsource(R.get_item)
