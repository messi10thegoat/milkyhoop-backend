#!/usr/bin/env bash
# Sabotase regresi impor koran 500: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_rekon_impor_regresi_500.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
X=app/routers/bank_reconciliation.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-stats-kolom-cleared_count-kembali $X '        SET cleared_balance = $2,
            difference = $3::numeric,' '        SET cleared_balance = $2, cleared_count = 0,
            difference = $3::numeric,'
sab s2-nameerror-tenant_id-reimport $X '                    ctx["tenant_id"],  # sapuan tenant 26 Sep 2026' '                    tenant_id,  # sapuan tenant 26 Sep 2026'
sab s3-match-kolom-account_id $X 'WHERE id = ANY($1) AND bank_account_id = $2 AND tenant_id = $3' 'WHERE id = ANY($1) AND account_id = $2 AND tenant_id = $3'
sab s4-match-tanpa-transaction_id $X '                            id, tenant_id, session_id, statement_line_id, transaction_id,
                            match_type, confidence, created_by, created_at
                        ) VALUES ($1, $2, $3, $4, $5, $6, '"'"'manual'"'"', $7, NOW())' '                            id, tenant_id, session_id, statement_line_id,
                            match_type, confidence, created_by, created_at
                        ) VALUES ($1, $2, $3, $4, $6, '"'"'manual'"'"', $7, NOW())'
sab s5-match-hanya-satu-baris $X 'for _i, _tx in enumerate(tx_ids):' 'for _i, _tx in enumerate(tx_ids[:1]):'
sab s6-lepas-hapus-satu-baris $X '"DELETE FROM reconciliation_matches WHERE session_id = $1 AND statement_line_id = $2 AND tenant_id = $3",
                session_id,
                match["statement_line_id"],
                ctx["tenant_id"],' '"DELETE FROM reconciliation_matches WHERE id = $1 AND $2::uuid IS NOT NULL AND $3::text IS NOT NULL",
                match_id,
                match["statement_line_id"],
                ctx["tenant_id"],'
sab s7-galat-impor-generik-inggris $X 'detail="Gagal mengimpor rekening koran. Coba lagi; bila berulang, hubungi dukungan.")' 'detail="Failed to import statement")'
sab s8-nama-tak-terdefinisi-baru $X '        logger.error(f"Error importing statement: {e}", exc_info=True)' '        logger.error(f"Error importing statement: {e} {nama_tak_ada_xyz}", exc_info=True)'
sab s9-rute-catat-dari-baris-hidup-lagi $X '# 4 Des 2026: POST /sessions/{id}/transactions (catat dari baris) DIHAPUS' '@router.post("/sessions/{session_id}/transactions")
async def create_transaction_from_line(request: Request, session_id: UUID):
    return None
# 4 Des 2026: POST /sessions/{id}/transactions (catat dari baris) DIHAPUS'
sab s10-permission-peta-rute-hidup-lagi app/middleware/permission_middleware.py '    (r"^/api/bank-reconciliation/sessions/[^/]+/match$", ["POST"], "kas_bank", "P"),' '    (r"^/api/bank-reconciliation/sessions/[^/]+/match$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/transactions$", ["POST"], "kas_bank", "C"),'
sab s11-unified-chat-kolom-fiktif-kembali app/routers/unified_chat.py '                        await _upd_stats(pool, uuid_mod.UUID(_sess_id))' '                        await pool.execute("UPDATE reconciliation_sessions SET matched_count = 0 WHERE id = $1", uuid_mod.UUID(_sess_id))'
sab s12-saldo-tercocok-dari-kolom-lama $X '"saldo_tercocok": None if _stc is None else float(_stc),' '"saldo_tercocok": row["cleared_balance"],'
sab s13-saldo-tercocok-tanpa-saldo-awal app/services/rekon_selisih.py '    return _d(awal) + _d(tercocok or 0)' '    return _d(tercocok or 0)'
printf "%-44s %s\n" "pulih:" "$(run)"
