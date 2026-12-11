"""FE2 #17 berulang (11 Des 2026): (1) POST /{id}/generate/preview READ ONLY, penentu SAMA dengan generate (KB.periksa_jalan + badan + KT.rencana_tx_manual
+ KT.keluaran); (2b) riwayat = transaksi TERAKHIR + jumlah_dibuat (0 migrasi); (3) arah_text + last_date_text; (4) aksi_tersedia.hapus (penentu = DELETE)."""
import asyncio
import inspect
import uuid
from datetime import date
from pathlib import Path

import pytest

from app.middleware import permission_middleware as PM
from app.routers import bank_recurring as R
from app.schemas.bank_accounts import CreateManualTransactionRequest
from app.services import kasbank_berulang as KB
from app.services import kasbank_tulis as KT_ASLI
from app.services.galat_berkode import GalatBerkode

T = "kaos-biru-konveksi"
ID, BA, KAS, BEBAN, TX = (uuid.uuid4() for _ in range(5))
UNIT = Path(__file__).parent
JADWAL = date(2026, 12, 1)


def jalan(c):
    return asyncio.run(c)


def baris_templat(**kw):
    d = {"id": ID, "tenant_id": T, "bank_account_id": BA, "status": "active", "next_date": JADWAL, "end_date": None, "start_date": date(2026, 1, 1),
         "frequency": "monthly", "interval_count": 1, "jumlah_dibuat": 0, "last_date": None, "last_bank_transaction_id": None,
         "payload": {"direction": "out", "transaction_type": "expense", "amount": 2000000, "description": "Sewa", "contra_account_id": str(BEBAN)}}
    return {**d, **kw}


class Kon:
    def __init__(self, t=None, tx=None):
        self.t, self.tx, self.sql = t, tx, []

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        if sql == KB.SQL_BACA:
            assert a == (ID, T)
            return self.t
        if sql == KB.SQL_TX_TERAKHIR:
            return self.tx
        raise AssertionError(sql)

    async def fetch(self, sql, *a):
        return [{"id": BEBAN, "account_name": "Beban Sewa"}]

    async def execute(self, sql, *a):
        raise AssertionError("pratinjau tak boleh menulis/mengunci: " + sql)


class KT:
    def __init__(self, blocks=()):
        self.blocks, self.dipanggil = list(blocks), []

    async def rencana_tx_manual(self, conn, tid, ba_id, body, pratinjau):
        self.dipanggil.append((ba_id, body.transaction_date, pratinjau))
        return {"blocks": self.blocks, "peringatan": [], "jumlah": body.amount, "akun": {"account_name": "BCA", "saldo": 5000000},
                "baris": [(BEBAN, 2000000, 0, "Sewa"), (KAS, 0, 2000000, "Sewa")], "saldo": [{"bank_account_id": str(BA), "sebelum": 5000000, "sesudah": 3000000}]}

    keluaran = staticmethod(KT_ASLI.keluaran)


def pratinjau(t, tgl=JADWAL, kt=None):
    kt = kt or KT()
    return jalan(KB.pratinjau_jalan(Kon(t), T, ID, tgl, CreateManualTransactionRequest, kt)), kt


# ---------------------------------------------------------------- (1) generate/preview
def test_pratinjau_jalan_sah_memuat_jurnal_saldo_kemunculan_itu():
    out, kt = pratinjau(baris_templat())
    assert out["ok"] and not out["blocks"] and len(out["jurnal"]) == 2 and float(out["saldo"][0]["sesudah"]) == 3000000
    assert kt.dipanggil == [(BA, JADWAL, True)] and out["tanggal"] == "2026-12-01" and out["tanggal_text"]


@pytest.mark.parametrize("t,tgl,kode", [
    (baris_templat(status="paused"), JADWAL, "BERULANG_TIDAK_AKTIF"),
    (baris_templat(status="ended"), JADWAL, "BERULANG_TIDAK_AKTIF"),
    (baris_templat(end_date=date(2026, 11, 30)), JADWAL, "BERULANG_TIDAK_AKTIF"),
    (baris_templat(), date(2026, 11, 1), "BERULANG_SUDAH_DIBUAT"),
])
def test_predikat_sama_dengan_generate_jadi_blok(t, tgl, kode):
    out, kt = pratinjau(t, tgl)
    assert not out["ok"] and out["blocks"][0]["code"] == kode and kt.dipanggil == []
    with pytest.raises(GalatBerkode) as e:           # generate menolak dengan kode YANG SAMA
        KB.periksa_jalan(t, tgl)
    assert e.value.code == kode


def test_blok_penentu_ikut_tampil():
    out, _ = pratinjau(baris_templat(), kt=KT(blocks=[{"code": "PERIODE_TERTUTUP", "message": "Periode tutup", "status": 400}]))
    assert not out["ok"] and out["blocks"][0]["code"] == "PERIODE_TERTUTUP"


def test_tak_ditemukan_404():
    with pytest.raises(GalatBerkode) as e:
        pratinjau(None)
    assert (e.value.status_code, e.value.code) == (404, "BERULANG_TIDAK_DITEMUKAN")


def test_eksekusi_memakai_predikat_bersama():
    src = inspect.getsource(KB.eksekusi)
    assert "periksa_jalan(t, tanggal_jadwal)" in src and "BERULANG_SUDAH_DIBUAT" not in src


def test_rute_readonly_izin_salinan_generate_dan_inventaris():
    src = inspect.getsource(R.pratinjau_jalankan)
    assert "conn.transaction(readonly=True)" in src and src.index("KB.siap(") > src.index("readonly=True") and "execute(" not in src
    assert ("POST", "/{templat_id}/generate/preview") in {(m, r.path) for r in R.router.routes for m in getattr(r, "methods", ())}
    pola = [p for p in PM.ROUTE_PERMISSIONS if p[0] == r"^/api/bank-recurring/[^/]+/generate/preview$"]
    gen = [p for p in PM.ROUTE_PERMISSIONS if p[0] == r"^/api/bank-recurring/[^/]+/generate$"]
    assert pola and gen and pola[0][1:] == gen[0][1:] == (["POST"], "kas_bank", "C")
    assert "POST /api/bank-recurring/{templat_id}/generate/preview" in (UNIT / "inventaris_rute_tulis.txt").read_text().splitlines()


# ---------------------------------------------------------------- (2b) riwayat
def test_riwayat_tanpa_transaksi():
    out = jalan(KB.riwayat(Kon(), T, {"jumlah_dibuat": 0, "last_bank_transaction_id": None}))
    assert out == {"jumlah_dibuat": 0, "jumlah_dibuat_text": "Belum ada transaksi dibuat", "transaksi_terakhir": None}


def test_riwayat_transaksi_terakhir_dengan_teks():
    tx = {"id": TX, "transaction_date": date(2026, 11, 1), "amount": -2000000, "description": "Sewa", "status": "POSTED", "journal_number": "JV-2611-0001"}
    out = jalan(KB.riwayat(Kon(tx=tx), T, {"jumlah_dibuat": 3, "last_bank_transaction_id": str(TX)}))
    assert out["jumlah_dibuat_text"] == "3 transaksi dibuat"
    tt = out["transaksi_terakhir"]
    assert tt["bank_transaction_id"] == str(TX) and tt["journal_number"] == "JV-2611-0001" and tt["tanggal_text"] and tt["amount_text"] == "2.000.000"


def test_rincian_memuat_riwayat():
    assert 'KB.riwayat(conn, ctx["tenant_id"], d)' in inspect.getsource(R.rincian)


# ---------------------------------------------------------------- (3) teks + (4) hapus
def test_arah_text():
    assert KB.arah_text({"direction": "in"}) == "Uang Masuk" and KB.arah_text({"direction": "out"}) == "Uang Keluar" and KB.arah_text({}) is None


@pytest.mark.parametrize("st", ["active", "paused", "ended"])
def test_hapus_selalu_tersedia_sama_dengan_delete(st):
    a = KB.aksi_tersedia({"status": st, "next_date": "2026-12-01", "end_date": None})
    assert a["hapus"] == {"tersedia": True, "alasan": None}
    assert "status" not in inspect.getsource(R.hapus)   # DELETE tak memeriksa status: hanya 404


def test_model_aksi_memuat_hapus():
    assert "hapus" in R.AksiTersediaBerulang.model_fields


def test_perkaya_memuat_arah_dan_last_date_text():
    class K:
        async def fetch(self, sql, *a):
            return []
    b = {"id": str(ID), "bank_account_id": str(BA), "payload": baris_templat()["payload"], "frequency": "monthly", "interval_count": 1,
         "start_date": "2026-01-01", "end_date": None, "next_date": "2026-12-01", "last_date": "2026-11-01", "status": "active", "jumlah_dibuat": 1}
    out = jalan(KB.perkaya(K(), T, [b]))[0]
    assert out["arah_text"] == "Uang Keluar" and out["last_date_text"] and out["aksi_tersedia"]["hapus"]["tersedia"]
