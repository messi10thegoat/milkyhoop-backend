#!/bin/bash
# Sabotase L5 laporan kasbon: tiap sabotase WAJIB membuat >=1 tes merah; kontrol & pulih hijau.
cd "$(dirname "$0")/../../backend/api_gateway" || exit 2
T="tests/unit/test_employee_advance_laporan.py"
R=app/routers/employee_advances.py; S=app/services/employee_advance_laporan.py
# cache bytecode BARU tiap putaran: sabotase yang hanya menukar urutan baris berukuran sama -> .pyc basi (kunci mtime+ukuran) menjalankan versi lama
run(){ PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. /tmp/vt/bin/python -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab(){ # berkas, lama, baru, nama
  cp "$1" /tmp/sab5.bak
  python3 - "$1" "$2" "$3" <<'PY'
import sys
p,a,b=sys.argv[1:4]; s=open(p).read()
assert a in s, "pola sabotase tak ditemukan: "+a
open(p,"w").write(s.replace(a,b,1))
PY
  echo "$4:"; run; cp /tmp/sab5.bak "$1"
}
echo kontrol:; run
# pola menyertakan `return []` karena /summary (rute lama) memakai baris _saring_pay_group yang sama persis
sab $R '        pg = await _saring_pay_group(conn, ctx, "m.employee_id", params)
        if pg == "":
            return []' '        pg = None
        if pg == "":
            return []' "s1-pagar-daftar-dicabut"
sab $R 'if not ada or not await employee_in_scope(conn, tid, ctx["user_id"], employee_id):' 'if not ada:' "s2-employee_in_scope-dicabut"
sab $R '        rows = await _ambil_gerakan(conn, ctx)
    return L.susun_piutang' '        rows = await conn.fetch(L.SQL_GERAKAN.format(extra=""), ctx["tenant_id"])
    return L.susun_piutang' "s3-ekspor/layar-tanpa-pagar"
sab $R 'if not ada or not await employee_in_scope(conn, tid, ctx["user_id"], employee_id):
            raise HTTPException(status_code=404, detail="Karyawan tidak ditemukan")' 'if not ada:
            raise HTTPException(status_code=404, detail="Karyawan tidak ditemukan")
        if not await employee_in_scope(conn, tid, ctx["user_id"], employee_id):
            raise HTTPException(status_code=403, detail="Di luar cakupan")' "s4-luar-cakupan-403-bocorkan-keberadaan"
sab $S 'WHERE m.tenant_id = $1{extra}' 'WHERE 1=1{extra}' "s5-filter-tenant-dicabut"
sab $S 'if _tgl(r) > per_tanggal:
            continue' 'if False:
            continue' "s6-per_tanggal-diabaikan"
sab $S '        a = _d(r["amount"])
        saldo[str(r["advance_id"])] = saldo.get(str(r["advance_id"]), Decimal(0)) + a
        if not r["payroll_id"] or not (date_from <= _tgl(r) <= date_to):
            continue' '        a = _d(r["amount"])
        if not r["payroll_id"] or not (date_from <= _tgl(r) <= date_to):
            continue
        saldo[str(r["advance_id"])] = saldo.get(str(r["advance_id"]), Decimal(0)) + a' "s7-sisa-sesudah-hanya-dari-gerakan-periode"
echo pulih:; run
git diff --stat -- app | tail -1
