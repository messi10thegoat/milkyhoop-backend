"""Merek di Tinjau BUAT (/items/preview): rencana.merek_rinci = baris LR.baris 'Merek' (label server, ke = teks merek); kosong = []. Tanpa ubah perilaku simpan."""
import inspect


def test_rinci_merek_baris_dan_kosong():
    from app.services import barang_aksi as BA
    r = BA.rinci_merek("  Nike ")
    assert len(r) == 1 and r[0]["medan"] == "merek" and r[0]["label"] == "Merek" and r[0]["ke"] == "Nike" and r[0]["dari"] == ""
    assert BA.rinci_merek(None) == [] and BA.rinci_merek("   ") == [] and BA.rinci_merek("") == []


def test_preview_buat_memuat_merek_rinci():
    from app.routers import items as R
    f = inspect.getsource(R.preview_create_item)
    assert '"merek_rinci": BA.rinci_merek(b.merek)' in f
