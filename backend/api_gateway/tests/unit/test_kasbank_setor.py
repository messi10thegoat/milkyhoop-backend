"""C4 Dana Belum Disetor + Setoran Bank (4 Des 2026): setoran = Uang Masuk multi-baris C1 (Dr Bank total / Cr akun penampung per penerimaan);
akun penampung wajib aset non-bank; jumlah dari server; satu penerimaan sekali disetor (klik ganda 409); void melepas item; flag mati/tanpa tabel berkode."""
import asyncio
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.schemas.bank_accounts import BarisTransaksiManual, CreateManualTransactionRequest as M
from app.services import kasbank_setor as KS
from app.services import kasbank_tulis as KT
from app.services.galat_berkode import GalatBerkode
from tests.unit.test_kasbank_b8 import LAWAN, T, _C, _akun

TGL = date(2026, 12, 4)
PEN = LAWAN      # akun penampung = id CoA yang dikenali penentu akun lawan fake


def _baris(jumlah, nomor):
    return {"line_id": uuid4(), "jumlah": D(str(jumlah)), "jurnal_id": uuid4(), "journal_date": TGL, "journal_number": nomor, "source_type": "RECEIVE_PAYMENT",
            "source_id": uuid4(), "description": "x"}


class _CS(_C):
    """_C + flag C4/C1 + tabel + penampung + baris menunggu + item/batch. voided = bank_txn id yang di-void lewat rute Uang Masuk biasa."""

    def __init__(self, *a, flag=True, tabel=True, tipe="ASSET", pending=(), aktif=True, header=False, kandidat=(), tertahan=(), **k):
        super().__init__(*a, **k)
        self.flag, self.tabel, self.tipe, self.pending, self.aktif, self.header = flag, tabel, tipe, list(pending), aktif, header
        self.kandidat, self.tertahan = list(kandidat), list(tertahan)
        self.sql, self.items, self.batch, self.voided = [], [], [], set()
        self.kunci = []

    async def fetchval(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_FLAG:
            return {KS.FLAG: self.flag, "kasbank_multibaris_v1": True}.get(a[1], False)
        if sql == KS.SQL_TABEL:
            return self.tabel
        if "bank_transaction_lines" in sql:
            return True
        return await super().fetchval(sql, *a)

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_PENAMPUNG:
            return {"id": a[0], "name": "Dana Belum Disetor", "account_type": self.tipe, "is_active": self.aktif, "is_header": self.header} if a[0] == PEN else None
        return await super().fetchrow(sql, *a)

    def _bebas(self):
        return [p for p in self.pending if p["line_id"] not in {i["line"] for i in self.items if i["aktif"]}]

    async def fetch(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_MENUNGGU:
            return self._bebas()
        if sql == KS.SQL_ITEM_DIPILIH:
            assert a[0] == T
            return [p for p in self._bebas() if p["line_id"] in a[2]]
        if sql == KS.SQL_PENAMPUNG_KANDIDAT:
            return self.kandidat
        if sql == KS.SQL_TERTAHAN:
            return [x for x in self.tertahan if x["account_id"] in a[1]]
        if "tax_codes" in sql:
            return []
        return await super().fetch(sql, *a)

    async def execute(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_KUNCI:
            self.kunci.append(a[0])
        if sql == KS.SQL_LEPAS_MALAS:
            lepas = {i["batch"] for i in self.items if i["aktif"] and any(b["id"] == i["batch"] and b["bt"] in self.voided for b in self.batch)}
            for i in self.items:
                if i["batch"] in lepas:
                    i["aktif"] = False
        elif sql == KS.SQL_BATCH_INS:
            self.batch.append({"id": a[0], "bt": a[8], "total": a[6], "status": "posted"})
        elif sql == KS.SQL_ITEM_INS:
            self.items.append({"batch": a[1], "line": a[2], "amount": a[3], "aktif": True})
        elif sql == KS.SQL_ITEM_LEPAS:
            for i in self.items:
                if i["batch"] == a[0]:
                    i["aktif"] = False
        elif sql == KS.SQL_BATCH_VOID:
            next(b for b in self.batch if b["id"] == a[0])["status"] = "void"
        return await super().execute(sql, *a)


def run(c):
    return asyncio.run(c)


CTX = {"tenant_id": T, "user_id": uuid4()}


def _rencana(c, ba, ids, pratinjau=False, pen=PEN):
    return KS.rencana(c, T, ba["id"], pen, TGL, ids, "Setoran harian", pratinjau, M, BarisTransaksiManual, KT)


def _kode(r):
    return [b["code"] for b in r["blocks"]]


def _txn(c):
    return [a for s, a in c.tulis if "INSERT INTO bank_transactions" in s]


def test_flag_mati_tabel_tak_disentuh_dan_nyala_tanpa_tabel_503():
    c = _CS(flag=False)
    with pytest.raises(GalatBerkode) as e:
        run(KS.siap(c, T))
    assert (e.value.status_code, e.value.code) == (403, "SETORAN_NONAKTIF") and KS.SQL_TABEL not in c.sql
    c = _CS(flag=True, tabel=False)
    with pytest.raises(GalatBerkode) as e:
        run(KS.siap(c, T))
    assert (e.value.status_code, e.value.code) == (503, "SETORAN_TABEL_BELUM_ADA")
    run(KS.siap(_CS(), T))


def test_penampung_wajib_aset_nonbank():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    for tipe in ("RECEIVABLE", "REVENUE", "LIABILITY"):
        r = run(_rencana(_CS([b], tipe=tipe, pending=p), b, [p[0]["line_id"]], True))
        assert _kode(r) == ["PENAMPUNG_BUKAN_ASET"], tipe
    r = run(_rencana(_CS([b], lawan_bank=[PEN], pending=p), b, [p[0]["line_id"]], True))     # CoA milik rekening kas/bank
    assert _kode(r) == ["PENAMPUNG_AKUN_BANK"]
    r = run(_rencana(_CS([b], pending=p), b, [p[0]["line_id"]], True, pen=uuid4()))
    assert _kode(r) == ["PENAMPUNG_TIDAK_DITEMUKAN"]
    with pytest.raises(GalatBerkode) as e:      # tulis: galat pertama dilempar
        run(_rencana(_CS([b], tipe="RECEIVABLE", pending=p), b, [p[0]["line_id"]]))
    assert e.value.code == "PENAMPUNG_BUKAN_ASET"


def test_setor_dua_penerimaan_jurnal_dan_jumlah_dari_server():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1"), _baris(200000, "RCV-2")]
    c = _CS([b], pending=p)
    r = run(_rencana(c, b, [x["line_id"] for x in p]))
    assert r["blocks"] == [] and r["total"] == 500000
    h = run(KS.tulis(c, CTX, b["id"], PEN, TGL, "Setoran harian", r, KT))
    assert len(_txn(c)) == 1 and h["total"] == 500000 and h["jumlah_item"] == 2
    jl = c.baris_jurnal()
    dr_bank = sum(x[1] for x in jl if x[0] == b["coa_id"])
    assert dr_bank == 500000 == sum(i["amount"] for i in c.items)             # Σ item = baris jurnal Dr Bank
    assert sorted(x[2] for x in jl if x[0] == PEN) == [200000, 300000]         # Cr akun penampung per penerimaan
    assert [bar.amount for bar in r["body"].baris] == [300000, 200000]          # jumlah baris = dari baris jurnal server


def test_penerimaan_sama_disetor_dua_kali_409():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    ids = [p[0]["line_id"]]
    run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, ids)), KT))
    with pytest.raises(GalatBerkode) as e:     # klik ganda: baris sudah punya item aktif
        run(_rencana(c, b, ids))
    assert (e.value.status_code, e.value.code) == (409, "SETORAN_ITEM_TIDAK_TERSEDIA")
    assert len(_txn(c)) == 1 and len(c.items) == 1
    assert f"BANK_DEPOSIT:{PEN}" in c.kunci      # kunci penasihat per AKUN PENAMPUNG (bukan hanya kunci rekening)


def test_void_melepas_item_dan_bisa_disetor_ulang(monkeypatch):
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    ids = [p[0]["line_id"]]
    h = run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, ids)), KT))
    bid = c.batch[0]["id"]
    bt = c.batch[0]["bt"]
    orig = c.fetchrow

    async def baca(sql, *a):
        if sql == KS.SQL_BATCH_BACA:
            return {"id": a[0], "status": c.batch[0]["status"], "bank_transaction_id": bt, "bt_status": "VOIDED" if bt in c.voided else "POSTED"}
        return await orig(sql, *a)
    c.fetchrow = baca

    async def tak(*a, **k):
        return None

    async def void(*a, **k):
        c.voided.add(bt)
        return {"reversal_journal_id": uuid4(), "reversal_number": "RV-1"}
    monkeypatch.setattr(KT, "kunci_void_manual", tak)
    async def rencana(*a, **k):
        return {"blocks": [], "baris": [], "saldo": []}
    monkeypatch.setattr(KT, "rencana_void_manual", rencana)
    monkeypatch.setattr(KT, "tulis_void_manual", void)
    out = run(KS.batal(c, CTX, bid, "salah hitung", KT))
    assert out["status"] == "void" and not any(i["aktif"] for i in c.items) and c.batch[0]["status"] == "void"
    r = run(_rencana(c, b, ids))                      # bisa disetor ulang
    assert r["blocks"] == [] and r["total"] == 300000
    with pytest.raises(GalatBerkode) as e:
        run(KS.batal(c, CTX, bid, "lagi", KT))
    assert (e.value.status_code, e.value.code) == (409, "SETORAN_SUDAH_DIBATALKAN")


def test_void_langsung_lewat_uang_masuk_dilepas_malas():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, [p[0]["line_id"]])), KT))
    assert run(KS.menunggu(c, T, PEN)) == []
    c.voided.add(c.batch[0]["bt"])                    # transaksi bank di-void lewat rute Uang Masuk biasa (bukan lewat setoran)
    assert [x["line_id"] for x in run(KS.menunggu(c, T, PEN))] == [p[0]["line_id"]]


def test_kosong_ganda_pecahan_dan_item_asing():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    i = p[0]["line_id"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [], True))) == ["SETORAN_KOSONG"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [i, i], True))) == ["SETORAN_ITEM_GANDA"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [uuid4()], True))) == ["SETORAN_ITEM_TIDAK_TERSEDIA"]
    q = [_baris("300000.50", "RCV-9")]
    assert _kode(run(_rencana(_CS([b], pending=q), b, [q[0]["line_id"]], True))) == ["SETORAN_JUMLAH_PECAHAN"]


def test_pagar_uang_masuk_tetap_berlaku_pratinjau_tak_menulis():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    r = run(_rencana(c, b, [p[0]["line_id"]], True))
    assert r["blocks"] == [] and r["total"] == 300000
    assert not [s for s, _ in c.tulis if "INSERT" in s] and not c.kunci      # pratinjau: tanpa kunci/tulisan


def test_sql_dan_kabel_struktural():
    import re
    from pathlib import Path
    from app.routers import bank_deposits as R
    for s in (KS.SQL_MENUNGGU, KS.SQL_ITEM_DIPILIH):
        assert "is_effective_journal" in s and "i.aktif" in s and "tenant_id = $1" in s and "jl.debit > 0" in s
    for s in (KS.SQL_LEPAS_MALAS, KS.SQL_BATCH_BACA, KS.SQL_BATCH_VOID, KS.SQL_ITEM_LEPAS):
        assert "tenant_id = $" in s
    app = Path(__file__).resolve().parents[2] / "app"
    src = (app / "routers" / "bank_deposits.py").read_text()
    assert src.count("await KS.siap(") == 9 and "KT.rencana_tx_manual" not in src
    pm = (app / "middleware" / "permission_middleware.py").read_text()
    assert len(re.findall(r'\^/api/bank-deposits', pm)) >= 5
    assert {r.path for r in R.router.routes} >= {"", "/pending", "/clearing-accounts", "/{setoran_id}", "/preview", "/{setoran_id}/void", "/{setoran_id}/void/preview"}
    assert 'bank_deposits.router, prefix="/api/bank-deposits"' in (app / "main.py").read_text()


def _kand(kode, nama, tipe="ASSET", aktif=True, header=False, bank=False):
    return {"id": uuid4(), "account_code": kode, "name": nama, "account_type": tipe, "is_active": aktif, "is_header": header, "is_bank": bank}


def test_daftar_penampung_sah_dan_total_tertahan_aturan_sama_dengan_validasi(monkeypatch):
    ok1, ok2 = _kand("1-1900", "Dana Belum Disetor"), _kand("1-1901", "Kas Titipan")
    tolak = {"PENAMPUNG_BUKAN_ASET": _kand("4-1000", "Penjualan", "REVENUE"), "PENAMPUNG_HEADER": _kand("1-0000", "Aset", header=True),
             "PENAMPUNG_NONAKTIF": _kand("1-1999", "Lama", aktif=False), "PENAMPUNG_AKUN_BANK": _kand("1-1100", "BCA", bank=True)}
    um = _kand("1-2400", "Uang Muka Pelanggan")

    async def um_kode(conn, tid, ids):
        return {"1-2400"}
    monkeypatch.setattr(KS, "uang_muka_kode", um_kode)
    c = _CS(kandidat=[ok1, ok2, um, *tolak.values()], tertahan=[{"account_id": ok1["id"], "total": D("500000"), "jumlah_item": 2}])
    out = run(KS.penampung_sah(c, T))
    assert [x["account_code"] for x in out] == ["1-1900", "1-1901"]                                  # hanya yang sah, urut kode
    assert (out[0]["total"], out[0]["total_text"], out[0]["jumlah_item"]) == (500000, "500.000", 2)
    assert (out[1]["total"], out[1]["jumlah_item"]) == (0, 0)                                          # tanpa tertahan = 0
    for kode, a in tolak.items():                  # SATU sumber aturan: validasi tulis menolak dengan kode yang sama dan tak ada di daftar
        assert KS.alasan_penampung(a, a["is_bank"])[0] == kode
    assert KS.alasan_penampung(ok1, False) is None


@pytest.mark.parametrize("kw,kode", [({"tipe": "REVENUE"}, "PENAMPUNG_BUKAN_ASET"), ({"header": True}, "PENAMPUNG_HEADER"), ({"aktif": False}, "PENAMPUNG_NONAKTIF")])
def test_validasi_tulis_header_nonaktif_dan_bukan_aset(kw, kode):
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    assert _kode(run(_rencana(_CS([b], pending=p, **kw), b, [p[0]["line_id"]], True))) == [kode]


def test_validasi_tulis_akun_uang_muka_ditolak(monkeypatch):
    async def um_kode(conn, tid, ids):
        return {"X"}
    monkeypatch.setattr(KS, "uang_muka_kode", um_kode)
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [p[0]["line_id"]], True))) == ["PENAMPUNG_UANG_MUKA"]


def test_sql_daftar_setoran_paginasi_nama_dan_tenant():
    s = KS.SQL_DAFTAR
    assert "LIMIT $2 OFFSET $3" in s and "b.tenant_id = $1" in s and "bank_nama" in s and "penampung_nama" in s and "jumlah_item" in s
    assert "ba.tenant_id = b.tenant_id" in s and "c.tenant_id = b.tenant_id" in s and "tenant_id = $1" in KS.SQL_DAFTAR_TOTAL
    assert "GROUP BY jl.account_id" in KS.SQL_TERTAHAN and "is_effective_journal" in KS.SQL_TERTAHAN and "i.aktif" in KS.SQL_TERTAHAN


# ---------------------------------------------------------------- Terima Pembayaran ke akun penampung (putusan MASTER 4 Des: (b))
class _F:
    def __init__(self, flag=True, rekening=False):
        self.flag, self.rekening, self.sqls = flag, rekening, []

    async def fetchval(self, sql, *a):
        self.sqls.append(sql)
        if sql == KS.SQL_FLAG:
            return self.flag
        if sql == KS.SQL_ADALAH_REKENING:
            return self.rekening
        raise AssertionError(sql)


def _akun_row(**o):
    return {"id": PEN, "name": "Dana Belum Disetor", "account_type": "ASSET", "is_active": True, "is_header": False, **o}


def _terima(conn, akun):
    return run(KS.pagar_terima_ke_penampung(conn, T, akun))


def test_terima_flag_mati_perilaku_lama_hanya_baca_flag():
    c = _F(flag=False)
    assert _terima(c, _akun_row(account_type="INVENTORY", is_header=True)) is False      # akun apa pun lolos persis seperti dulu; bukan penampung
    assert c.sqls == [KS.SQL_FLAG]


def test_terima_flag_nyala_akun_rekening_jalur_lama():
    c = _F(rekening=True)
    assert _terima(c, _akun_row(account_type="ASSET")) is False           # rekening kas/bank tak diperiksa sebagai penampung
    assert c.sqls == [KS.SQL_FLAG, KS.SQL_ADALAH_REKENING]


@pytest.mark.parametrize("kw,kode", [({"account_type": "INVENTORY"}, "PENAMPUNG_BUKAN_ASET"), ({"is_header": True}, "PENAMPUNG_HEADER"), ({"is_active": False}, "PENAMPUNG_NONAKTIF")])
def test_terima_flag_nyala_akun_tak_sah_ditolak_berkode(kw, kode):
    with pytest.raises(GalatBerkode) as e:
        _terima(_F(), _akun_row(**kw))
    assert e.value.code == kode and e.value.status_code == 400


def test_terima_flag_nyala_akun_sah_lolos_dan_uang_muka_ditolak(monkeypatch):
    async def tak(conn, tid, ids):
        return set()
    monkeypatch.setattr(KS, "uang_muka_kode", tak)
    assert _terima(_F(), _akun_row()) is True            # penampung sah -> pemanggil memberi metode bawaan 'cash'

    async def um(conn, tid, ids):
        return {"1-2400"}
    monkeypatch.setattr(KS, "uang_muka_kode", um)
    with pytest.raises(GalatBerkode) as e:
        _terima(_F(), _akun_row())
    assert e.value.code == "PENAMPUNG_UANG_MUKA"


def test_kabel_terima_pembayaran_hanya_id_coa_langsung_bukan_giro():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "app" / "routers" / "receive_payments.py").read_text()
    assert "dari_coa = bank_account is not None" in src and "SELECT id, account_code, name, account_type, is_active, is_header" in src
    assert "if dari_coa and giro is None:" in src and "await pagar_terima_ke_penampung(conn, str(ctx[\"tenant_id\"]), bank_account)" in src
    assert src.index("dari_coa = bank_account is not None") < src.index("# If not found in CoA, try bank_accounts table")        # ditetapkan SEBELUM jalur bank_accounts.id
    assert src.index("if dari_coa and giro is None:") < src.index("metode = \"giro\" if giro else await tentukan_metode")


def test_kabel_metode_bawaan_cash_untuk_penampung_klien_boleh_override():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "app" / "routers" / "receive_payments.py").read_text()
    assert "penampung = await pagar_terima_ke_penampung(" in src and "penampung = False" in src
    i = src.index("    if penampung and not metode_klien_sah(body.payment_method):")
    assert 'metode = "cash"' in src[i:i + 260]
    assert src.index('metode = "giro" if giro else await tentukan_metode') < i          # sesudah penentuan metode lama (override klien tetap menang)
    assert src.index("penampung = await pagar_terima_ke_penampung(") < src.index('metode = "giro" if giro else await tentukan_metode')
