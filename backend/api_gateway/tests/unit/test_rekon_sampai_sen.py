"""Rekon SAMPAI SEN (ikut Accurate; tiket MASTER 3 Des): impor rekening koran & pencocokan tak lagi memotong sen lewat int().
CSV diuji lewat endpoint asli (pandas = dependensi image; sengaja tanpa importorskip: tanpa pandas tes ini MERAH)."""
import asyncio
import inspect
import json
from decimal import Decimal
from uuid import UUID

from app.routers import bank_reconciliation as BR
from app.schemas.bank_reconciliation import SessionDetail


class _Conn:
    def __init__(self):
        self.sisip = []

    async def execute(self, sql, *a):
        if "INSERT INTO bank_statement_lines_v2" in sql:
            self.sisip.append(a)

    async def fetchrow(self, sql, *a):
        if "as cleared_balance" in sql:
            return {"cleared_balance": 0, "cleared_count": 0, "total_lines": 2}
        if "statement_ending_balance" in sql:
            return {"tenant_id": "t", "statement_beginning_balance": 0, "statement_ending_balance": 0}
        if "FROM reconciliation_sessions" in sql:
            return {"status": "in_progress", "account_id": UUID(int=9)}
        if "COUNT(*)" in sql:
            return {"total": 0, "matched": 0}
        return None

    async def fetchval(self, sql, *a):
        return None

    async def fetch(self, sql, *a):
        return []


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return _A()


class _Berkas:
    filename = "koran.csv"

    def __init__(self, isi):
        self.isi = isi

    async def read(self):
        return self.isi


def _impor(monkeypatch, isi: bytes, peta: dict):
    c = _Conn()

    async def pool():
        return _Pool(c)
    monkeypatch.setattr(BR, "get_pool", pool)
    monkeypatch.setattr(BR, "get_user_context", lambda r: {"tenant_id": "t", "user_id": "u"})
    cfg = json.dumps({"format": "csv", "date_format": "YYYY-MM-DD", **peta})
    out = asyncio.run(BR.import_statement(object(), UUID(int=1), file=_Berkas(isi), config=cfg))
    return out, c


def test_csv_debit_kredit_bersen_utuh(monkeypatch):
    isi = b"Tanggal,Keterangan,Debit,Kredit,Saldo\n2026-12-01,Setoran,,150000.55,1150000.55\n2026-12-02,Listrik,50000.45,,1100000.10\n"
    out, c = _impor(monkeypatch, isi, {"date_column": "Tanggal", "description_column": "Keterangan", "debit_column": "Debit",
                                       "credit_column": "Kredit", "balance_column": "Saldo"})
    jumlah = [a[6] for a in c.sisip]
    saldo = [a[8] for a in c.sisip]
    assert jumlah == [Decimal("150000.55"), Decimal("50000.45")], jumlah  # dulu 150000 / 50000
    assert saldo == [Decimal("1150000.55"), Decimal("1100000.10")], saldo


def test_csv_kolom_nominal_bertanda_bersen(monkeypatch):
    isi = b"Tanggal,Keterangan,Nominal\n2026-12-01,Transfer masuk,1234.56\n2026-12-02,Biaya admin,-6.50\n"
    _, c = _impor(monkeypatch, isi, {"date_column": "Tanggal", "description_column": "Keterangan", "amount_column": "Nominal"})
    assert [(a[6], a[7]) for a in c.sisip] == [(Decimal("1234.56"), "credit"), (Decimal("6.50"), "debit")]


def test_sen_dan_pencocokan_sen_tepat():
    assert BR._sen("1234.567") == Decimal("1234.57") and BR._sen(None) == Decimal("0.00")
    assert BR._sen(Decimal("100.10")) != BR._sen(Decimal("100.00"))  # beda 10 sen = tidak "Exact amount match"
    src = inspect.getsource(BR.auto_match)
    assert 'line_amt = _sen(line["amount"])' in src and 'tx_amt = abs(_sen(tx["amount"]))' in src
    assert 'line_amt * Decimal("0.05")' in src


def test_tak_ada_int_pemotong_nominal_di_impor_dan_ofx():
    src = inspect.getsource(BR.import_statement)
    for pola in ("amount = int(", "running_balance = int(", "int(abs("):
        assert pola not in src, pola
    from app.services import bankfeed_parser as BP  # OFX: pembaca stdlib (BE2) kini sampai sen
    assert 'jumlah=abs(t.jumlah)' in inspect.getsource(BP.ofx_baris_sesi)


def test_selisih_dihitung_dari_numeric_sampai_sen_bukan_kolom_bigint():
    from app.services import rekon_selisih as RS

    class C:
        async def fetch(self, sql, *a):
            return [{"session_id": 1, "tercocok": Decimal("1000.00")}]
    row = {"id": 1, "statement_beginning_balance": Decimal("0"), "statement_ending_balance": Decimal("1000.75"), "difference": 1}
    assert asyncio.run(RS.selisih_sesi(C(), "t", [row]))[1][1] == Decimal("0.75")
    assert "difference = $3::numeric" in inspect.getsource(BR.update_reconciliation_session_stats)
    d = SessionDetail.model_fields
    assert d["difference"].annotation.__args__[0] is float and "difference_text" in d and d["cleared_balance"].annotation.__args__[0] is float


def test_v523_skema_saja_dan_rollback_menjaga_sen():
    from pathlib import Path
    mig = Path(__file__).resolve().parents[3] / "migrations"
    s = (mig / "V523__rekon_difference_numeric.sql").read_text()
    assert "ALTER COLUMN difference TYPE NUMERIC(18,2)" in s and "RAISE EXCEPTION 'V523" in s and "BEGIN;" not in s
    r = (mig / "V523__rekon_difference_numeric_ROLLBACK.sql").read_text()
    assert "difference <> trunc(difference)" in r and "TYPE BIGINT" in r


def test_satu_rumus_selisih_stats_respons_complete():
    from app.services import rekon_selisih as RS
    # kasus FE3: awal 1.000.000, akhir 1.200.000, tercocok bertanda +200.000 -> dulu stats (akhir − Σ) = 1.000.000 tapi
    # complete memakai juga awal -> 409 walau stats bilang lain. Kini satu rumus: 0 di keduanya.
    sel = RS.hitung(Decimal("1000000"), Decimal("1200000"), Decimal("200000"))
    assert sel == 0 and RS.status_selesai(sel)["can_complete"] and BR.blok_selesai(sel, []) is None
    sel2 = RS.hitung(Decimal("1000000"), Decimal("1200000.50"), Decimal("200000"))
    st = RS.status_selesai(sel2)
    assert sel2 == Decimal("0.50") and not st["can_complete"] and BR.blok_selesai(sel2, [])["code"] == st["blocked_code"]
    assert RS.status_selesai(None)["blocked_code"] == "SELISIH_REKONSILIASI"
    assert "CASE WHEN l.type = 'credit' THEN l.amount ELSE -l.amount END" in RS.SQL_TERCOCOK_BERTANDA
    for f in (BR.update_reconciliation_session_stats, BR.complete_session):
        src = inspect.getsource(f)
        assert "RS.SQL_TERCOCOK_BERTANDA" in src and "RS.hitung(" in src, f.__name__
    assert "RS.selisih_sesi(" in inspect.getsource(BR.get_session) and "RS.selisih_sesi(" in inspect.getsource(BR.list_sessions)
    assert "CASE WHEN l.type = 'credit' THEN l.amount ELSE -l.amount END" in RS.SQL_TERCOCOK_BANYAK and "hitung(" in inspect.getsource(RS.selisih_sesi)
    assert 'data.get("can_complete")' in inspect.getsource(BR.get_session_summary)
