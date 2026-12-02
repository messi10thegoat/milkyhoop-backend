"""PENGAMAN giro (BE3 2 Des 2026, GO MASTER): kode tetap 1-10600/2-10500 di CoA seed = Persediaan / Uang Muka Pelanggan -> tulis giro 409
GIRO_AKUN_BELUM_DIATUR, nol jurnal (fail-closed). grapgrap TIDAK diukur (data grapgrap = izin pemilik)."""
import asyncio
import pathlib
import re

import pytest

from app.routers import cheques as C
from app.services.galat_berkode import GalatBerkode

SRC = (pathlib.Path(__file__).resolve().parents[2] / "app" / "routers" / "cheques.py").read_text()


class _Conn:
    def __init__(self, akun):
        self.akun = akun

    async def fetchrow(self, sql, tid, kode):
        return self.akun.get(kode)


SEED_KAOS = {"1-10600": {"id": "a1", "account_type": "ASSET", "name": "Persediaan Barang Dagangan"},
             "2-10500": {"id": "a2", "account_type": "LIABILITY", "name": "Uang Muka Pelanggan"}}


@pytest.mark.parametrize("jenis", ["received", "issued"])
def test_coa_seed_kaos_ditolak_409(jenis):
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(C._akun_giro(_Conn(SEED_KAOS), "kaos-biru-konveksi", jenis))
    assert e.value.status_code == 409 and e.value.code == "GIRO_AKUN_BELUM_DIATUR"


def test_akun_giro_sungguhan_lolos_dan_tipe_salah_ditolak():
    benar = {"1-10600": {"id": "g1", "account_type": "ASSET", "name": "Giro Diterima"},
             "2-10500": {"id": "g2", "account_type": "LIABILITY", "name": "Cek/Giro Diberikan"}}
    assert asyncio.run(C._akun_giro(_Conn(benar), "t", "received")) == "g1"
    assert asyncio.run(C._akun_giro(_Conn(benar), "t", "issued")) == "g2"
    salah_tipe = {"1-10600": {"id": "x", "account_type": "LIABILITY", "name": "Giro Diterima"}}
    for akun in (salah_tipe, {}):
        with pytest.raises(GalatBerkode):
            asyncio.run(C._akun_giro(_Conn(akun), "t", "received"))


def _badan(fungsi):
    i = SRC.index(f"async def {fungsi}(")
    j = SRC.find("\n@router.", i)
    return SRC[i:j if j > 0 else None]


@pytest.mark.parametrize("fungsi", ["receive_cheque", "issue_cheque", "deposit_cheque", "clear_cheque", "bounce_cheque", "cancel_cheque"])
def test_tiap_rute_tulis_memanggil_pengaman_sebelum_tulis(fungsi):
    b = _badan(fungsi)
    assert "_akun_giro(" in b, fungsi
    tulis = [m.start() for m in re.finditer(r"INSERT INTO|UPDATE cheques|create_journal_entry\(|create_reversal_journal\(", b)]
    assert tulis and b.index("_akun_giro(") < min(tulis), fungsi   # nol jurnal/tulis sebelum pengaman


def test_tak_ada_lagi_resolve_kode_tetap_giro():
    assert not re.search(r"resolve_account_id\(\s*conn, ctx\[\"tenant_id\"\], CHEQUES_(RECEIVABLE|PAYABLE)", SRC)
