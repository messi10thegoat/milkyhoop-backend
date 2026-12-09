"""Unit 1 BE4 (GO pemilik 9 Des): biaya transfer -> akun beban + 'Dibebankan ke' (flag kasbank_biaya_transfer_v1).
Jurnal tujuan = Dr tujuan + Dr beban / Cr asal; angka disimpan sehingga jurnal/void/laporan lama tak berubah."""
import asyncio
from datetime import date
from uuid import uuid4

import pytest

from app.schemas.bank_transfers import CreateBankTransferRequest
from app.services import kasbank_tulis as KT
from app.services.bayar_keluar_rencana import Blok
from app.services.galat_berkode import GalatBerkode

T = "t1"
BEBAN = uuid4()


class _Conn:
    def __init__(self, flag=True, akun=None):
        self.flag, self.akun = flag, akun if akun is not None else {"id": BEBAN, "account_type": "EXPENSE", "is_header": False}

    async def fetchval(self, sql, *a):
        return self.flag

    async def fetchrow(self, sql, *a):
        return self.akun if "chart_of_accounts" in sql else None   # kueri lain (mis. periode akuntansi) = tak ada baris


def _body(**k):
    d = dict(from_bank_id=str(uuid4()), to_bank_id=str(uuid4()), amount=1000000, fee_amount=6500, transfer_date=date(2026, 12, 9))
    d.update(k)
    return CreateBankTransferRequest(**d)


def _hit(conn, body, pratinjau=True):
    bl = Blok(pratinjau)
    return asyncio.run(KT.hitung_transfer(conn, T, body, bl)), bl


def test_rumus_lama_tanpa_field_dan_tanpa_kueri_flag():
    h, bl = _hit(_Conn(flag=False), _body())
    assert (h["amount"], h["fee_amount"], h["total_amount"], h["dibebankan_ke"]) == (1000000, 6500, 1006500, None) and not bl.daftar


def test_flag_mati_menolak_field_baru():
    _, bl = _hit(_Conn(flag=False), _body(dibebankan_ke="tujuan"))
    assert bl.daftar[0]["code"] == "FITUR_BIAYA_TRANSFER_MATI"
    with pytest.raises(GalatBerkode):
        _hit(_Conn(flag=False), _body(fee_account_id=str(BEBAN)), pratinjau=False)


def test_pengirim_sama_dengan_rumus_lama():
    h, bl = _hit(_Conn(), _body(dibebankan_ke="pengirim"))
    assert (h["amount"], h["total_amount"], h["dibebankan_ke"]) == (1000000, 1006500, "pengirim") and not bl.daftar


def test_tujuan_pengirim_bayar_G_tujuan_terima_G_minus_biaya():
    h, bl = _hit(_Conn(), _body(dibebankan_ke="tujuan"))
    assert (h["amount"], h["fee_amount"], h["total_amount"]) == (993500, 6500, 1000000) and not bl.daftar
    # jurnal lewat penentu lama: Dr tujuan amount + Dr beban fee = Cr asal total
    assert h["amount"] + h["fee_amount"] == h["total_amount"]


@pytest.mark.parametrize("fee,kode", [(0, "BIAYA_TRANSFER_KOSONG"), (1000000, "BIAYA_TRANSFER_MELEBIHI_JUMLAH")])
def test_tujuan_butuh_biaya_valid(fee, kode):
    _, bl = _hit(_Conn(), _body(dibebankan_ke="tujuan", fee_amount=fee))
    assert bl.daftar[0]["code"] == kode


def test_akun_beban_valid_dan_ditolak_bila_bukan_beban():
    h, bl = _hit(_Conn(), _body(fee_account_id=str(BEBAN)))
    assert h["fee_account_id"] == BEBAN and not bl.daftar
    for akun in ({"id": BEBAN, "account_type": "ASSET", "is_header": False}, {"id": BEBAN, "account_type": "EXPENSE", "is_header": True}):
        _, bl = _hit(_Conn(akun=akun), _body(fee_account_id=str(BEBAN)))
        assert bl.daftar[0]["code"] == "AKUN_BIAYA_BUKAN_BEBAN"


def test_akun_tak_ditemukan_dan_tanpa_biaya():
    class _Kosong(_Conn):
        async def fetchrow(self, sql, *a):
            return None
    _, bl = _hit(_Kosong(), _body(fee_account_id=str(BEBAN)))
    assert bl.daftar[0]["code"] == "AKUN_BIAYA_TIDAK_DITEMUKAN"
    _, bl = _hit(_Conn(), _body(fee_account_id=str(BEBAN), fee_amount=0))
    assert bl.daftar[0]["code"] == "AKUN_BIAYA_TANPA_BIAYA"


def test_posting_pakai_akun_pilihan_bukan_peran():
    asal, tujuan, coa_a, coa_t = uuid4(), uuid4(), uuid4(), uuid4()
    t = {"status": "draft", "amount": 993500, "fee_amount": 6500, "total_amount": 1000000, "fee_account_id": BEBAN, "transfer_date": date(2026, 12, 9),
         "transfer_number": "TRF-1", "from_bank_id": asal, "from_name": "BCA", "from_type": "bank", "from_balance": 5000000, "from_coa_id": coa_a,
         "to_bank_id": tujuan, "to_name": "Mandiri", "to_coa_id": coa_t, "to_balance": 0, "notes": None}

    class _C(_Conn):
        async def fetchval(self, sql, *a):
            return False
    r = asyncio.run(KT.rencana_posting_transfer(_C(), T, t, Blok(True)))
    assert r["akun_biaya"] == BEBAN
    d = {b[0]: (b[1], b[2]) for b in r["baris"]}
    assert d[coa_t][0] == 993500 and d[BEBAN][0] == 6500 and d[coa_a][1] == 1000000


def _rencana(body):
    """Alur nyata create-preview: hitung_transfer -> rencana_posting_transfer; hasil jurnal + saldo."""
    asal, tujuan, coa_a, coa_t = uuid4(), uuid4(), uuid4(), uuid4()

    class _C(_Conn):
        async def fetchval(self, sql, *a):
            return True if "kasbank_biaya_transfer_v1" in str(a) else False

    conn = _C()
    h, bl = _hit(conn, body)
    assert not bl.daftar
    t = {"status": "draft", "amount": h["amount"], "fee_amount": h["fee_amount"], "total_amount": h["total_amount"], "fee_account_id": h["fee_account_id"],
         "transfer_date": date(2026, 12, 9), "transfer_number": "TRF-1", "from_bank_id": asal, "from_name": "BCA", "from_type": "bank",
         "from_balance": 5000000, "from_coa_id": coa_a, "to_bank_id": tujuan, "to_name": "Mandiri", "to_coa_id": coa_t, "to_balance": 100000, "notes": None}
    return asyncio.run(KT.rencana_posting_transfer(conn, T, t, Blok(True))), (coa_a, coa_t)


@pytest.mark.parametrize("dk,asal_keluar,tujuan_masuk", [("pengirim", 1006500, 1000000), ("tujuan", 1000000, 993500), (None, 1006500, 1000000)])
def test_kontrak_jurnal_seimbang_dan_saldo_ikut_jurnal(dk, asal_keluar, tujuan_masuk):
    r, (coa_a, coa_t) = _rencana(_body(dibebankan_ke=dk, fee_account_id=str(BEBAN)))
    assert sum(b[1] for b in r["baris"]) == sum(b[2] for b in r["baris"])                      # Iron Law 1: debit = kredit
    per = {b[0]: b[1] - b[2] for b in r["baris"]}
    assert per[coa_a] == -asal_keluar and per[coa_t] == tujuan_masuk and per[BEBAN] == 6500    # bank asal keluar, tujuan masuk, beban = biaya
    sa, st = r["saldo"]
    assert sa["sesudah"] == 5000000 - asal_keluar and st["sesudah"] == 100000 + tujuan_masuk   # saldo diturunkan dari jurnal yang sama
