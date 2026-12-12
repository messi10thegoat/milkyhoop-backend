"""1211j (12 Des 2026): PERSEDIAAN-09 teks dipesan (bisa dijual minus sah = stok - dipesan) + PERSEDIAAN-07 opsi/templat impor stok awal."""
import asyncio
import inspect
import io

from app.services import barang_daftar as BD
from app.services import impor_barang as IB

B = {"item_type": "goods", "track_inventory": True, "status": "active"}


def test_stok_nol_dengan_pesanan_dijelaskan():
    assert BD.position_text(B, 0, -3, "pcs", 3) == "Stok habis · dipesan 3 (kurang 3)"
    assert BD.position_text_ket(B, 0, -3, "pcs", 3) == "dipesan 3 (kurang 3)"
    assert BD.position_text(B, 0, 0, "pcs", 0) == "Stok habis" and BD.position_text(B, 0, 0, "pcs") == "Stok habis"


def test_stok_positif_oversold_dan_perilaku_lama_utuh():
    assert BD.position_text(B, 5, -3, "pcs", 8) == "Stok 5 pcs · dipesan 8, bisa dijual -3"
    assert BD.position_text(B, 172, 160, "pcs", 12) == "Stok 172 pcs · bisa dijual 160"      # tak minus: teks lama
    assert BD.position_text(B, 172, 172, "pcs", 0) == "Stok 172 pcs"
    assert BD.position_text(B, -3, -3, "pcs", 0) == "Stok minus 3 pcs · perlu hitung fisik"  # stok minus: tak berubah
    assert BD.position_text({"item_type": "service"}, 0, None, None, 5) == "Jasa"


def test_dipesan_text():
    assert BD.dipesan_text(B, 3, "pcs") == "3 pcs" and BD.dipesan_text(B, 0, "pcs") is None and BD.dipesan_text(B, None, "pcs") is None
    assert BD.dipesan_text({"item_type": "goods", "track_inventory": False}, 3, "pcs") is None


def test_skema_dan_router_membawa_dipesan():
    import app.schemas.items as S
    kelas = [c for n, c in vars(S).items() if inspect.isclass(c) and "bisa_dijual_text" in getattr(c, "model_fields", {})]
    assert kelas and all({"dipesan", "dipesan_text"} <= set(c.model_fields) for c in kelas)
    from app.routers import items as R
    src = inspect.getsource(R)
    assert src.count('sb.get("dipesan")') >= 6 and 'dipesan_text=BD.dipesan_text(' in src and '"dipesan_text": BD.dipesan_text(' in src


class _Konek:
    def __init__(self, berjalan): self.b = berjalan
    async def fetchval(self, *a): return self.b


def test_opsi_stok_awal_dari_penentu_berjalan():
    t = asyncio.run(IB.opsi_stok_awal(_Konek(False), "t"))
    assert t["tersedia"] is True and t["alasan"] is None and t["jalur"] is None
    f = asyncio.run(IB.opsi_stok_awal(_Konek(True), "t"))
    assert f["tersedia"] is False and "Penyesuaian stok" in f["alasan"] and f["jalur"] == "penyesuaian_stok" and f["kolom_stok_awal"] == ["stok_awal", "harga_pokok_awal"]


def _kepala(xlsx):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(xlsx)); ws = wb["Barang"]
    return [c.value for c in ws[1]], [c.value for c in ws[2]], [r[0].value for r in wb["Petunjuk"].iter_rows()]


def test_templat_tanpa_stok_awal_bila_berjalan():
    k1, c1, p1 = _kepala(IB.templat_xlsx([], True))
    assert any("Stok awal" in j for j in k1) and len(c1) == len(k1) and any("hanya untuk usaha yang belum bertransaksi" in (t or "") for t in p1)
    k2, c2, p2 = _kepala(IB.templat_xlsx([], False))
    assert not any("Stok awal" in j or "Harga pokok awal" in j for j in k2) and len(k2) == len(k1) - 2 and len(c2) == len(k2)
    assert any("kolom stok awal tidak disediakan" in (t or "") for t in p2)


def test_router_opsi_dan_pratinjau():
    from app.routers import items as R
    src = inspect.getsource(R)
    assert '@router.get("/items/impor/opsi")' in src and "IB.templat_xlsx(satuan, opsi[\"tersedia\"])" in src
    assert '"opsi": {"stok_awal": opsi}' in src and 'br["jalur"] = opsi["jalur"]' in src
