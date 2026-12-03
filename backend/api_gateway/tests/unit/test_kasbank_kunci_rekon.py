"""C3 kunci rekonsiliasi (4 Des 2026): tanggal <= statement_date sesi rekon SELESAI terakhir rekening = blok REKON_TERKUNCI (flag
kasbank_kunci_rekon_v1 per tenant; MATI = perilaku lama persis). Tanpa migrasi: tanggal kunci diturunkan dari reconciliation_sessions."""
import asyncio
from datetime import date, timedelta
from uuid import uuid4

import pytest

from app.schemas.bank_accounts import CreateManualTransactionRequest
from app.schemas.bank_transfers import CreateBankTransferRequest
from app.services import kasbank_kunci_rekon as KK
from app.services import kasbank_tulis as KT
from app.services.galat_berkode import GalatBerkode
from tests.unit.test_kasbank_b8 import T, _akun, _C, _trf, run

KUNCI = date(2026, 10, 31)


class _CK(_C):
    """_C + flag kunci + sesi rekon selesai. sesi = {bank_account_id: statement_date}; flag None = kueri flag tak boleh terjadi."""

    def __init__(self, *a, flag=True, sesi=None, **k):
        super().__init__(*a, **k)
        self.flag, self.sesi, self.kueri_sesi = flag, sesi or {}, []

    async def fetchval(self, sql, *a):
        if sql == KK.SQL_FLAG:
            return self.flag if a == (T, KK.FLAG) else False  # kueri flag lain (saldo-minus) memakai SQL yang sama: MATI
        if sql == KK.SQL_KUNCI:
            assert a[0] == T
            self.kueri_sesi.append(a[1])
            return self.sesi.get(a[1])
        return await super().fetchval(sql, *a)


def _tx(tgl, arah="in"):
    return CreateManualTransactionRequest(direction=arah, amount=1000, transaction_date=tgl, description="x", contra_account_id=str(uuid4()))


def _kode(r):
    return [b["code"] for b in r["blocks"]]


def test_tanggal_sama_dan_sebelum_kunci_diblok_sesudahnya_lolos():
    a = _akun("bank", 10 ** 6, nama="BCA")
    for tgl, kode in ((KUNCI, ["REKON_TERKUNCI"]), (KUNCI - timedelta(days=40), ["REKON_TERKUNCI"]), (KUNCI + timedelta(days=1), [])):
        c = _CK([a], sesi={a["id"]: KUNCI})
        assert [k for k in _kode(run(KT.rencana_tx_manual(c, T, a["id"], _tx(tgl), True))) if k == "REKON_TERKUNCI"] == kode, tgl


def test_tulis_melempar_galat_berkode_dengan_pesan_menyebut_tanggal_dan_rekening():
    a = _akun("bank", 10 ** 6, nama="BCA")
    with pytest.raises(GalatBerkode) as e:
        run(KT.rencana_tx_manual(_CK([a], sesi={a["id"]: KUNCI}), T, a["id"], _tx(KUNCI), False))
    assert (e.value.status_code, e.value.code) == (400, "REKON_TERKUNCI")
    assert "2026-10-31" in str(e.value.detail) and "BCA" in str(e.value.detail)


def test_flag_mati_atau_belum_pernah_rekon_atau_rekening_lain_lolos():
    a, b = _akun("bank", 10 ** 6, nama="BCA"), _akun("bank", 10 ** 6, nama="Mandiri")
    mati = _CK([a], flag=False, sesi={a["id"]: KUNCI})
    assert "REKON_TERKUNCI" not in _kode(run(KT.rencana_tx_manual(mati, T, a["id"], _tx(KUNCI), True)))
    assert mati.kueri_sesi == []  # flag mati: tak ada kueri tambahan
    assert "REKON_TERKUNCI" not in _kode(run(KT.rencana_tx_manual(_CK([a]), T, a["id"], _tx(KUNCI), True)))
    assert "REKON_TERKUNCI" not in _kode(run(KT.rencana_tx_manual(_CK([b], sesi={a["id"]: KUNCI}), T, b["id"], _tx(KUNCI), True)))


def test_flag_tak_boolean_true_dianggap_mati():
    a = _akun("bank", 10 ** 6)
    assert "REKON_TERKUNCI" not in _kode(run(KT.rencana_tx_manual(_CK([a], flag=None, sesi={a["id"]: KUNCI}), T, a["id"], _tx(KUNCI), True)))


def test_jalur_multibaris_ikut_terkunci():
    a = _akun("bank", 10 ** 6)
    body = _tx(KUNCI)
    body = body.model_copy(update={"baris": [object()]})  # cabang C1 diambil SETELAH pagar C3
    from app.services import kasbank_multibaris as KM
    async def stub(*args, **k):
        return {"blocks": [], "stub": True}
    KM_rencana, KM.rencana = KM.rencana, stub
    try:
        c = _CK([a], sesi={a["id"]: KUNCI})
        bl_hasil = run(KT.rencana_tx_manual(c, T, a["id"], body, True))
    finally:
        KM.rencana = KM_rencana
    assert bl_hasil.get("stub") is True and c.kueri_sesi == [a["id"]]  # kunci diperiksa SEBELUM cabang multi-baris


def test_posting_transfer_memeriksa_asal_dan_tujuan():
    asal, tujuan = _akun("bank", 10 ** 6, nama="BCA"), _akun("bank", 0, nama="Mandiri")
    for terkunci, nama in ((asal, "BCA"), (tujuan, "Mandiri")):
        t = _trf(asal, tujuan, 1000, 0)
        t["transfer_date"] = KUNCI
        r = run(KT.rencana_posting_transfer_id(_CK(transfer=t, sesi={terkunci["id"]: KUNCI}), T, uuid4()))
        assert _kode(r).count("REKON_TERKUNCI") == 1 and nama in r["blocks"][0]["message"], nama


def test_buat_transfer_draf_lolos_auto_post_diblok():
    asal, tujuan = _akun("bank", 10 ** 6, nama="BCA"), _akun("bank", 0, nama="Mandiri")
    body = dict(from_bank_id=str(asal["id"]), to_bank_id=str(tujuan["id"]), amount=1000, transfer_date=KUNCI)
    c = lambda: _CK([asal, tujuan], sesi={asal["id"]: KUNCI})
    assert "REKON_TERKUNCI" not in _kode(run(KT.rencana_buat_transfer(c(), T, CreateBankTransferRequest(**body), True)))
    assert "REKON_TERKUNCI" in _kode(run(KT.rencana_buat_transfer(c(), T, CreateBankTransferRequest(**body, auto_post=True), True)))
    with pytest.raises(GalatBerkode):
        run(KT.rencana_buat_transfer(c(), T, CreateBankTransferRequest(**body, auto_post=True), False))


def test_sql_kunci_hanya_sesi_selesai_milik_rekening_dan_tenant_ini():
    """TERBATAS: tiruan koneksi tak mengevaluasi SQL, jadi pagar filter dikunci lewat teks SQL (bukan tes data PG nyata)."""
    import re
    q = re.sub(r"\s+", " ", KK.SQL_KUNCI)
    assert "status = 'completed'" in q and "account_id = $2" in q and "tenant_id = $1" in q and q.startswith("SELECT MAX(statement_date)")
