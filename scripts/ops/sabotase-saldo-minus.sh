cd ~/milkyhoop-be-b2/backend/api_gateway
T="tests/unit/test_kasbank_saldo_minus.py tests/unit/test_kasbank_b8.py"; F=app/services/kasbank_tulis.py
run(){ PYTHONPATH=.:../.. /tmp/vt/bin/python -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
cp $F /tmp/kt.bak
echo kontrol; run
sed -i '' 's/    _kas_minus(bl, asal, total, await minus_izin(conn, tid))   # butir 26.*/    (_kas_minus(bl, asal, total, await minus_izin(conn, tid)) if asal["account_type"] in TIPE_KAS else (bl.galat("SALDO_TIDAK_CUKUP", 400, "x") if _d(asal["saldo"]) < total else None))/' $F; echo s1-transfer-bank-blok; run; cp /tmp/kt.bak $F
sed -i '' 's/    if a\["account_type"\] in TIPE_KAS and not izin:/    if a["account_type"] in TIPE_KAS:/' $F; echo s2-kas-blok-saat-flag-nyala; run; cp /tmp/kt.bak $F
sed -i '' 's/        bl.peringatan.append({"code": "SALDO_MINUS"/        _x = ({"code": "SALDO_MINUS"/' $F; echo s3-peringatan-hilang; run; cp /tmp/kt.bak $F
echo pulih; run
