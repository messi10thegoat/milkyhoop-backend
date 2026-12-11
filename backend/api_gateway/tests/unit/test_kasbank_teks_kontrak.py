"""#4/#5/#7 AUDIT-KONTRAK-KASBANK (12 Des 2026): status_text + *_text saldo/tanggal rekon, saldo_text/sum_*_text rekening, *_date_text mutasi/transfer."""
import inspect
from datetime import date, datetime

from app.services import kasbank_teks_kontrak as K
from app.schemas.bank_reconciliation import AccountSummary, SessionListItem, SessionDetail
from app.schemas.bank_accounts import BankAccountListItem, BankAccountListResponse, BankTransactionListItem
from app.schemas.bank_transfers import BankTransferListItem, BankTransferDetail


def test_tgl_semua_bentuk_dan_kosong():
    assert K.tgl(date(2026, 12, 12)) == "12 Des 2026"
    assert K.tgl("2026-01-05") == "5 Jan 2026"
    assert K.tgl(datetime(2026, 10, 31, 23, 59)) == "31 Okt 2026"
    assert K.tgl("2026-12-12T07:00:00+00:00") == "12 Des 2026"
    assert K.tgl(None) is None and K.tgl("") is None and K.tgl("bukan-tanggal") is None


def test_status_rekening_aturan_sama_fe():
    f = K.status_rekening
    assert f("sesi-1", False, "2026-12-01") == "berjalan"          # sesi aktif menang
    assert f(None, True, "2026-12-01") == "perlu"                   # perlu rekonsiliasi
    assert f(None, False, None) == "perlu"                          # belum pernah
    assert f(None, None, "2026-12-01") == "perlu"                   # needs absen -> true
    assert f(None, False, "2026-12-01") == "selesai"


def test_teks_rekening_dan_sesi():
    a = K.teks_rekening_rekon({"active_session_id": None, "needs_reconciliation": False, "last_reconciled_date": "2026-12-01",
                               "last_reconciled_balance": -1500.5, "statement_date": None})
    assert a["status"] == "selesai" and a["status_text"] == "Terekonsiliasi"
    assert a["last_reconciled_balance_text"] == "(1.500,50)" and a["last_reconciled_date_text"] == "1 Des 2026" and a["statement_date_text"] is None
    s = K.teks_sesi_rekon({"status": "in_progress", "statement_date": "2026-12-12", "statement_start_date": "2026-12-01", "statement_end_date": "2026-12-31",
                           "statement_beginning_balance": 1000000, "statement_ending_balance": 2500000.25, "cleared_balance": None,
                           "created_at": "2026-12-12T01:00:00", "completed_at": None})
    assert s["status_text"] == "Berjalan" and s["statement_ending_balance_text"] == "2.500.000,25" and s["cleared_balance_text"] is None
    assert s["statement_start_date_text"] == "1 Des 2026" and s["created_at_text"] == "12 Des 2026" and s["completed_at_text"] is None
    assert K.teks_sesi_rekon({"status": "cancelled"})["status_text"] == "Dibatalkan"
    assert K.teks_sesi_rekon({"status": "completed", "completed_at": "2026-12-20T10:00:00+07:00"})["completed_at_text"] == "20 Des 2026"


def test_skema_memuat_field_baru():
    assert {"status", "status_text", "last_reconciled_balance_text", "last_reconciled_date_text", "statement_date_text"} <= set(AccountSummary.model_fields)
    wajib = {"status_text", "statement_date_text", "statement_start_date_text", "statement_end_date_text", "statement_beginning_balance_text",
             "statement_ending_balance_text", "cleared_balance_text", "created_at_text", "completed_at_text"}
    assert wajib <= set(SessionListItem.model_fields) and wajib <= set(SessionDetail.model_fields)
    assert "saldo_text" in BankAccountListItem.model_fields
    assert {"sum_saldo_text", "sum_kewajiban_kartu_text"} <= set(BankAccountListResponse.model_fields)
    assert "transaction_date_text" in BankTransactionListItem.model_fields
    assert "transfer_date_text" in BankTransferListItem.model_fields and "transfer_date_text" in BankTransferDetail.model_fields


def test_router_memasang_teks():
    from app.routers import bank_reconciliation as RR, bank_accounts as BA, bank_transfers as BT, kasbank_v2 as V2
    r = inspect.getsource(RR)
    assert r.count("KTK.teks_rekening_rekon(") == 1 and r.count("KTK.teks_sesi_rekon(") == 2
    b = inspect.getsource(BA)
    assert '"saldo_text": tg.rp(row["ledger_balance"])' in b and '"sum_saldo_text": tg.rp(r["s"])' in b
    assert b.count("transaction_date_text") >= 2
    assert inspect.getsource(BT).count('"transfer_date_text": KTK.tgl(') == 2
    assert 'transaction_date_text' in inspect.getsource(V2)
