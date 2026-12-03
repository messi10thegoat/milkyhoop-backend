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
    assert src.count("await KB.siap(") == 8 and "KT.rencana_tx_manual" not in src      # setiap rute: pagar flag/tabel dulu; penulis hanya di service
    assert "KB.eksekusi(conn, ctx, templat_id, body.tanggal_jadwal" in src
    pm = (app / "middleware" / "permission_middleware.py").read_text()
    assert pm.count('"/api/bank-recurring') + len(re.findall(r'\^/api/bank-recurring', pm)) >= 7
    assert {r.path for r in R.router.routes} >= {"", "/due", "/{templat_id}", "/{templat_id}/generate", "/{templat_id}/pause", "/{templat_id}/resume"}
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
