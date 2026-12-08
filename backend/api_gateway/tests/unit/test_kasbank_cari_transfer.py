"""?search= transfer: nomor ATAU nama rekening asal/tujuan; satu predikat daftar & ringkasan."""
import inspect

from app.routers import bank_transfers as BT


def test_predikat_per_kata_nomor_atau_nama_rekening_bertenant():
    s, par, idx = BT._syarat_cari("  Liturgi  TRF ", 3)
    assert par == ["%Liturgi%", "%TRF%"] and idx == 5
    for n in (3, 4):
        assert f"bt.transfer_number ILIKE ${n} OR EXISTS" in s and f"rc.account_name ILIKE ${n}" in s
    assert s.count("rc.tenant_id = bt.tenant_id") == 2 and s.count("(bt.from_bank_id, bt.to_bank_id)") == 2 and ")) AND (" in s


def test_kosong_tak_menambah_apa_pun():
    for v in (None, "", "   ", object()):
        assert BT._syarat_cari(v, 2) == ("", [], 2)


def test_daftar_dan_ringkasan_memakai_satu_predikat():
    for f in (BT.list_bank_transfers, BT.get_bank_transfers_summary):
        s = inspect.getsource(f)
        assert "_syarat_cari(search," in s and "transfer_number ILIKE" not in s
