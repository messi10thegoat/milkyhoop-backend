"""C1: Uang Masuk/Keluar multi-baris + pajak per baris. 2 baris + PPN: total bank = Σ baris + pajak = jurnal seimbang."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS
from uuid import UUID

import pytest

from app.services import kasbank_multibaris as KM
from app.services import kasbank_tulis as KT
from app.services.bayar_keluar_rencana import Blok

BANK = UUID("00000000-0000-0000-0000-0000000000b1")
A1, A2 = UUID("00000000-0000-0000-0000-0000000000a1"), UUID("00000000-0000-0000-0000-0000000000a2")
PPN_COA = UUID("00000000-0000-0000-0000-0000000000c1")
TC11 = {"id": "t11", "code": "PPN-11-OUT", "rate": Decimal("11"), "direction": "output", "is_inclusive": False, "is_withholding": False, "is_active": True,
        "coa_id": PPN_COA, "dpp_factor_num": 1, "dpp_factor_den": 1}
TC12IN = {**TC11, "id": "t12", "code": "PPN-12-IN", "rate": Decimal("12"), "direction": "input", "dpp_factor_num": 11, "dpp_factor_den": 12}


def test_hitung_pajak_pembulatan():
    assert KM.hitung_pajak(1_000_000, TC11) == 110_000
    assert KM.hitung_pajak(1_005, TC11) == 111           # 110,55 -> 111
    assert KM.hitung_pajak(1_000_000, TC12IN) == 110_000  # DPP 11/12 x 12%
    assert KM.hitung_pajak(10, {**TC11, "rate": Decimal("0")}) == 0


@pytest.mark.parametrize("tc,arah,kode", [
    (None, "in", "PAJAK_TIDAK_DITEMUKAN"), ({**TC11, "is_active": False}, "in", "PAJAK_TIDAK_AKTIF"),
    ({**TC11, "is_withholding": True}, "in", "PAJAK_BELUM_DIDUKUNG"), ({**TC11, "is_inclusive": True}, "in", "PAJAK_BELUM_DIDUKUNG"),
    (TC11, "out", "PAJAK_ARAH_SALAH"), (TC12IN, "in", "PAJAK_ARAH_SALAH"), ({**TC11, "coa_id": None}, "in", "PAJAK_TANPA_AKUN")])
def test_pajak_ditolak(tc, arah, kode):
    assert KM.alasan_pajak_tolak(tc, arah)[0] == kode


def test_pajak_sah_dan_nol():
    assert KM.alasan_pajak_tolak(TC11, "in") is None and KM.alasan_pajak_tolak(TC12IN, "out") is None
    assert KM.alasan_pajak_tolak({**TC11, "rate": Decimal("0"), "direction": None, "coa_id": None}, "out") is None


def _baris(a, amt, tax=0, kode=None, memo=None):
    return {"account_id": a, "amount": amt, "memo": memo, "tax_code_id": None, "tax_amount": tax, "tax_coa_id": PPN_COA if tax else None, "tax_kode": kode}


def _seimbang(j):
    return sum(d for _, d, _, _ in j) == sum(k for _, _, k, _ in j)


def test_susun_masuk_dua_baris_ppn():
    s = KM.susun("in", BANK, [_baris(A1, 1_000_000, 110_000, "PPN-11-OUT"), _baris(A2, 500_000)], "Setoran")
    assert s["jumlah"] == 1_610_000 and s["pajak_total"] == 110_000 and _seimbang(s["jurnal"])
    assert s["jurnal"][0] == (BANK, Decimal(1_610_000), Decimal(0), "Setoran")
    assert [(j[0], j[2]) for j in s["jurnal"][1:]] == [(A1, 1_000_000), (A2, 500_000), (PPN_COA, 110_000)]


def test_susun_keluar_dua_baris_ppn_gabung_per_akun_pajak():
    s = KM.susun("out", BANK, [_baris(A1, 1_000_000, 110_000, "PPN-12-IN"), _baris(A2, 200_000, 22_000, "PPN-12-IN")], "Bayar")
    assert s["jumlah"] == 1_332_000 and _seimbang(s["jurnal"])
    assert s["jurnal"][-1] == (BANK, Decimal(0), Decimal(1_332_000), "Bayar")
    pajak = [j for j in s["jurnal"] if j[0] == PPN_COA]
    assert len(pajak) == 1 and pajak[0][1] == 132_000       # digabung, Dr (masukan)


class _Conn:
    def __init__(self, flag=True):
        self.flag = flag

    async def fetchval(self, sql, *a):
        if len(a) == 2 and a[1] == "kasbank_kunci_rekon_v1":  # C3: flag kunci rekon MATI di tes C1 (perilaku lama)
            return False
        return self.flag

    async def fetch(self, sql, *a):
        return [TC11] if "tax_codes" in sql else []


def _rencana(body, flag=True, pratinjau=True, monkeypatch=None):
    bl = Blok(pratinjau)
    hasil = {"blocks": bl.daftar, "akun": None, "baris": [], "saldo": []}
    a = {"id": "ba", "account_name": "BCA", "account_type": "bank", "coa_id": BANK, "is_active": True, "saldo": Decimal(10_000_000)}
    r = asyncio.run(KM.rencana(_Conn(flag), "t", "ba", body, pratinjau, bl, hasil, a))
    return r, bl


@pytest.fixture(autouse=True)
def _tambal(monkeypatch):
    async def lawan(conn, tid, bl, a, mentah):
        return UUID(str(mentah))

    async def periode(conn, tid, tgl, bl):
        return None
    monkeypatch.setattr(KT, "cek_akun_lawan", lawan)
    monkeypatch.setattr(KM, "periode_terbuka", periode)


def _body(arah="in", tax=True):
    return NS(direction=arah, transaction_date="2026-12-03", description="Setoran",
              baris=[NS(account_id=str(A1), amount=1_000_000, memo=None, tax_code_id="11111111-1111-1111-1111-111111111111" if tax else None),
                     NS(account_id=str(A2), amount=500_000, memo="B", tax_code_id=None)])


def test_rencana_flag_mati_blok():
    r, bl = _rencana(_body(), flag=False)
    assert bl.daftar[0]["code"] == "MULTIBARIS_BELUM_AKTIF" and r["baris"] == []


def test_rencana_hidup_total_sama_jurnal():
    r, bl = _rencana(_body("in", tax=False))
    assert not bl.daftar and r["jumlah"] == 1_500_000 and _seimbang(r["baris"]) and r["saldo"][0]["sesudah"] == Decimal(11_500_000)
    assert [b["amount"] for b in r["baris_rinci"]] == [1_000_000, 500_000]


def test_rencana_keluar_kas_minus(monkeypatch):
    async def _mati(conn, tid):
        return False
    import app.services.kasbank_tulis as _KT
    monkeypatch.setattr(_KT, "minus_izin", _mati)  # butir 26: flag saldo-minus MATI = KAS_MINUS (putusan 6 Nov)
    bl = Blok(True)
    hasil = {"blocks": bl.daftar, "akun": None, "baris": [], "saldo": []}
    a = {"id": "ba", "account_name": "Kas", "account_type": "cash", "coa_id": BANK, "is_active": True, "saldo": Decimal(100_000)}
    asyncio.run(KM.rencana(_Conn(), "t", "ba", _body("out", tax=False), True, bl, hasil, a))
    assert [b["code"] for b in bl.daftar] == ["KAS_MINUS"]


def test_total_header_sama_sigma_baris_plus_pajak():
    """c: jumlah header (yang jadi bank_transactions.amount) = Σ baris + Σ pajak = sisi bank jurnal."""
    baris = [_baris(A1, 1_000_000, 110_000, "PPN-11-OUT"), _baris(A2, 500_000), _baris(A2, 7, 1, "PPN-11-OUT")]
    s = KM.susun("in", BANK, baris, "x")
    assert s["jumlah"] == sum(b["amount"] + b["tax_amount"] for b in baris) == 1_610_008
    assert s["jurnal"][0][1] == s["jumlah"] and s["pajak_total"] == 110_001
    assert sum(r["amount"] for r in s["baris_rinci"]) + s["pajak_total"] == s["jumlah"]


def test_pajak_tiap_baris_dibulatkan_sendiri_lalu_dijumlah():
    """b: pajak dihitung PER BARIS (ROUND_HALF_UP) lalu dijumlah; bukan pajak dari total."""
    assert KM.hitung_pajak(5, TC11) == 1 and KM.hitung_pajak(4, TC11) == 0 and KM.hitung_pajak(45, TC11) == 5   # 0,55->1; 0,44->0; 4,95->5
    assert KM.hitung_pajak(1_000_000, {**TC11, "rate": Decimal("11.5")}) == 115_000
