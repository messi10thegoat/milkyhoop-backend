"""Kas & Bank ringkas (ui-pusat U6 fase 1, BACA saja): GET /api/bank-accounts/summary (B1) + /transactions/recent (B2).
Saldo = jurnal POSTED per coa_id (Law 1/16), kartu kredit dipisah, mutasi lintas akun SEMUA baris POSTED + status, rute di atas /{id}."""
from datetime import date, datetime
from uuid import uuid4

import pytest

import ast
import inspect

from app.routers import bank_accounts as RB
from app.schemas import bank_accounts as SB
from app.services import kasbank_ringkas as KR

T0 = datetime(2026, 11, 6, 9, 0)
PID, SID = uuid4(), uuid4()


def _akun(tipe, saldo, nama="Kas", jumlah=3, terakhir=date(2026, 11, 5)):
    return {"id": uuid4(), "account_name": nama, "account_type": tipe, "bank_name": None, "account_number": None, "currency": None,
            "saldo": saldo, "mutasi_terakhir": terakhir, "jumlah": jumlah}


def _baris(net, st="RECEIVE_PAYMENT", rev_of=None, rev_by=None, memo="Terima INV-1", nomor="RCV-2611-0001", jenis="pelanggan",
           pid=PID, nama="Toko Sinar"):
    return {"id": uuid4(), "journal_id": uuid4(), "journal_number": "JE-1", "journal_date": date(2026, 11, 5), "created_at": T0,
            "source_type": st, "source_id": SID, "reversal_of_id": rev_of, "reversed_by_id": rev_by, "bank_account_id": uuid4(),
            "account_name": "BCA", "net": net, "keterangan": memo, "nomor_dokumen": nomor, "pihak_jenis": jenis, "pihak_id": pid,
            "pihak_nama": nama}


# ---------------------------------------------------------------- B1
def test_ringkasan_total_tanpa_kartu_kewajiban_kartu_positif():
    r = KR.ringkasan([_akun("cash", 100000), _akun("bank", -50000.5, "BCA"), _akun("credit_card", -30000, "Kartu")], date(2026, 11, 6))
    assert (r["as_of"], r["total_akun"], r["total_saldo"], r["total_kewajiban_kartu"]) == ("2026-11-06", 3, "49999.50", "30000.00")
    assert [(a["saldo"], a["minus"]) for a in r["akun"]] == [("100000.00", False), ("-50000.50", True), ("-30000.00", True)]
    assert r["akun"][0]["currency"] == "IDR" and r["akun"][0]["mutasi_terakhir_at"] == "2026-11-05" and r["akun"][0]["jumlah_mutasi"] == 3


def test_ringkasan_akun_tanpa_jurnal_nol():
    r = KR.ringkasan([_akun("e_wallet", 0, jumlah=0, terakhir=None)], date(2026, 11, 6))
    assert (r["akun"][0]["saldo"], r["akun"][0]["minus"]) == ("0.00", False)
    assert (r["akun"][0]["mutasi_terakhir_at"], r["akun"][0]["jumlah_mutasi"], r["total_saldo"], r["total_kewajiban_kartu"]) == (None, 0, "0.00", "0.00")


def test_sql_ringkasan_dari_jurnal_efektif_per_coa_tenant():
    s = KR.SQL_RINGKASAN
    assert "current_balance" not in s and "opening_balance" not in s
    for k in ("is_effective_journal(je.id)", "jl.account_id = ba.coa_id", "je.tenant_id = ba.tenant_id", "ba.tenant_id = $1", "ba.is_active = true"):
        assert k in s, k


# ---------------------------------------------------------------- B2
def test_mutasi_arah_jumlah_status_label():
    m = KR.mutasi([_baris(150000), _baris(-20000.25, "EXPENSE", memo=None), _baris(20000.25, "EXPENSE_REVERSAL", rev_of=uuid4()),
                   _baris(-5000, "BILL_PAYMENT", rev_by=uuid4()), _baris(1, "TAK_DIKENAL"), _baris(0, "REVERSAL"),
                   _baris(5000, "BILL_PAYMENT", rev_of=uuid4())])
    assert [(x["arah"], x["amount"]) for x in m] == [("masuk", "150000.00"), ("keluar", "20000.25"), ("masuk", "20000.25"),
                                                     ("keluar", "5000.00"), ("masuk", "1.00"), ("masuk", "0.00"), ("masuk", "5000.00")]
    assert [x["status"] for x in m] == ["tercatat", "tercatat", "pembatalan", "dibatalkan", "tercatat", "pembatalan", "pembatalan"]
    assert [x["sumber_teks"] for x in m] == ["Terima pembayaran", "Biaya", "Pembatalan biaya", "Bayar tagihan", "Jurnal", "Pembatalan jurnal",
                                          "Pembatalan bayar tagihan"]
    assert m[0]["sumber"] == "receive_payment" and m[0]["description"] == "Terima INV-1" and m[0]["transaction_date"] == "2026-11-05"


def test_sql_mutasi_semua_baris_posted_tanpa_sembunyikan_pembalik():
    s = KR.SQL_MUTASI
    assert "je.tenant_id = $1" in s and "is_effective_journal(je.id)" in s and "ba.tenant_id = je.tenant_id" in s and "LIMIT $2" in s
    assert "reversed_by_id IS NULL" not in s and "reversal_of_id IS NULL" not in s  # disembunyikan -> daftar tak cocok dengan saldo
    assert "ORDER BY je.journal_date DESC, je.created_at DESC" in s


# ---------------------------------------------------------------- lewat RUTE (urutan: /summary dan /transactions/recent di atas /{id})
class _C:
    def __init__(self):
        self.panggil = []

    async def fetch(self, sql, *a):
        self.panggil.append((sql, a))
        if sql == KR.SQL_RINGKASAN:
            return [_akun("cash", 1000)]
        if sql in (KR.SQL_MUTASI, getattr(KR, "SQL_MUTASI_TANPA_BATAL", None)):
            return [_baris(-500)]
        raise AssertionError(sql)

    async def fetchval(self, sql, *a):  # flag aksipage_kasbank_v1 untuk data.aksi_tersedia
        assert "tenant_features" in sql and a == ("t1", "aksipage_kasbank_v1"), sql
        return False

    async def fetchrow(self, sql, *a):  # Kas&Bank standar SO (9 Nov): kartu {k}_count rekening di /summary
        assert "saldo_minus_count" in sql and "nonaktif_count" in sql and a == ("t1",), sql
        return {"saldo_minus_count": 0, "nonaktif_count": 1}


class _Acq:
    def __init__(self, c):
        self.c = c

    async def __aenter__(self):
        return self.c

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        return _Acq(self.c)


@pytest.fixture
def klien(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    c = _C()

    async def pool():
        return _Pool(c)

    async def hari(conn, tid):
        return date(2026, 11, 6)
    monkeypatch.setattr(RB, "get_pool", pool)
    monkeypatch.setattr(RB, "tanggal_dokumen", hari)
    app = FastAPI()

    @app.middleware("http")
    async def _masuk(request, call_next):
        request.state.user = {"tenant_id": "t1", "user_id": "00000000-0000-0000-0000-000000000001"}
        return await call_next(request)
    app.include_router(RB.router, prefix="/api/bank-accounts")
    return TestClient(app), c


def test_rute_summary_bukan_bank_account_id(klien):
    k, c = klien
    r = k.get("/api/bank-accounts/summary")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (d["total_saldo"], d["akun"][0]["saldo"], d["as_of"]) == ("1000.00", "1000.00", "2026-11-06")
    assert c.panggil == [(KR.SQL_RINGKASAN, ("t1",))]
    assert (d["saldo_minus_count"], d["nonaktif_count"]) == (0, 1)
    # tanpa mesin izin nyata pemeriksaan gagal -> tombol tertutup, ringkasan tetap 200
    assert d["aksi_tersedia"]["transfer"]["boleh"] is False and d["aksi_tersedia"]["transfer"]["mode"] == "contoh_chatbox"


def test_rute_mutasi_terakhir_limit(klien):
    k, c = klien
    r = k.get("/api/bank-accounts/transactions/recent")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["items"][0]["arah"] == "keluar" and c.panggil[-1] == (KR.SQL_MUTASI, ("t1", 10))
    assert k.get("/api/bank-accounts/transactions/recent?limit=5").status_code == 200 and c.panggil[-1][1] == ("t1", 5)
    assert k.get("/api/bank-accounts/transactions/recent?limit=0").status_code == 422
    assert k.get("/api/bank-accounts/transactions/recent?limit=101").status_code == 422


# ---------------------------------------------------------------- B2b: nomor_dokumen + pihak dari dokumen sumber (MASTER 7 Nov)
def test_mutasi_nomor_dokumen_dan_pihak():
    m = KR.mutasi([_baris(150000), _baris(-50000, "BANK_TRANSACTION", nomor="BT-1", jenis=None, pid=None, nama="Pak Budi"),
                   _baris(-10000, "BANK_TRANSFER", nomor="TRF-2611-0001", jenis=None, pid=None, nama=None),
                   _baris(-2000, "BANK_OPENING_BALANCE", nomor=None, jenis=None, pid=None, nama=None)])
    assert (m[0]["nomor_dokumen"], m[0]["pihak"]) == ("RCV-2611-0001", {"jenis": "pelanggan", "id": str(PID), "nama": "Toko Sinar"})
    assert m[1]["pihak"] == {"jenis": None, "id": None, "nama": "Pak Budi"}  # mutasi manual: teks bebas payee_payer
    assert (m[2]["nomor_dokumen"], m[2]["pihak"]) == ("TRF-2611-0001", None) and (m[3]["nomor_dokumen"], m[3]["pihak"]) == (None, None)
    assert m[0]["source_id"] == str(SID)


def test_sql_dokumen_sumber_per_tabel_dan_tenant():
    s = KR.SQL_MUTASI
    for st, tabel in (("CUSTOMER_DEPOSIT", "customer_deposits"), ("RECEIVE_PAYMENT", "receive_payments"), ("CREDIT_NOTE_REFUND", "credit_notes"),
                      ("BILL_PAYMENT", "bill_payments_v2"), ("VENDOR_DEPOSIT", "vendor_deposits"), ("EXPENSE_REVERSAL", "expenses"),
                      ("BANK_TRANSACTION", "bank_transactions"), ("DEPOSIT_REFUND", "vendor_deposits")):
        assert f"'{st}'" in s and f"FROM {tabel} x" in s, st
    assert s.count("x.tenant_id = je.tenant_id") == 7 and s.count("c.tenant_id = x.tenant_id") == 3 and s.count("v.tenant_id = x.tenant_id") == 3
    assert "LIMIT 1" in s and "c.nama" in s


def _kunci_kamus(fungsi):
    pohon = ast.parse(inspect.getsource(fungsi))
    return [{k.value for k in n.keys if isinstance(k, ast.Constant)} for n in ast.walk(pohon) if isinstance(n, ast.Dict)]


def test_skema_mutasi_menyatakan_semua_kunci_rakitan():
    assert _kunci_kamus(KR.mutasi) == [set(SB.MutasiTerakhirItem.model_fields)]
    assert _kunci_kamus(KR.pihak) == [set(SB.PihakMutasi.model_fields)]


def test_rute_mutasi_menyampaikan_pihak_lewat_response_model(klien):
    k, _ = klien
    it = k.get("/api/bank-accounts/transactions/recent").json()["data"]["items"][0]
    assert (it["nomor_dokumen"], it["pihak"]["nama"], it["pihak"]["jenis"], it["sumber_teks"]) == ("RCV-2611-0001", "Toko Sinar", "pelanggan", "Terima pembayaran")


# ---------------------------------------------------------------- ROW (q) 8 Nov: ?tanpa_batal=true -> saring batal + pembalik SEBELUM LIMIT
def test_rute_tanpa_batal_memakai_sql_tersaring_tanpa_parameter_perilaku_lama(klien):
    """FE ui_v3 dulu menyaring SESUDAH limit -> kaos (10 terbaru = 5 dokumen dibatalkan + pembaliknya) daftar kosong."""
    k, c = klien
    assert k.get("/api/bank-accounts/transactions/recent?tanpa_batal=true").status_code == 200
    assert c.panggil[-1] == (KR.SQL_MUTASI_TANPA_BATAL, ("t1", 10))
    assert k.get("/api/bank-accounts/transactions/recent").status_code == 200 and c.panggil[-1] == (KR.SQL_MUTASI, ("t1", 10))
    assert k.get("/api/bank-accounts/transactions/recent?tanpa_batal=false&limit=3").status_code == 200
    assert c.panggil[-1] == (KR.SQL_MUTASI, ("t1", 3))


def test_sql_tanpa_batal_saring_di_where_sebelum_limit_cermin_status_mutasi():
    s = KR.SQL_MUTASI_TANPA_BATAL
    where, ekor = s.split("WHERE je.tenant_id = $1", 1)[1].split("ORDER BY", 1)
    # cermin status_mutasi: dibatalkan (reversed_by_id) + pembatalan (reversal_of_id, REVERSAL, *_REVERSAL)
    for klausa in ("je.reversed_by_id IS NULL", "je.reversal_of_id IS NULL", "COALESCE(je.source_type, '') <> 'REVERSAL'",
                   "right(COALESCE(je.source_type, ''), 9) <> '_REVERSAL'"):
        assert klausa in where, klausa
    assert "LIMIT $2" in ekor
    assert s.replace(KR.SARING_TANPA_BATAL, "") == KR.SQL_MUTASI  # selain saringan, SQL sama persis dengan jalur lama


def test_saringan_menyisakan_tepat_baris_tercatat():
    """Paritas Python: baris yang lolos saringan SQL == baris berstatus 'tercatat' (pembanding status_mutasi)."""
    def lolos(b):
        st = b["source_type"] or ""
        return not b["reversed_by_id"] and not b["reversal_of_id"] and st != "REVERSAL" and not st.endswith("_REVERSAL")
    kasus = [dict(source_type=st, reversal_of_id=ro, reversed_by_id=rb) for st in ("BANK_TRANSFER", "EXPENSE_REVERSAL", "REVERSAL", None)
             for ro in (None, "x") for rb in (None, "y")]
    assert all(lolos(b) == (KR.status_mutasi(b) == "tercatat") for b in kasus)
