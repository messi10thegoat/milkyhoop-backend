#!/bin/bash
# V542 (13 fungsi penomoran, p_tanggal opsional) di PG14 KOSONG sekali-pakai + skema-saja milkydb. Pakai: jalan.sh <pohon-V542> <folder-sintetis> [tanpa-tanggal|tanpa-heal]
W=$1; D=$2; SAB=${3:-}; M=$W/backend/migrations; N=be4v542-$$
up=$M/V542__penomoran_tanggal_dokumen.sql; down=$M/V542__penomoran_tanggal_dokumen_ROLLBACK.sql
docker run -d --rm --name $N --network none --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=x -e POSTGRES_DB=uji postgres:14 >/dev/null
trap 'docker rm -f $N >/dev/null 2>&1' EXIT
for i in $(seq 40); do docker exec $N pg_isready -U postgres -d uji >/dev/null 2>&1 && break; sleep 1; done; sleep 2
q() { docker exec -i -e PGOPTIONS="-c session_replication_role=replica" $N psql -v ON_ERROR_STOP=1 -q -At -U postgres -d uji "$@"; }
U=$(cat $up); R=$(cat $down)
case "$SAB" in
  tanpa-tanggal) U=$(echo "$U" | sed 's/COALESCE(p_tanggal, tanggal_bisnis(p_tenant_id))/tanggal_bisnis(p_tenant_id)/g');;
  tanpa-heal) U=$(echo "$U" | sed 's/EXIT WHEN NOT EXISTS.*/EXIT;/');;
esac
H=0; T=0; ok() { T=$((T+1)); if [ "$2" = "$3" ]; then H=$((H+1)); echo "PASS $1"; else echo "FAIL $1 (harap $3, dapat $2)"; fi; }
bash $D/salin-skema.sh $N uji || exit 2
# fungsi + argumen: nama|argumen-lama(tanpa tanggal)|pola-bulan-2026-03|pola-bulan-2027-07
FN="generate_sales_invoice_number|'t1','INV'|generate_sales_order_number|'t1','SO'|generate_quote_number|'t1','QUO'|generate_purchase_order_number|'t1','PO'|generate_bill_number|'t1','BILL'|generate_purchase_bill_number|'t1'|generate_bank_transfer_number|'t1','TRF'|generate_credit_note_number|'t1','CN'|generate_customer_deposit_number|'t1','DEP'|generate_proforma_number|'t1','PRO'|generate_vendor_credit_number|'t1','VC'|generate_vendor_deposit_number|'t1'|generate_employee_advance_number|'t1'"
IFS='|' read -ra A <<< "$FN"
# pasangkan: nama diikuti argumen (parsing sederhana: elemen berawalan generate_ = nama)
NAMA=(); ARG=(); for e in "${A[@]}"; do case "$e" in generate_*) NAMA+=("$e");; *) ARG+=("$e");; esac; done
# --- sebelum naik: panggilan lama jalan (garis dasar)
f0=0; for i in "${!NAMA[@]}"; do r=$(q -c "select ${NAMA[$i]}(${ARG[$i]})" 2>/dev/null); [ -n "$r" ] || f0=$((f0+1)); done
ok "S0 sebelum naik: 13 fungsi lama dipanggil biasa (gagal=0)" "$f0" "0"
echo "$U" | q -1 >/dev/null 2>/tmp/e542; ok "S1 naik: rc=0 (13 fungsi diganti)" "$?" "0"; head -2 /tmp/e542 | sed 's/^/   naik: /'
echo "$U" | q -1 >/dev/null 2>&1; ok "S2 naik ulang idempoten (rc=0)" "$?" "0"
# --- netral: tanpa p_tanggal = perilaku lama (bulan SEKARANG)
bs=$(date -u +%y%m); by=$(date -u +%Y); f1=0
for i in "${!NAMA[@]}"; do r=$(q -c "select ${NAMA[$i]}(${ARG[$i]})" 2>&1); echo "$r" | grep -qE "$by|$bs" || { f1=$((f1+1)); echo "   netral ${NAMA[$i]}: $r"; }; done
ok "S3 tanpa p_tanggal: nomor memuat bulan/tahun sekarang (gagal=0)" "$f1" "0"
# --- mengikuti tanggal dokumen
f2=0; for i in "${!NAMA[@]}"; do n=${NAMA[$i]}
  if [ "$n" = generate_vendor_deposit_number ]; then pa='2026'; pb='2027'; else pa='2603|2026-03|202603'; pb='2707|2027-07|202707'; fi
  ra=$(q -c "select $n(${ARG[$i]},'2026-03-15'::date)" 2>&1); rb=$(q -c "select $n(${ARG[$i]},'2027-07-20'::date)" 2>&1)
  echo "$ra" | grep -qE "$pa" && echo "$rb" | grep -qE "$pb" || { f2=$((f2+1)); echo "   tanggal $n: $ra | $rb"; }; done
ok "S4 dengan p_tanggal: nomor mengikuti tanggal dokumen, 13 fungsi (gagal=0)" "$f2" "0"
# --- penyembuhan-diri: penghitung tertinggal, nomor sudah terpakai -> melompat, tanpa tabrakan
q <<'SQL' >/dev/null 2>&1
DO $$ DECLARE c text; v text; BEGIN
  v := 'TRF-2605-0001';
  EXECUTE format('INSERT INTO bank_transfers (%s) SELECT %s', (SELECT string_agg(quote_ident(column_name), ',') FROM information_schema.columns WHERE table_name='bank_transfers' AND is_nullable='NO' AND column_default IS NULL),
    (SELECT string_agg(CASE WHEN column_name='transfer_number' THEN quote_literal(v) WHEN column_name='tenant_id' THEN quote_literal('t1') WHEN data_type='uuid' THEN 'gen_random_uuid()' WHEN data_type IN ('date') THEN 'current_date' WHEN data_type LIKE 'timestamp%' THEN 'now()' WHEN data_type IN ('integer','bigint','numeric','smallint') THEN '1' WHEN data_type='boolean' THEN 'false' WHEN data_type IN ('jsonb','json') THEN quote_literal('{}') ELSE quote_literal('x') END, ',') FROM information_schema.columns WHERE table_name='bank_transfers' AND is_nullable='NO' AND column_default IS NULL));
END $$;
SQL
r=$(q -c "select generate_bank_transfer_number('t1','TRF','2026-05-10'::date)" 2>&1)
ok "S5 penyembuhan-diri: TRF-2605-0001 sudah ada -> terbit nomor lain tanpa galat" "$(echo "$r" | grep -qE '^TRF-2605-000[2-9]$' && echo 1 || echo 0)" "1"; echo "   S5 jawaban: $r"
# --- rollback memulihkan tanda tangan lama
echo "$R" | q -1 >/dev/null 2>/tmp/e542r; ok "S6 rollback: rc=0" "$?" "0"; head -2 /tmp/e542r | sed 's/^/   rb: /'
f3=0; for i in "${!NAMA[@]}"; do r=$(q -c "select ${NAMA[$i]}(${ARG[$i]})" 2>/dev/null); [ -n "$r" ] || f3=$((f3+1)); done
ok "S7 sesudah rollback: panggilan lama jalan (gagal=0)" "$f3" "0"
r=$(q -c "select generate_bank_transfer_number('t1','TRF','2026-05-10'::date)" 2>&1); ok "S8 sesudah rollback: bentuk 3-argumen tak ada lagi" "$(echo "$r" | grep -q 'does not exist' && echo 1 || echo 0)" "1"
echo "$U" | q -1 >/dev/null 2>&1; ok "S9 naik lagi sesudah rollback (rc=0)" "$?" "0"
echo "HASIL $H / $T"; [ $H = $T ]
