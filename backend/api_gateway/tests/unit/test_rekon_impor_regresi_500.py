"""Regresi TIKET TINGGI 4 Des 2026: impor koran sesi rekon SELALU 500 di LIVE. Akar: UPDATE stats memakai kolom yang tak ada di skema prod (cleared_count,
total_statement_lines), NameError tenant_id (re-import), match memakai bank_transactions.account_id (skema: bank_account_id) dan melewatkan
reconciliation_matches.transaction_id NOT NULL. Tiruan koneksi TIDAK mengevaluasi SQL -> kebenaran SQL dikunci tes teks vs skema prod + uji nyata PG
(scripts/ops/uji-nyata-rekon-impor-fix.py: impor, re-import, match, unmatch, auto-match)."""
import asyncio
import builtins
import pathlib
import re
import symtable
from decimal import Decimal as D
from uuid import UUID

from app.routers import bank_reconciliation as BR

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
SRC = (APP / "routers" / "bank_reconciliation.py").read_text()

# information_schema.columns prod, 4 Des 2026 (reconciliation_sessions)
KOLOM_SESI_PROD = {"id", "tenant_id", "account_id", "statement_date", "statement_start_date", "statement_end_date", "statement_beginning_balance",
                   "statement_ending_balance", "cleared_balance", "difference", "status", "created_by", "created_at", "updated_at", "completed_at"}


def test_tak_ada_nama_tak_terdefinisi_di_router_rekon():
    """Kelas bug NameError (tenant_id di cabang re-import): setiap nama global yang dirujuk fungsi harus ada di modul/builtins."""
    top = symtable.symtable(SRC, "bank_reconciliation.py", "exec")
    modul = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace() or s.is_parameter()}
    tak = []

    def jelajah(t):
        for s in t.get_symbols():
            n = s.get_name()
            if s.is_global() and s.is_referenced() and n not in modul and not hasattr(builtins, n):
                tak.append((t.get_name(), n))
        for ch in t.get_children():
            jelajah(ch)
    jelajah(top)
    assert tak == [], f"nama tak terdefinisi: {tak}"


def test_update_sesi_hanya_kolom_yang_ada_di_skema_prod():
    ada = 0
    for f in APP.rglob("*.py"):
        for m in re.finditer(r"UPDATE reconciliation_sessions\s+SET(.*?)(?:WHERE|RETURNING|\"\"\"|\")", f.read_text(), re.S):
            kolom = set(re.findall(r"([a-z_]+)\s*=\s*", re.sub(r"--[^\n]*", "", m.group(1))))
            ada += 1
            assert kolom <= KOLOM_SESI_PROD, f"{f.name}: kolom tak ada di skema prod: {kolom - KOLOM_SESI_PROD}"
    assert ada >= 3


class _Conn:
    def __init__(self): self.sql, self.args = None, None
    async def fetchrow(self, sql, *a):
        return {"tenant_id": "t", "statement_beginning_balance": D("0"), "statement_ending_balance": D("100")}
    async def fetchval(self, sql, *a): return D("0")
    async def execute(self, sql, *a): self.sql, self.args = sql, a


def test_stats_sesi_menulis_cleared_balance_dan_difference_saja():
    c = _Conn()
    asyncio.run(BR.update_reconciliation_session_stats(c, UUID(int=1)))
    assert "cleared_count" not in c.sql and "total_statement_lines" not in c.sql
    assert "cleared_balance = $2" in c.sql and "difference = $3::numeric" in c.sql
    assert c.args == (UUID(int=1), D("0"), D("100.00"))                                  # difference = akhir − (awal + tercocok)


def test_match_memakai_kolom_skema_dan_menulis_transaction_id():
    m = SRC.split("async def create_match")[1].split("async def remove_match")[0]
    assert "AND bank_account_id = $2 AND tenant_id = $3" in m and "AND account_id = $2" not in m
    assert "id, tenant_id, session_id, statement_line_id, transaction_id," in m          # NOT NULL
    assert "for _i, _tx in enumerate(tx_ids)" in m and "match_id if _i == 0 else uuid.uuid4()" in m


def test_lepas_menghapus_semua_baris_baris_koran_dan_reimport_memakai_ctx():
    r = SRC.split("async def remove_match")[1].split("async def auto_match")[0]
    assert "DELETE FROM reconciliation_matches WHERE session_id = $1 AND statement_line_id = $2 AND tenant_id = $3" in r
    imp = SRC.split("async def import_statement")[1].split("@router.get(\"/sessions/{session_id}/statements\"")[0]
    assert imp.count('ctx["tenant_id"],  # sapuan tenant 26 Sep 2026') == 1 and "\n                        tenant_id,\n" not in imp and "\n                    tenant_id,  #" not in imp


def test_galat_impor_tak_terduga_kalimat_indonesia_status_500():
    imp = SRC.split("async def import_statement")[1].split("@router.get(\"/sessions/{session_id}/statements\"")[0]
    assert 'raise HTTPException(status_code=500, detail="Gagal mengimpor rekening koran.' in imp and "Failed to import statement" not in imp


def test_rute_catat_dari_baris_dihapus_dan_tak_ada_sisa():
    """4 Des 2026: POST /sessions/{id}/transactions (catat dari baris) selalu 500 sejak ditulis, tak dipanggil FE -> DIHAPUS (putusan MASTER, izin 5).
    GET pada path yang sama (daftar mutasi buku sesi, dipakai FE) WAJIB tetap ada."""
    rute = {(m, r.path) for r in BR.router.routes for m in getattr(r, "methods", ())}
    p = "/sessions/{session_id}/transactions"        # router tanpa prefix (prefix dipasang saat include_router)
    assert ("POST", p) not in rute and ("GET", p) in rute
    assert not hasattr(BR, "create_transaction_from_line")
    mw = (APP / "middleware" / "permission_middleware.py").read_text()
    assert not re.search(r'sessions/\[\^/\]\+/transactions\$", \["POST"\]', mw)
    assert "POST /api/bank-reconciliation/sessions/{session_id}/transactions" not in (APP.parent / "tests" / "unit" / "inventaris_rute_tulis.txt").read_text()
    sk = (APP / "schemas" / "bank_reconciliation.py").read_text()
    assert "CreateTransactionFromLineRequest" not in sk and "CreateTransactionResponse" not in sk


def test_unified_chat_tandai_cocok_memakai_fungsi_stats_bukan_kolom_fiktif():
    uc = (APP / "routers" / "unified_chat.py").read_text()
    assert "SET matched_count" not in uc and "unmatched_count = (" not in uc and "UPDATE reconciliation_sessions" not in uc
    assert "update_reconciliation_session_stats as _upd_stats" in uc and "await _upd_stats(pool, uuid_mod.UUID(_sess_id))" in uc


def test_saldo_tercocok_rumus_tunggal_dan_ada_di_respons_sesi():
    from app.services import rekon_selisih as RS
    assert RS.saldo_tercocok(D("500"), D("100")) == D("600.00")
    assert RS.saldo_tercocok(D("0"), None) == D("0.00") and RS.saldo_tercocok(None, D("1")) is None
    # satu rumus: selisih = akhir − saldo_tercocok
    assert RS.hitung(D("500"), D("700"), D("100")) == D("700") - RS.saldo_tercocok(D("500"), D("100"))
    g = SRC.split("async def get_session")[1].split("@router")[0]
    assert '"saldo_tercocok": None if _stc is None else float(_stc)' in g and '"saldo_tercocok_text"' in g
    assert '_stc = RS.saldo_tercocok(row["statement_beginning_balance"], _tercocok)' in g
