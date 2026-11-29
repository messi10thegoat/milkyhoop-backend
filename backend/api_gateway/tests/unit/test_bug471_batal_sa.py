"""BUG-471: batal Penyesuaian yang diblok -> blok berkode Indonesia (stok minus / seri dipakai), Tinjau == tulis; bukan 500 Inggris.
SQL_DIPAKAI terukur di DB kaos 29 Nov (SELECT): SA-2611-0038 -> UJI-SN-1, UJI-SN-2 dipakai ST-2611-0020."""
import inspect
import pathlib

from app.services import serial_gerak as SG, stok_sesuai as SS


def test_teks_dipakai():
    assert SG.teks_dipakai([("UJI-SN-1", "ST-2611-0020"), ("UJI-SN-2", "ST-2611-0020")]) == \
        "Dokumen tidak bisa dibatalkan: nomor seri UJI-SN-1, UJI-SN-2 dipakai ST-2611-0020. Batalkan transaksi itu dulu."


def test_rencana_batal_blok_berkode():
    src = inspect.getsource(SS.rencana_batal)
    assert '"PENYESUAIAN_BATAL_STOK_MINUS", 409' in src and '"SERIAL_SUDAH_BERGERAK", 409' in src and "SG.dipakai_sesudah" in src
    assert "akan minus" not in src   # isyarat lama diganti blok (DB menolak stok minus)


def test_router_tanpa_500_inggris_untuk_stok_minus():
    t = (pathlib.Path(__file__).parents[2] / "app" / "routers" / "stock_adjustments.py").read_text()
    assert 'except asyncpg.exceptions.CheckViolationError' in t and '"chk_ws_quantity" in str(e)' in t
