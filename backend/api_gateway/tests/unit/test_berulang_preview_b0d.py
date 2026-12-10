"""B0d Kas & Bank: POST /api/bank-recurring/preview (pratinjau buat templat berulang, READ ONLY) + teks jadwal dari server (jadwal_text/mulai_text/berakhir_text
di daftar/respons buat/pratinjau). Penentu SAMA dengan POST buat: KB.periksa_jadwal + KB.badan + KT.rencana_tx_manual (struktural = blok, keadaan = peringatan)."""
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

T = "kaos-biru-konveksi"
BA, KAS, BEBAN = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
UNIT = Path(__file__).parent


def jalan(c):
    return asyncio.run(c)


class Kon:
    async def fetch(self, sql, *a):
        return [{"id": BEBAN, "account_name": "Beban Sewa"}]


class KT:
    """Hanya penentu yang diganti (butuh DB penuh); keluaran() = ASLI supaya bentuk pratinjau diuji nyata."""
    def __init__(self, blocks=(), peringatan=(), akun=True):
        self.blocks, self.peringatan, self.akun, self.dipanggil = list(blocks), list(peringatan), akun, 0

    async def rencana_tx_manual(self, conn, tid, ba_id, body, pratinjau):
        self.dipanggil += 1
        assert pratinjau is True and ba_id == BA
        return {"blocks": self.blocks, "peringatan": self.peringatan, "jumlah": body.amount,
                "akun": {"account_name": "BCA Toko", "saldo": 5000000} if self.akun else None,
                "baris": [(BEBAN, 2000000, 0, "Sewa"), (KAS, 0, 2000000, "Sewa")], "saldo": [{"bank_account_id": str(BA), "sebelum": 5000000, "sesudah": 3000000}]}

    keluaran = staticmethod(KT_ASLI.keluaran)


def payload(**kw):
    return {"direction": "out", "transaction_type": "expense", "amount": 2000000, "description": "Sewa", "contra_account_id": str(BEBAN), **kw}


def templat(**kw):
    d = dict(nama="Sewa", bank_account_id=BA, payload=payload(), frequency="monthly", interval_count=2, start_date=date(2026, 12, 1), end_date=date(2027, 12, 1))
    return R.TemplatBaru(**{**d, **kw})


def pratinjau(body, kt=None):
    kt = kt or KT()
    return jalan(KB.pratinjau(Kon(), T, body, R._bersih(body.payload), CreateManualTransactionRequest, kt)), kt


# ---------------------------------------------------------------- teks jadwal
def test_teks_jadwal_dari_server():
    assert KB.teks_jadwal("monthly", 2, date(2026, 12, 1), date(2027, 12, 1)) == {"jadwal_text": "Setiap 2 bulan", "mulai_text": "1 Des 2026", "berakhir_text": "1 Des 2027"}
    assert KB.teks_jadwal("weekly", 1, "2026-12-01", None) == {"jadwal_text": "Setiap minggu", "mulai_text": "1 Des 2026", "berakhir_text": None}   # teks ISO (baris perkaya)


def test_kemunculan_berikut():
    assert KB.kemunculan_berikut_text(date(2026, 12, 1), "monthly", 2, None) == "1 Feb 2027"
    assert KB.kemunculan_berikut_text(date(2026, 12, 1), "monthly", 2, date(2027, 1, 31)) is None      # berakhir lebih dulu
    assert KB.kemunculan_berikut_text(date(2026, 12, 1), "ngawur", 1, None) is None                    # frekuensi tak sah: tak melempar


def test_perkaya_memuat_teks_jadwal_dan_frekuensi_text_lama():
    b = {"id": "x", "bank_account_id": str(BA), "payload": payload(), "frequency": "quarterly", "interval_count": 1, "start_date": "2026-12-01",
         "end_date": None, "next_date": "2026-12-01", "status": "active", "jumlah_dibuat": 0}
    o = jalan(KB.perkaya(Kon2(), T, [b]))[0]
    assert (o["jadwal_text"], o["mulai_text"], o["berakhir_text"], o["frekuensi_text"]) == ("Setiap kuartal", "1 Des 2026", None, "Setiap kuartal")


class Kon2(Kon):
    async def fetch(self, sql, *a):
        if "bank_accounts" in sql:
            return [{"id": BA, "account_name": "BCA Toko"}]
        if "chart_of_accounts" in sql:
            return [{"id": BEBAN, "name": "Beban Sewa"}]
        return []


# ---------------------------------------------------------------- pratinjau
def test_pratinjau_sah_memuat_jurnal_saldo_teks_dan_kalimat():
    o, kt = pratinjau(templat())
    assert o["ok"] is True and o["blocks"] == [] and kt.dipanggil == 1
    assert (o["jadwal_text"], o["mulai_text"], o["berakhir_text"], o["kemunculan_berikut_text"]) == ("Setiap 2 bulan", "1 Des 2026", "1 Des 2027", "1 Feb 2027")
    assert [(j["account_name"], j["debit"], j["credit"]) for j in o["jurnal"]][0][0] == "Beban Sewa" and len(o["jurnal"]) == 2 and o["saldo"][0]["minus"] is False
    assert o["kalimat"] == "BCA Toko: Uang Keluar Rp 2.000.000, setiap 2 bulan mulai 1 Des 2026, berakhir 1 Des 2027."
    assert o["payload"] == payload()


def test_tanpa_tanggal_berakhir_berakhir_text_null():
    o, _ = pratinjau(templat(end_date=None))
    assert o["berakhir_text"] is None and o["kalimat"] == "BCA Toko: Uang Keluar Rp 2.000.000, setiap 2 bulan mulai 1 Des 2026."


@pytest.mark.parametrize("kw,kode,medan", [
    (dict(end_date=date(2026, 11, 1)), "BERULANG_JADWAL_TIDAK_SAH", "end_date"),
    (dict(frequency="ngawur"), "BERULANG_FREKUENSI_TIDAK_SAH", "frequency"),
])
def test_jadwal_tak_sah_jadi_blok_sebelum_simpan(kw, kode, medan):
    o, _ = pratinjau(templat(**kw))
    assert o["ok"] is False and [(b["code"], b["field"]) for b in o["blocks"]] == [(kode, medan)] and o["kalimat"] is None


def test_templat_tak_sah_skema_jadi_blok_dan_penentu_tak_dipanggil():
    o, kt = pratinjau(templat(payload=payload(amount=-5)))
    assert o["ok"] is False and o["blocks"][0]["code"] == "BERULANG_TEMPLAT_TIDAK_SAH" and o["blocks"][0]["field"] == "payload" and kt.dipanggil == 0


def test_blok_struktural_rencana_jadi_blok_templat_tak_sah():
    o, _ = pratinjau(templat(), KT(blocks=[{"code": "REKENING_NONAKTIF", "message": "Akun ini nonaktif.", "status": 400}]))
    assert o["ok"] is False and o["blocks"][0]["code"] == "BERULANG_TEMPLAT_TIDAK_SAH" and "REKENING_NONAKTIF: Akun ini nonaktif." in o["blocks"][0]["message"]


def test_blok_keadaan_jadi_peringatan_bukan_blok_sama_dengan_post_buat():
    o, _ = pratinjau(templat(), KT(blocks=[{"code": "KAS_MINUS", "message": "Saldo kas akan minus.", "status": 400},
                                           {"code": "PERIODE_TERTUTUP", "message": "Periode tutup.", "status": 400}]))
    assert o["ok"] is True and o["blocks"] == []
    assert [p["code"] for p in o["peringatan"]] == ["KAS_MINUS", "PERIODE_TERTUTUP"] and o["peringatan"][0]["message"] == "Pada kemunculan pertama (1 Des 2026): Saldo kas akan minus."


def test_peringatan_penentu_ikut_tampil():
    o, _ = pratinjau(templat(), KT(peringatan=[{"code": "NOMINAL_SANGAT_KECIL", "message": "Nominal sangat kecil, benar?"}]))
    assert o["peringatan"][0]["code"] == "NOMINAL_SANGAT_KECIL"


# ---------------------------------------------------------------- penyambungan rute / izin / inventaris
def test_rute_pratinjau_readonly_siap_dulu_izin_dan_inventaris():
    src = inspect.getsource(R.pratinjau)
    assert "conn.transaction(readonly=True)" in src and src.index("KB.siap(") > src.index("readonly=True") and "INSERT" not in src and "execute(" not in src
    assert ("POST", "/preview") in {(m, r.path) for r in R.router.routes for m in getattr(r, "methods", ())}
    pola = [p for p in PM.ROUTE_PERMISSIONS if p[0].startswith("^/api/bank-recurring/preview")]
    assert pola and pola[0][1:] == (["POST"], "kas_bank", "C")                       # salinan izin rute buat (butir 6)
    buat = [p for p in PM.ROUTE_PERMISSIONS if p[0] == "^/api/bank-recurring$" and p[1] == ["POST"]][0]
    assert pola[0][1:] == buat[1:]
    assert "POST /api/bank-recurring/preview" in (UNIT / "inventaris_rute_tulis.txt").read_text().splitlines()
    assert KB.FLAG == "kasbank_berulang_v1"
