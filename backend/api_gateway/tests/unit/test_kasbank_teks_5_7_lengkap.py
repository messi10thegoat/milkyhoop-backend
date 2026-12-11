"""1211i (12 Des 2026): transaction_date_text di baris/detail mutasi manual (/api/bank-transactions) + bukti amount_text/fee_amount_text daftar transfer
(+ saldo_text daftar rekening) benar-benar keluar dari penyusun yang dipakai FE."""
import inspect
from datetime import date
from decimal import Decimal

from app.services import kasbank_daftar as KD


def _r(**o):
    r = {"id": "1", "nomor": "BT-2612-0001", "tgl": date(2026, 12, 12), "net": Decimal("-1500000"), "jenis": None, "batal": False, "ba_id": "b1",
         "account_name": "BCA", "account_type": "bank", "lawan_id": None, "lawan_kode": None, "lawan_nama": None, "pihak": None, "description": "x",
         "void_reason": None, "journal_id": None, "journal_number": None}
    r.update(o); return r


def test_baris_manual_tanggal_text():
    b = KD.baris_manual(_r())
    assert b["transaction_date"] == "2026-12-12" and b["transaction_date_text"] == "12 Des 2026"
    assert KD.baris_manual(_r(tgl=None))["transaction_date_text"] is None


def test_daftar_transfer_amount_dan_fee_text_ada():
    t = KD.teks_baris_transfer("posted", 1000000, 6500, 1006500, "BCA", "Mandiri")
    assert t["amount_text"] == "Rp 1.000.000" and t["fee_amount_text"] == "Rp 6.500" and t["total_amount_text"] == "Rp 1.006.500"
    assert KD.teks_baris_transfer("posted", 1000000, 0, 1000000, "A", "B")["fee_amount_text"] is None


def test_router_transfer_dan_rekening_memasang_teks():
    from app.routers import bank_transfers as BT, bank_accounts as BA
    assert "**KD.teks_baris_transfer(" in inspect.getsource(BT)
    assert '"saldo_text": tg.rp(row["ledger_balance"])' in inspect.getsource(BA)


def test_summary_tak_disentuh():
    from app.routers import bank_accounts as BA
    src = inspect.getsource(BA)
    i = src.index('@router.get("/summary")'); j = src.index("@router.get", i + 10)
    assert "_text" not in src[i:j] and "KTK" not in src[i:j]   # kartu LIVE grapgrap tetap
