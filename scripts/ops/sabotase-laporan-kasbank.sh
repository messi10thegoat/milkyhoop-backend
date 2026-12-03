cd ~/milkyhoop-be-b2/backend/api_gateway
T="tests/unit/test_kasbank_laporan_arus.py"; F=app/services/kasbank_laporan_arus.py
run(){ PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. /tmp/vt/bin/python -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
cp $F /tmp/kla.bak
echo kontrol; run
sed -i '' 's/        if (net > 0) != masuk or net == 0:\n            continue\n        jml/X/' $F
python3 - <<'PY'
import re
p="app/services/kasbank_laporan_arus.py"; s=open(p).read()
s=s.replace('jml = net if masuk else -net','jml = net', 1); open(p,"w").write(s)
PY
echo s1-pembayaran-negatif; run; cp /tmp/kla.bak $F
python3 - <<'PY'
p="app/services/kasbank_laporan_arus.py"; s=open(p).read()
s=s.replace('AND je.source_type <> ALL($5::text[])\nGROUP BY ba.id','GROUP BY ba.id',1); open(p,"w").write(s)
PY
echo s2-saldo-awal-ikut; run; cp /tmp/kla.bak $F
python3 - <<'PY'
p="app/services/kasbank_laporan_arus.py"; s=open(p).read()
s=s.replace("AND is_effective_journal(je.id)\nWHERE ba.tenant_id = $1","\nWHERE ba.tenant_id = $1",1); open(p,"w").write(s)
PY
echo s3-jurnal-tak-efektif-ikut; run; cp /tmp/kla.bak $F
python3 - <<'PY'
p="app/services/kasbank_laporan_arus.py"; s=open(p).read()
s=s.replace("HAVING SUM(jl.debit - jl.credit) < 0)","HAVING SUM(jl.debit - jl.credit) > 0)",1); open(p,"w").write(s)
PY
echo s4-beban-arah-salah; run; cp /tmp/kla.bak $F
echo pulih; run
