#!/bin/bash
# Sabotase #14 Arus Kas per Akun + #4/#5 sisi rekonsiliasi: tiap sabotase WAJIB membuat tepat >=1 tes merah; kontrol & pulih hijau.
cd "$(dirname "$0")/../../backend/api_gateway" || exit 2
T="tests/unit/test_kasbank_laporan_arus.py tests/unit/test_kasbank_rekon_sisi.py"
A=app/services/kasbank_laporan_arus.py; R=app/services/kasbank_rekon_laporan.py
run(){ PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. /tmp/vt/bin/python -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab(){ # berkas, lama, baru, nama
  cp "$1" /tmp/sab.bak
  python3 - "$1" "$2" "$3" <<'PY'
import sys
p,a,b=sys.argv[1:4]; s=open(p).read()
assert a in s, "pola sabotase tak ditemukan: "+a
open(p,"w").write(s.replace(a,b,1))
PY
  echo "$4:"; run; cp /tmp/sab.bak "$1"
}
echo kontrol:; run
sab $A "AND je.source_type <> ALL(\$5::text[]) AND jl.account_id IN" "AND jl.account_id IN" "s1-saldo-awal-ikut"
sab $A "AND is_effective_journal(je.id) AND je.journal_date BETWEEN \$3 AND \$4
      AND je.source_type <> ALL(\$5::text[]) AND jl.account_id IN" "AND je.journal_date BETWEEN \$3 AND \$4
      AND je.source_type <> ALL(\$5::text[]) AND jl.account_id IN" "s2-jurnal-tak-efektif-ikut"
sab $A "ROUND_HALF_UP), Decimal(str(r[\"keluar\"])).quantize(q, rounding=ROUND_HALF_UP)" "ROUND_HALF_EVEN), Decimal(str(r[\"keluar\"])).quantize(q, rounding=ROUND_HALF_EVEN)" "s3-pembulatan-half-even"
sab $R 'if r["tipe"] == "debit":
                j = -j' 'if False:
                j = -j' "s4-koran-debit-tak-negatif"
sab $R 'st = "dikecualikan" if r["status_koran"] == "excluded" else' 'st = "belum" if r["status_koran"] == "excluded" else' "s5-dikecualikan-masuk-total"
sab $R 'if status != "semua" and st != status:
            continue' 'if False:
            continue' "s6-saringan-status-mati"
echo pulih:; run
git diff --stat -- app | tail -1
