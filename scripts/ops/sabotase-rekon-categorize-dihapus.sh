#!/usr/bin/env bash
# Sabotase penghapusan categorize (4 Des 2026): tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola tak unik/hilang = AssertionError (grep wajib 0).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_rekon_categorize_dihapus.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" "$T" 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-46s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
BR=app/routers/bank_reconciliation.py; WE=app/services/unified_agent/workflow_engine.py; OR=app/services/unified_agent/orchestrator.py
PM=app/middleware/permission_middleware.py; TE=app/services/unified_agent/tool_executor.py
printf "%-46s %s\n" "kontrol:" "$(run)"
sab s1-rute-categorize-kembali $BR 'PENANDA_REKON_LAMA_PAGAR = "rekon-lama-pagar-w20261110"' 'PENANDA_REKON_LAMA_PAGAR = "rekon-lama-pagar-w20261110"

@router.post("/sessions/{session_id}/categorize")
async def categorize_statement_line(session_id: str):
    return {}
'
sab s2-konstanta-pagar-ikut-terhapus $BR 'PENANDA_REKON_LAMA_PAGAR = "rekon-lama-pagar-w20261110"' 'PENANDA_X = "rekon-lama-pagar-w20261110"'
sab s3-orchestrator-verified-masih-ada $OR '        "confirm_single_match",
        "start_workflow",' '        "confirm_single_match",
        "categorize_statement",
        "start_workflow",'
sab s4-instruksi-tanpa-larangan-aksi-tulis $WE 'JANGAN panggil propose_direct_action untuk transaksi ini. ' ''
sab s5-instruksi-tanpa-arah-catat-manual $WE 'catat manual lewat menu Kas & Bank (Uang Masuk atau Uang Keluar), lalu tawarkan '"'"'Lewati'"'"' untuk lanjut' 'abaikan saja untuk lanjut'
sab s6-instruksi-no-match-menyuruh-categorize $WE 'Tidak ada tagihan atau faktur yang cocok untuk transaksi:' 'Propose categorize_statement. Tidak ada tagihan atau faktur yang cocok untuk transaksi:'
sab s7-peta-izin-categorize-kembali $PM '    (r"^/api/bank-reconciliation/sessions/[^/]+/cancel$", ["POST"], "kas_bank", "V"),' '    (r"^/api/bank-reconciliation/sessions/[^/]+/categorize$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/cancel$", ["POST"], "kas_bank", "V"),'
sab s8-kartu-no-match-label-salah $TE '        confirm_label = "Ok, cocokkan"
    else:
        confirm_label = "Ok"' '        confirm_label = "Ok, cocokkan"
    else:
        confirm_label = "Ok, catat biaya"'
printf "%-46s %s\n" "pulih:" "$(run)"
