"""KEPALA FE 29 Nov: pratinjau Pemindahan/Penyesuaian/GRN membawa serials[] + serial_text dari server; Kirim dua langkah meneruskan seri draf."""
import inspect
from app.services import serial_gerak as SG, pemindahan_dua_langkah as PD2, stok_sesuai as SS, grn_rencana as G
from app.routers import stock_transfers as ST


def test_untuk_tampil():
    assert SG.untuk_tampil(None) == {"serials": [], "serial_text": None}
    assert SG.untuk_tampil([" SN-1 ", "", "SN  2"]) == {"serials": ["SN-1", "SN 2"], "serial_text": "SN-1, SN 2"}


def test_pv_pemindahan_membawa_serials():
    r = {"ok": True, "blocks": [], "lines": [{"item_id": "a", "serials": ["X1"]}, {"item_id": "b"}], "total_quantity": 1, "total_value": 0}
    out = ST._pv(r)
    assert out["lines"][0]["serials"] == ["X1"] and out["lines"][0]["serial_text"] == "X1"
    assert out["lines"][1]["serials"] == [] and out["lines"][1]["serial_text"] is None


def test_kirim_dua_langkah_meneruskan_seri():
    assert '"serials": i.get("serials")' in inspect.getsource(PD2)


def test_penyesuaian_dan_grn_memakai_satu_bentuk():
    assert "untuk_tampil(b.get(\"serials\"))" in inspect.getsource(SS)
    assert "SG.untuk_tampil(sr)" in inspect.getsource(G) and '"serial_text"' in inspect.getsource(G.untuk_respons)
