"""C5 transaksi berulang Kas & Bank (4 Des 2026): flag mati = tabel tak dikueri; flag nyala tanpa tabel = galat berkode 503 (bukan 500);
generate = penulis Uang Masuk/Keluar yang SAMA + kunci penasihat; klik ganda (tanggal_jadwal basi) = SATU transaksi; tanggal berikut tak melayang."""
import asyncio
import json
from datetime import date
from uuid import uuid4

import pytest

from app.schemas.bank_accounts import CreateManualTransactionRequest as M
from app.services import kasbank_berulang as KB
from app.services import kasbank_tulis as KT
from app.services.galat_berkode import GalatBerkode
from decimal import Decimal as D
from tests.unit.test_kasbank_b8 import LAWAN, T, _C, _akun

TGL = date(2026, 1, 31)


class _CB(_C):
    """_C + flag C5 + tabel templat. templat = dict baris (diubah SQL_MAJU seperti DB); tabel=False = to_regclass NULL."""

    def __init__(self, *a, flag=True, tabel=True, templat=None, **k):
        super().__init__(*a, **k)
        self.flag, self.tabel, self.t, self.sql = flag, tabel, templat, []

    async def fetchval(self, sql, *a):
        self.sql.append(sql)
        if sql == KB.SQL_FLAG:
            return self.flag if a == (T, KB.FLAG) else False
        if sql == KB.SQL_TABEL:
            return self.tabel
        return await super().fetchval(sql, *a)

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        if sql == KB.SQL_BACA_KUNCI:
            return dict(self.t) if self.t and self.t["id"] == a[0] and a[1] == T else None
        return await super().fetchrow(sql, *a)

    async def execute(self, sql, *a):
        self.sql.append(sql)
        if sql == KB.SQL_MAJU:
            _, _, last, txn, berikut, status = a
            self.t.update(jumlah_dibuat=self.t["jumlah_dibuat"] + 1, last_date=last, next_date=berikut, status=status)
        return await super().execute(sql, *a)


def _templat(akun, **o):
    t = {"id": uuid4(), "tenant_id": T, "bank_account_id": akun["id"], "frequency": "monthly", "interval_count": 1, "start_date": TGL,
         "end_date": None, "next_date": TGL, "status": "active", "jumlah_dibuat": 0,
         "payload": json.dumps({"direction": "in", "amount": 5000, "description": "Sewa", "contra_account_id": str(LAWAN)})}
    t.update(o)
    return t


def run(c):
    return asyncio.run(c)


CTX = {"tenant_id": T, "user_id": uuid4()}


def _txn(c):
    return [a for s, a in c.tulis if "INSERT INTO bank_transactions" in s]


def test_flag_mati_tabel_tak_disentuh_dan_galat_berkode():
    c = _CB(flag=False)
    with pytest.raises(GalatBerkode) as e:
        run(KB.siap(c, T))
    assert (e.value.status_code, e.value.code) == (403, "BERULANG_NONAKTIF")
    assert KB.SQL_TABEL not in c.sql and not any(KB.TABEL in s for s in c.sql)


def test_flag_nyala_tanpa_tabel_503_berkode_bukan_500():
    c = _CB(flag=True, tabel=False)
    with pytest.raises(GalatBerkode) as e:
        run(KB.siap(c, T))
    assert (e.value.status_code, e.value.code) == (503, "BERULANG_TABEL_BELUM_ADA")
    assert not any(s.startswith("SELECT * FROM") for s in c.sql)
    run(KB.siap(_CB(flag=True, tabel=True), T))   # keduanya ada = lolos


def test_tanggal_berikut_dari_titik_awal_tak_melayang():
    assert [KB.tanggal_ke(TGL, "monthly", 1, n).isoformat() for n in range(4)] == ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30"]
    assert KB.tanggal_ke(TGL, "quarterly", 1, 1).isoformat() == "2026-04-30"
    assert KB.tanggal_ke(TGL, "weekly", 2, 1).isoformat() == "2026-02-14"
    assert KB.tanggal_ke(TGL, "yearly", 1, 1).isoformat() == "2027-01-31"
    assert KB.tanggal_ke(TGL, "daily", 1, 3).isoformat() == "2026-02-03"
    with pytest.raises(GalatBerkode):
        KB.tanggal_ke(TGL, "kapan-saja", 1, 1)


def test_generate_menulis_satu_transaksi_dan_maju_jadwal():
    a = _akun("bank", 10 ** 6, nama="BCA")
    t = _templat(a)
    c = _CB([a], templat=t)
    h = run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    assert len(_txn(c)) == 1 and h["tanggal"] == "2026-01-31" and h["next_date"] == "2026-02-28" and h["jumlah_dibuat"] == 1
    assert c.t["next_date"] == date(2026, 2, 28) and c.t["status"] == "active"
    assert _txn(c)[0][3] == TGL          # tanggal transaksi = jadwal, bukan hari ini
    assert KB.SQL_KUNCI_TEMPLAT in c.sql and c.sql.index(KB.SQL_KUNCI_TEMPLAT) < c.sql.index(KB.SQL_BACA_KUNCI)   # kunci templat dulu


def test_klik_ganda_menghasilkan_satu_transaksi():
    a = _akun("bank", 10 ** 6, nama="BCA")
    t = _templat(a)
    c = _CB([a], templat=t)
    run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    with pytest.raises(GalatBerkode) as e:     # klik kedua masih membawa tanggal_jadwal lama
        run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    assert (e.value.status_code, e.value.code) == (409, "BERULANG_SUDAH_DIBUAT")
    assert len(_txn(c)) == 1 and c.t["jumlah_dibuat"] == 1


def test_pagar_penulis_sama_menolak_dan_jadwal_tak_maju():
    a = _akun("cash", 1000)       # kas minus: Uang Keluar 5000 > saldo 1000
    t = _templat(a, payload=json.dumps({"direction": "out", "amount": 5000, "description": "Bayar", "contra_account_id": str(LAWAN)}))
    c = _CB([a], templat=t)
    with pytest.raises(GalatBerkode) as e:
        run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    assert e.value.code == "KAS_MINUS"
    assert _txn(c) == [] and c.t["next_date"] == TGL and c.t["jumlah_dibuat"] == 0


def test_templat_dijeda_selesai_atau_milik_tenant_lain():
    a = _akun("bank", 10 ** 6)
    for st in ("paused", "ended"):
        t = _templat(a, status=st)
        with pytest.raises(GalatBerkode) as e:
            run(KB.eksekusi(_CB([a], templat=t), CTX, t["id"], TGL, M, KT))
        assert e.value.code == "BERULANG_TIDAK_AKTIF"
    t = _templat(a)
    with pytest.raises(GalatBerkode) as e:
        run(KB.eksekusi(_CB([a], templat=t), {"tenant_id": "lain", "user_id": None}, t["id"], TGL, M, KT))
    assert (e.value.status_code, e.value.code) == (404, "BERULANG_TIDAK_DITEMUKAN")


def test_end_date_menutup_templat_setelah_kemunculan_terakhir():
    a = _akun("bank", 10 ** 6)
    t = _templat(a, end_date=date(2026, 2, 28))
    c = _CB([a], templat=t)
    run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    assert c.t["status"] == "active" and c.t["next_date"] == date(2026, 2, 28)
    h = run(KB.eksekusi(c, CTX, t["id"], date(2026, 2, 28), M, KT))
    assert h["status"] == "ended" and len(_txn(c)) == 2


def test_periksa_templat_struktural_menolak_keadaan_tidak():
    a = _akun("cash", 0)
    ok = {"direction": "out", "amount": 5000, "description": "x", "contra_account_id": str(LAWAN)}
    run(KB.periksa_templat(_CB([a]), T, a["id"], ok, TGL, M, KT))      # kas minus = keadaan, bukan cacat templat
    with pytest.raises(GalatBerkode) as e:
        run(KB.periksa_templat(_CB([a]), T, uuid4(), ok, TGL, M, KT))   # rekening tak ada
    assert e.value.code == "BERULANG_TEMPLAT_TIDAK_SAH"
    with pytest.raises(GalatBerkode) as e:
        run(KB.periksa_templat(_CB([a]), T, a["id"], {"direction": "in"}, TGL, M, KT))   # skema tak lengkap
    assert e.value.code == "BERULANG_TEMPLAT_TIDAK_SAH"


def test_jadwal_tidak_sah():
    for f, i, m, e in (("hampir", 1, TGL, None), ("monthly", 0, TGL, None), ("monthly", 1, TGL, date(2025, 1, 1))):
        with pytest.raises(GalatBerkode):
            KB.periksa_jadwal(f, i, m, e)
    KB.periksa_jadwal("monthly", 1, TGL, None)


def test_kabel_rute_dan_izin_struktural():
    import re
    from pathlib import Path
    from app.routers import bank_recurring as R
    app = Path(__file__).resolve().parents[2] / "app"
    src = (app / "routers" / "bank_recurring.py").read_text()
    assert src.count("await KB.siap(") == 12 and "KT.rencana_tx_manual" not in src      # setiap rute (12 termasuk E3 ekspor + Lewati + B0d pratinjau + FE2 #17 generate/preview; Hentikan lewat _status): pagar flag/tabel dulu; penulis hanya di service
    assert "KB.eksekusi(conn, ctx, templat_id, body.tanggal_jadwal" in src
    pm = (app / "middleware" / "permission_middleware.py").read_text()
    assert pm.count('"/api/bank-recurring') + len(re.findall(r'\^/api/bank-recurring', pm)) >= 7
    assert {r.path for r in R.router.routes} >= {"", "/due", "/{templat_id}", "/{templat_id}/generate", "/{templat_id}/pause", "/{templat_id}/resume", "/{templat_id}/skip", "/{templat_id}/stop"}
    main = (app / "main.py").read_text()
    assert 'bank_recurring.router, prefix="/api/bank-recurring"' in main


def test_tiga_kali_generate_jadwal_tak_melayang_akhir_bulan():
    a = _akun("bank", 10 ** 6)
    t = _templat(a)
    c = _CB([a], templat=t)
    tgl = [KB.__name__ and TGL]
    for _ in range(3):
        h = run(KB.eksekusi(c, CTX, t["id"], c.t["next_date"], M, KT))
        tgl.append(h["next_date"])
    assert tgl[1:] == ["2026-02-28", "2026-03-31", "2026-04-30"]      # bukan 28 Mar (melayang)


def test_sql_templat_selalu_memuat_tenant():
    for s in (KB.SQL_BACA, KB.SQL_BACA_KUNCI, KB.SQL_MAJU):
        assert "tenant_id = $2" in s


# ---------------------------------------------------------------- teks tampil server (tiket KEPALA FE)
@pytest.mark.parametrize("f,n,teks", [("monthly", 1, "Setiap bulan"), ("weekly", 2, "Setiap 2 minggu"), ("daily", 1, "Setiap hari"),
                                       ("quarterly", 1, "Setiap kuartal"), ("yearly", 3, "Setiap 3 tahun")])
def test_frekuensi_text(f, n, teks):
    assert KB.frekuensi_text(f, n) == teks


def test_jumlah_payload_tunggal_multibaris_dan_pajak():
    assert KB.jumlah_payload({"amount": 7000}, {}) == 7000
    mb = {"baris": [{"account_id": "a", "amount": 1_000_000, "tax_code_id": "t11"}, {"account_id": "b", "amount": 500_000}]}
    tc = {"t11": {"rate": D("11"), "dpp_factor_num": 1, "dpp_factor_den": 1}}
    assert KB.jumlah_payload(mb, tc) == 1_610_000          # Σ baris + PPN 110.000 = total yang akan ditulis
    assert KB.jumlah_payload(mb, {}) == 1_500_000


def test_nama_lawan_tunggal_dan_multibaris():
    assert KB.nama_lawan_text({"contra_account_id": "x"}, {"x": "Modal Pemilik"}) == "Modal Pemilik"
    assert KB.nama_lawan_text({"baris": [{"account_id": "x"}, {"account_id": "y"}]}, {}) == "2 akun"


class _N:
    def __init__(self, bank, akun, pajak=()):
        self.bank, self.akun, self.pajak, self.args = bank, akun, list(pajak), []

    async def fetch(self, sql, *a):
        self.args.append((sql, a))
        assert a[0] == T
        return {KB.SQL_NAMA_BANK: self.bank, KB.SQL_NAMA_AKUN: self.akun, KB.SQL_PAJAK: self.pajak}[sql]


def _b(ba, payload, **o):
    return {"id": str(uuid4()), "nama": "UJI", "bank_account_id": str(ba), "payload": payload, "frequency": "monthly", "interval_count": 1,
            "next_date": date(2026, 12, 4), "status": "active", **o}


def test_perkaya_medan_tampil_dan_ringkas_jatuh_tempo():
    ba, ak = uuid4(), uuid4()
    masuk = _b(ba, {"direction": "in", "amount": 7000, "contra_account_id": str(ak)})
    keluar = _b(ba, {"direction": "out", "baris": [{"account_id": str(ak), "amount": 3000}, {"account_id": str(uuid4()), "amount": 2000}]}, frequency="weekly", interval_count=2)
    c = _N([{"id": ba, "account_name": "BCA Operasional"}], [{"id": ak, "name": "Sewa"}])
    out = run(KB.perkaya(c, T, [masuk, keluar]))
    assert out[0]["bank_account_name"] == "BCA Operasional" and out[0]["contra_account_name"] == "Sewa" and out[0]["amount"] == 7000 and out[0]["amount_text"] == "7.000"
    assert out[0]["frekuensi_text"] == "Setiap bulan" and out[0]["next_date_text"] == "4 Des 2026"
    assert out[1]["contra_account_name"] == "2 akun" and out[1]["amount"] == 5000 and out[1]["frekuensi_text"] == "Setiap 2 minggu"
    r = KB.ringkas_jatuh_tempo(out)
    assert (r["count"], r["total"], r["total_text"], r["total_masuk"], r["total_keluar"]) == (2, 12000, "12.000", 7000, 5000)
    assert len(c.args) == 2 and run(KB.perkaya(_N([], []), T, [])) == []      # kueri per halaman (bank + akun), bukan per baris; kosong = tanpa kueri


def test_sql_nama_memuat_tenant_dan_rute_memakai_perkaya():
    from pathlib import Path
    for s in (KB.SQL_NAMA_BANK, KB.SQL_NAMA_AKUN, KB.SQL_PAJAK):
        assert "tenant_id = $1" in s
    src = (Path(__file__).resolve().parents[2] / "app" / "routers" / "bank_recurring.py").read_text()
    assert src.count("KB.perkaya(") == 8 and "**KB.ringkas_jatuh_tempo(data)" in src


# ---------------------------------------------------------------- Lewati / Hentikan / Ubah jadwal (tiket FE3 9 Des)
class _CR:
    """Koneksi rute: satu templat; UPDATE diterapkan menurut urutan parameternya."""

    def __init__(self, t):
        self.t, self.tulis = {"nama": "UJI", "last_date": None, "last_bank_transaction_id": None, "created_at": None, **t}, []

    def transaction(self):
        class _X:
            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False
        return _X()

    async def fetchval(self, sql, *a):
        return True

    async def execute(self, sql, *a):
        return "SELECT 1"

    async def fetchrow(self, sql, *a):
        if sql == KB.SQL_BACA_KUNCI:
            return dict(self.t)
        self.tulis.append(sql)
        if "SET next_date = $3, status = $4" in sql:
            self.t.update(next_date=a[2], status=a[3])
        elif "SET status = $3" in sql:
            self.t.update(status=a[2])
        else:
            self.t.update(nama=a[2] or self.t["nama"], end_date=a[4], status=a[5], frequency=a[6], interval_count=a[7], next_date=a[8], start_date=a[9])
        return dict(self.t)


def _rute(monkeypatch, **o):
    from types import SimpleNamespace as S
    from app.routers import bank_recurring as R
    a = _akun("bank", 10 ** 6)
    c = _CR(_templat(a, **o))

    class _P:
        def acquire(self):
            class _A:
                async def __aenter__(s):
                    return c

                async def __aexit__(s, *x):
                    return False
            return _A()

    async def pool():
        return _P()

    async def apa_adanya(conn, tid, baris):
        return baris
    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(KB, "perkaya", apa_adanya)
    return R, c, S(state=S(user={"tenant_id": T, "user_id": str(uuid4())}))


def test_lewati_maju_satu_langkah_tanpa_transaksi_lalu_generate_tetap_benar(monkeypatch):
    R, c, req = _rute(monkeypatch)
    h = run(R.lewati(req, c.t["id"], R.Jalankan(tanggal_jadwal=TGL)))["data"]
    assert (h["next_date"], h["jumlah_dibuat"], h["last_date"], h["status"]) == ("2026-02-28", 0, None, "active")
    with pytest.raises(GalatBerkode) as e:
        run(R.lewati(req, c.t["id"], R.Jalankan(tanggal_jadwal=TGL)))
    assert (e.value.status_code, e.value.code) == (409, "BERULANG_SUDAH_DIBUAT")
    assert KB.berikut_sesudah(c.t, c.t["next_date"]) == date(2026, 3, 31)       # bukan mengulang 28 Feb walau jumlah_dibuat 0


def test_lewati_melampaui_akhir_menutup_dan_dijeda_ditolak(monkeypatch):
    R, c, req = _rute(monkeypatch, end_date=TGL)
    assert run(R.lewati(req, c.t["id"], R.Jalankan(tanggal_jadwal=TGL)))["data"]["status"] == "ended"
    R, c, req = _rute(monkeypatch, status="paused")
    with pytest.raises(GalatBerkode) as e:
        run(R.lewati(req, c.t["id"], R.Jalankan(tanggal_jadwal=TGL)))
    assert e.value.code == "BERULANG_TIDAK_AKTIF" and c.tulis == []


def test_hentikan_dari_aktif_atau_dijeda_dan_ubah_nama_tak_menghidupkan(monkeypatch):
    for awal in ("active", "paused"):
        R, c, req = _rute(monkeypatch, status=awal)
        assert run(R.hentikan(req, c.t["id"]))["data"]["status"] == "ended"
        with pytest.raises(GalatBerkode):
            run(R.hentikan(req, c.t["id"]))
        assert run(R.ubah(req, c.t["id"], R.TemplatUbah(nama="Baru")))["data"]["status"] == "ended"
        assert run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 12, 31))))["data"]["status"] == "active"


def test_ubah_jadwal_memindah_jangkar_dan_yang_sama_tidak(monkeypatch):
    R, c, req = _rute(monkeypatch)
    run(R.ubah(req, c.t["id"], R.TemplatUbah(frequency="monthly", interval_count=1, next_date=TGL)))
    assert c.t["start_date"] == TGL
    h = run(R.ubah(req, c.t["id"], R.TemplatUbah(frequency="weekly", interval_count=2, next_date=date(2026, 3, 5))))["data"]
    assert (h["frequency"], h["interval_count"], h["next_date"], h["start_date"]) == ("weekly", 2, "2026-03-05", "2026-03-05")
    assert KB.berikut_sesudah(c.t, c.t["next_date"]) == date(2026, 3, 19)
    with pytest.raises(GalatBerkode):
        run(R.ubah(req, c.t["id"], R.TemplatUbah(next_date=date(2026, 5, 1), end_date=date(2026, 4, 1))))


def test_izin_lewati_hentikan_sama_dengan_jeda():
    from app.middleware.permission_middleware import izin_untuk_jalur
    for aksi in ("pause", "skip", "stop"):
        assert izin_untuk_jalur(f"/api/bank-recurring/{uuid4()}/{aksi}", "POST") == ("kas_bank", "U")


# ---------------------------------------------------------------- B0e (BE5, 10 Des): end_date di depan jadwal berikut = Berakhir + guard eksekusi
def test_b0e_ubah_end_date_sebelum_next_date_mengakhiri_bukan_menolak(monkeypatch):
    for awal in ("active", "paused"):
        R, c, req = _rute(monkeypatch, status=awal, next_date=date(2026, 3, 31))
        h = run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 3, 1))))["data"]
        assert (h["status"], h["end_date"], h["next_date"]) == ("ended", "2026-03-01", "2026-03-31")      # _baris menyerialkan tanggal ke ISO
        assert KB.status_text(h) == "Berakhir"


def test_b0e_end_date_sama_atau_sesudah_next_date_tetap_aktif_dan_kontrol_lama_utuh(monkeypatch):
    R, c, req = _rute(monkeypatch, next_date=date(2026, 3, 31))
    assert run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 3, 31))))["data"]["status"] == "active"
    assert run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 12, 31))))["data"]["status"] == "active"
    assert run(R.ubah(req, c.t["id"], R.TemplatUbah(nama="Baru")))["data"]["status"] == "active"    # tanpa end_date: status tak disentuh
    with pytest.raises(GalatBerkode) as e:                                                          # end_date < start_date tetap ditolak
        run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2025, 12, 31))))
    assert e.value.code == "BERULANG_JADWAL_TIDAK_SAH"


def test_b0e_diperpanjang_lagi_menghidupkan_yang_berakhir(monkeypatch):
    R, c, req = _rute(monkeypatch, next_date=date(2026, 3, 31))
    assert run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 3, 1))))["data"]["status"] == "ended"
    assert run(R.ubah(req, c.t["id"], R.TemplatUbah(end_date=date(2026, 6, 30))))["data"]["status"] == "active"


def test_b0e_eksekusi_baris_lama_lewat_end_date_409_tanpa_transaksi():
    a = _akun("bank", 10 ** 6)
    t = _templat(a, end_date=date(2026, 1, 15), next_date=TGL)          # status active tetapi next_date (31 Jan) > end_date (15 Jan)
    c = _CB([a], templat=t)
    with pytest.raises(GalatBerkode) as e:
        run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))
    assert (e.value.status_code, e.value.code) == (409, "BERULANG_TIDAK_AKTIF")
    assert _txn(c) == [] and c.t["jumlah_dibuat"] == 0 and c.t["next_date"] == TGL


def test_b0e_eksekusi_tepat_di_end_date_masih_boleh():
    a = _akun("bank", 10 ** 6)
    t = _templat(a, end_date=TGL)
    c = _CB([a], templat=t)
    assert run(KB.eksekusi(c, CTX, t["id"], TGL, M, KT))["status"] == "ended" and len(_txn(c)) == 1


def test_b0e_lewati_baris_lama_lewat_end_date_ditolak(monkeypatch):
    R, c, req = _rute(monkeypatch, end_date=date(2026, 1, 15))
    with pytest.raises(GalatBerkode) as e:
        run(R.lewati(req, c.t["id"], R.Jalankan(tanggal_jadwal=TGL)))
    assert e.value.code == "BERULANG_TIDAK_AKTIF" and c.tulis == []


def test_b0e_aksi_tersedia_sejalan_dengan_guard_dan_alasan_c2_c3():
    lama = {"status": "active", "next_date": "2026-01-31", "end_date": "2026-01-15"}
    a = KB.aksi_tersedia(lama)
    assert KB.status_text(lama) == "Berakhir"
    assert {k for k, v in a.items() if v["tersedia"]} == {"stop", "hapus"}
    assert "berakhir" in a["generate"]["alasan"] and "berakhir" in a["skip"]["alasan"]
    assert "berakhir" in KB.aksi_tersedia({**lama, "status": "ended"})["stop"]["alasan"]                  # C3
    assert KB.aksi_tersedia({"status": "ended", "next_date": "2026-01-31", "end_date": None})["stop"]["alasan"] == "Templat sudah dihentikan."
    tanpa = KB.aksi_tersedia({"status": "active", "next_date": None, "end_date": None})                   # C2: aktif tanpa jadwal bukan "dijeda"
    assert tanpa["generate"]["alasan"] == "Tidak ada jadwal berikutnya." and "dijeda" not in tanpa["skip"]["alasan"]
    assert KB.aksi_tersedia({**lama, "status": "paused"})["resume"]["tersedia"] is False
