#!/usr/bin/env bash
# Sabotase Bank Feed OFX/XLSX: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_bankfeed_berkas_ofx_xlsx.py; A=app/attachment_limits.py; I=app/services/bankfeed_impor.py; P=app/services/bankfeed_parser.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-28s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-ofx-ekstensi $A '    ".ofx": "text/plain",
' ''
sab s2-alias-global $A '    ofx = ext in (".ofx", ".qfx") and ct in _CTYPE_OFX' '    ofx = ct in _CTYPE_OFX'
sab s3-impor-hanya-csv $I 'if ekstensi not in ("csv", "ofx", "qfx") and not xlsx:' 'if ekstensi != "csv" and not xlsx:'
sab s4-flag-diabaikan $I 'xlsx = ekstensi == "xlsx" and (await conn.fetchval(SQL_FLAG, tid, FLAG_XLSX)) is True' 'xlsx = ekstensi == "xlsx"'
sab s5-menyamar $I 'if isi[:4] == b"PK\x03\x04" and not xlsx:' 'if False:'
sab s6-angka-mentah $P 'return f"{Decimal(str(v)).quantize(SEN):f}"' 'return str(v)'
sab s7-batas-baris $P '            if n >= XLSX_MAKS_BARIS:' '            if False:'
sab s8-bom $P 'file_size for i in zipfile.ZipFile(io.BytesIO(isi)).infolist()) > XLSX_MAKS_URAI:' 'file_size for i in zipfile.ZipFile(io.BytesIO(isi)).infolist()) < 0:'
echo "pulih: $(run)"
