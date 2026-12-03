"""Tiket MASTER 3 Des: transaction_count di /bank-accounts/{id}/transactions = mutasi TANPA baris saldo awal (aditif)."""
import inspect

from app.routers import bank_accounts as BA
from app.schemas.bank_accounts import BankTransactionListResponse


def test_predikat_menyaring_saldo_awal_kedua_jalur():
    s = BA.SQL_BUKAN_SALDO_AWAL
    assert "transaction_type IS DISTINCT FROM 'opening'" in s          # baris bank_transactions saldo awal
    assert "NOT IN ('OPENING', 'OPENING_BALANCE')" in s and "COALESCE(origin_type, '')" in s  # jurnal saldo awal / NULL aman


def test_hitungan_ikut_saringan_dan_dikembalikan():
    k = inspect.getsource(BA.get_bank_transactions)
    i = k.index("transaction_count = await conn.fetchval(")
    blok = k[i:i + 300]
    assert "FROM txn_data WHERE \" + SQL_BUKAN_SALDO_AWAL" in blok and "KMR.sql_arah(arah)" in blok
    assert '"transaction_count": transaction_count' in k
    assert "total = await conn.fetchval(cte_sql + \" SELECT COUNT(*) FROM txn_data\" + _w_arah" in k  # total tetap


def test_skema_aditif():
    r = BankTransactionListResponse(items=[], total=60, transaction_count=59)
    assert r.total == 60 and r.transaction_count == 59
    assert BankTransactionListResponse(items=[], total=1).transaction_count is None
