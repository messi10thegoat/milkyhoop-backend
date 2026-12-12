"""Tiket 12 Des (pemilik LANGSUNG): metode pembayaran mengikuti JENIS akun Kas/Bank (pola Accurate/QuickBooks).
Server menyediakan pilihan per jenis (GET .../metode-bayar) + validasi 400 METODE_TIDAK_COCOK di balik flag gelap metode_bayar_ikut_akun_v1. Jurnal tak berubah."""
import asyncio
import inspect

import pytest

from app.middleware import permission_middleware as PM
from app.routers import bill_payments as BP, receive_payments as RP
from app.services import bayar_keluar_rencana as BR
from app.utils import metode_pembayaran as MP


def test_daftar_metode_per_jenis_akun():
    kas = MP.daftar_metode("cash")
    assert [m["kode"] for m in kas["metode"]] == ["cash"] and kas["bawaan"] == "cash" and kas["satu_pilihan"] is True and kas["metode"][0]["label"] == "Tunai"
    assert [m["kode"] for m in MP.daftar_metode("petty_cash")["metode"]] == ["cash"]
    bank = MP.daftar_metode("bank")
    assert [m["kode"] for m in bank["metode"]] == ["bank_transfer", "giro"] and bank["bawaan"] == "bank_transfer" and bank["satu_pilihan"] is False
    assert [m["label"] for m in bank["metode"]] == ["Transfer Bank", "Giro"]
    assert [m["kode"] for m in MP.daftar_metode("e_wallet")["metode"]] == ["e_wallet"]
    assert [m["kode"] for m in MP.daftar_metode("credit_card")["metode"]] == ["bank_transfer"]
    tak = MP.daftar_metode(None)                       # CoA tanpa baris bank_accounts: perilaku lama (semua pilihan sah)
    assert tak["bawaan"] == "bank_transfer" and {m["kode"] for m in tak["metode"]} == {"bank_transfer", "cash", "e_wallet", "giro"}


class _C:
    def __init__(self, flag, jenis):
        self.flag, self.jenis, self.q = flag, jenis, []

    async def fetchval(self, sql, *a):
        self.q.append(sql)
        if "tenant_features" in sql:
            return self.flag
        return self.jenis


def _p(flag, jenis, metode):
    return asyncio.run(MP.periksa_metode_cocok(_C(flag, jenis), "t1", "00000000-0000-0000-0000-000000000001", metode))


@pytest.mark.parametrize("jenis,metode", [("cash", "giro"), ("cash", "bank_transfer"), ("cash", "e_wallet"), ("bank", "cash"), ("e_wallet", "giro"), ("credit_card", "giro")])
def test_flag_nyala_metode_tak_cocok_ditolak_dengan_pesan(jenis, metode):
    r = _p(True, jenis, metode)
    assert r and r[0] == "METODE_TIDAK_COCOK" and "Pilihan:" in r[1]


@pytest.mark.parametrize("jenis,metode", [("cash", "cash"), ("bank", "bank_transfer"), ("bank", "giro"), ("e_wallet", "e_wallet"), ("petty_cash", "cash")])
def test_flag_nyala_metode_cocok_lolos(jenis, metode):
    assert _p(True, jenis, metode) is None


def test_flag_mati_tanpa_metode_atau_jenis_tak_dikenal_perilaku_lama():
    c = _C(False, "cash")
    assert asyncio.run(MP.periksa_metode_cocok(c, "t1", "x", "giro")) is None and len(c.q) == 1          # hanya baca flag
    assert _p(True, "cash", None) is None and _p(True, "cash", "") is None
    assert _p(True, None, "giro") is None                                                                # CoA tanpa bank_accounts (mis. penampung)


def test_pesan_menyebut_jenis_dan_pilihan():
    r = _p(True, "cash", "giro")
    assert r[1] == "Metode Giro tidak tersedia untuk akun kas. Pilihan: Tunai."


def test_rute_metode_bayar_terdaftar_sebelum_rute_dinamis_dan_izin_baca():
    for R, dinamis in ((RP, "/{payment_id}"), (BP, "/{payment_id}")):
        paths = [r.path for r in R.router.routes if "GET" in getattr(r, "methods", ())]
        assert "/metode-bayar" in paths, R.__name__
        dyn = [p for p in paths if p.startswith("/{") and p.count("/") == 1]
        assert dyn and paths.index("/metode-bayar") < paths.index(dyn[0]), (R.__name__, paths)
    assert PM.izin_untuk_jalur("/api/receive-payments/metode-bayar", "GET") == ("receive_payment", "R")
    assert PM.izin_untuk_jalur("/api/bill-payments/metode-bayar", "GET") == ("send_payment", "R")


def test_validasi_terpasang_di_penentu_bersama_penerimaan_dan_pembayaran():
    assert "periksa_metode_cocok(" in inspect.getsource(RP._periksa_penerimaan)
    src = inspect.getsource(BR.rencana_bayar)
    assert "periksa_metode_cocok(" in src and 'bl.galat(_tak[0], 400' in src


# ---- r3: uang muka (kosakata cash|transfer|check[|giro]) + bayar tagihan cepat ----
from app.routers import customer_deposits as CD, vendor_deposits as VD  # noqa: E402
from app.services import uang_muka_vendor_rencana as UV  # noqa: E402


def test_daftar_metode_uang_muka_peta_accurate():
    d = MP.daftar_metode_uang_muka
    assert [m["kode"] for m in d("cash")["metode"]] == ["cash"] and d("cash")["satu_pilihan"] is True
    b = d("bank")
    assert [m["kode"] for m in b["metode"]] == ["transfer", "check"] and b["bawaan"] == "transfer" and [m["label"] for m in b["metode"]] == ["Transfer Bank", "Cek"]
    assert [m["kode"] for m in d("bank", "vendor")["metode"]] == ["transfer", "check", "giro"]
    assert [m["kode"] for m in d("e_wallet")["metode"]] == ["transfer"] and [m["kode"] for m in d("credit_card", "vendor")["metode"]] == ["transfer"]
    assert d(None)["bawaan"] == "transfer"                        # jenis tak dikenal: semua pilihan lama


def _pu(flag, jenis, metode, pihak="pelanggan"):
    return asyncio.run(MP.periksa_metode_uang_muka(_C(flag, jenis), "t1", "00000000-0000-0000-0000-000000000001", metode, pihak))


@pytest.mark.parametrize("jenis,metode,pihak", [("cash", "transfer", "pelanggan"), ("cash", "check", "vendor"), ("bank", "cash", "pelanggan"), ("bank", "giro", "pelanggan"), ("e_wallet", "check", "vendor")])
def test_uang_muka_tak_cocok_ditolak(jenis, metode, pihak):
    r = _pu(True, jenis, metode, pihak)
    assert r and r[0] == "METODE_TIDAK_COCOK" and "Pilihan:" in r[1]


@pytest.mark.parametrize("jenis,metode,pihak", [("cash", "cash", "pelanggan"), ("bank", "transfer", "pelanggan"), ("bank", "check", "pelanggan"), ("bank", "giro", "vendor"), ("cash", "other", "pelanggan")])
def test_uang_muka_cocok_atau_other_lama_lolos(jenis, metode, pihak):
    assert _pu(True, jenis, metode, pihak) is None


def test_uang_muka_flag_mati_atau_tanpa_metode_lama():
    assert _pu(False, "cash", "transfer") is None and _pu(True, "cash", None) is None and _pu(True, None, "check") is None


def test_kabel_uang_muka_bayar_cepat_dan_rute():
    assert "periksa_metode_uang_muka(" in inspect.getsource(CD.rencana_buat_dp) and "METODE_TIDAK_COCOK" in inspect.getsource(CD.rencana_buat_dp)
    assert "periksa_metode_uang_muka(" in inspect.getsource(UV.rencana_buat)
    src = inspect.getsource(BR.rencana_bayar_tagihan)
    assert "METODE_PER_JENIS" in src and "metode_bayar_ikut_akun_v1" in src and 'blok("METODE_TIDAK_COCOK"' in src
    assert "if _m and _boleh and _m not in _boleh and await conn.fetchval(" in src      # logika tolak (sabotase: dimatikan -> merah)
    for R in (CD, VD):
        paths = [r.path for r in R.router.routes if "GET" in getattr(r, "methods", ())]
        dyn = [p for p in paths if p.startswith("/{") and p.count("/") == 1]
        assert "/metode-bayar" in paths and paths.index("/metode-bayar") < paths.index(dyn[0]), R.__name__
    assert PM.izin_untuk_jalur("/api/customer-deposits/metode-bayar", "GET") == ("customer_deposit", "R")
    assert PM.izin_untuk_jalur("/api/vendor-deposits/metode-bayar", "GET") == ("vendor_deposit", "R")
