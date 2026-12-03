"""BE-BUTUH MILKYBOOK (3 Des): pratinjau terima-bayar faktur menerima giro + detail giro (teks uang, aksi_tersedia, penerimaan asal)."""
import asyncio
import inspect
from datetime import date

import pytest
from pydantic import ValidationError

from app.routers import cheques as CH
from app.routers import receive_payments as RP
from app.services import giro_aksi as GA
from app.services import so_pelunasan as SP
from app.services.galat_berkode import GalatBerkode

GIRO = {"nomor": "GR-9", "tanggal_jatuh_tempo": date(2027, 1, 5), "bank": "BCA"}
B1A = {"cheque_type": "received", "reference_type": "payment_receipt", "status": "pending"}


def test_skema_pratinjau_giro_berpasangan():
    b = SP.SIReceivePaymentPreviewRequest(payment_method="giro", giro=GIRO)
    assert b.giro.nomor == "GR-9"
    with pytest.raises(ValidationError):
        SP.SIReceivePaymentPreviewRequest(payment_method="giro")
    with pytest.raises(ValidationError):
        SP.SIReceivePaymentPreviewRequest(giro=GIRO)
    with pytest.raises(ValidationError):
        SP.SIReceivePaymentPreviewRequest(payment_method="cash")
    assert SP.SIReceivePaymentPreviewRequest().payment_method is None  # perilaku lama


def test_rencana_faktur_giro_lewati_rekening_dan_menggema_payload():
    s = inspect.getsource(SP.rencana_pelunasan_faktur)
    assert '(None, None, None) if giro else await _rekening(' in s
    assert '"bank_account_id": "" if giro else rekening["id"]' in s
    assert 'payload["payment_method"] = "giro"' in s and 'payload["giro"] = body.giro.model_dump(mode="json")' in s


def test_kode_giro_diteruskan_ke_blok_pratinjau():
    assert 'b.get("code") or "RP_REJECTED"' in inspect.getsource(SP._jalankan_inti)
    assert 'getattr(e, "code", None)' in inspect.getsource(RP.rencana_penerimaan_ro)
    # pratinjau inti memanggil pemeriksa dengan kunci=False -> periksa_giro tulis=False (akun tak dibuat)
    assert "_periksa_penerimaan(conn, ctx, body, kunci=False)" in inspect.getsource(RP.rencana_penerimaan_ro)
    assert issubclass(GalatBerkode, Exception) and GalatBerkode(409, "GIRO_X", "m").code == "GIRO_X"


@pytest.mark.parametrize("c,metode,flag,harap", [
    (B1A, "giro", True, {"cairkan": True, "tolak": True}),
    (B1A, "giro", False, {}),
    ({**B1A, "reference_type": None}, "giro", True, {}),  # giro lama
    ({**B1A, "status": "cleared"}, "giro", True, {"cairkan": False, "tolak": True}),  # B1d-a: cair boleh ditolak
    ({**B1A, "status": "bounced"}, "giro", True, {"cairkan": False, "tolak": False}),
    (B1A, "bank_transfer", True, {}),
    ({**B1A, "cheque_type": "issued"}, "giro", True, {}),
])
def test_aksi_tersedia(c, metode, flag, harap):
    from app.schemas.aksi_tersedia import AksiTersedia
    r = GA.aksi_tersedia(c, metode, flag)
    assert {k: v["tersedia"] for k, v in r.items()} == harap and list(r) == list(harap)
    for v in r.values():
        AksiTersedia.model_validate(v)
        assert (v["alasan"] is None) == v["tersedia"]


def test_info_penerimaan_dan_detail_memakai_server():
    class C:
        async def fetchrow(self, sql, *a):
            return {"id": "rp-1", "payment_number": "RCV-1", "status": "posted", "payment_method": "giro"}

        async def fetch(self, sql, *a):
            return [{"invoice_id": "inv-1", "invoice_number": "INV-1"}]
    p = asyncio.run(GA.info_penerimaan(C(), "t", {**B1A, "reference_id": "rp-1"}))
    assert p["payment_number"] == "RCV-1" and p["invoices"] == [{"invoice_id": "inv-1", "invoice_number": "INV-1"}]
    assert asyncio.run(GA.info_penerimaan(C(), "t", {**B1A, "reference_type": None, "reference_id": None})) is None
    s = inspect.getsource(CH.get_cheque)
    assert '"amount_text": uang_text(row["amount"])' in s and '"aksi_tersedia": _aksi' in s and "_GA.aksi_tersedia(" in s
