# A8 lanjutan uji konkurensi NYATA (PG sekali-pakai, skema sintetis, TANPA data produksi):
# N penulis paralel PER (awalan, bulan dokumen), koneksi & transaksi terpisah, memanggil NOMOR.nomor_jurnal / NOMOR.nomor_otomatis ASLI
# (flag penomoran_tanggal_dokumen_v1 NYALA di tenant uji-a8; MATI di uji-a8-mati = kontrol perilaku lama), lalu INSERT + COMMIT.
import asyncio
import os
import sys
from collections import defaultdict
from datetime import date

import asyncpg

sys.path.insert(0, "/app/backend/api_gateway")
from app.services import nomor_dokumen as NOMOR  # noqa: E402

N = int(os.environ.get("N", "8"))
JURNAL = ["RCV", "COGS-CN", "RF", "DPJ", "DA", "DR", "RR", "PJ"]
DEPOSIT = ["OVP", "KRD"]
BULAN = [date(2026, 10, 15), date(2026, 11, 20), date(2026, 12, 11)]


async def satu(dsn, tid, awalan, tgl):
    c = await asyncpg.connect(dsn)
    try:
        async with c.transaction():
            if awalan in DEPOSIT:
                n = await NOMOR.nomor_otomatis(c, tid, f"SELECT generate_customer_deposit_number($1, '{awalan}')", tgl)
                await asyncio.sleep(0.03)
                await c.execute("INSERT INTO customer_deposits (tenant_id, deposit_number) VALUES ($1, $2)", tid, n)
            else:
                n = await NOMOR.nomor_jurnal(c, tid, f"SELECT get_next_journal_number($1, '{awalan}')", tgl)
                await asyncio.sleep(0.03)
                await c.execute("INSERT INTO journal_entries (tenant_id, journal_number) VALUES ($1, $2)", tid, n)
        return (awalan, tgl, n)
    finally:
        await c.close()


async def main():
    dsn = "postgresql://postgres:x@%s/uji" % os.environ["PGH"]
    kerja = [(a, t) for a in JURNAL + DEPOSIT for t in BULAN for _ in range(N)]
    hasil = await asyncio.gather(*[satu(dsn, "uji-a8", a, t) for a, t in kerja])
    nomor = [h[2] for h in hasil]
    ganda = len(nomor) - len(set(nomor))
    salah_bulan = [h for h in hasil if h[2].split("-")[-2] != h[1].strftime("%y%m")]
    # jurnal: tiap (awalan, bulan) = 1..N tanpa lubang; uang muka: penghitung bersama per bulan (OVP+KRD) = 1..2N tanpa lubang
    grup = defaultdict(list)
    for a, t, n in hasil:
        grup[(a if a in JURNAL else "DEP*", t.strftime("%y%m"))].append(int(n.split("-")[-1]))
    lubang = {k: sorted(v) for k, v in grup.items() if sorted(v) != list(range(1, len(v) + 1))}
    # kontrol flag MATI: tanggal dokumen diabaikan -> semua bulan hari ini (perilaku lama)
    mati = await asyncio.gather(*[satu(dsn, "uji-a8-mati", "RCV", t) for t in BULAN for _ in range(2)])
    c = await asyncpg.connect(dsn)
    hari_ini = await c.fetchval("SELECT to_char(tanggal_bisnis('uji-a8-mati'), 'YYMM')")
    await c.close()
    mati_ok = all(m[2].split("-")[-2] == hari_ini for m in mati) and len({m[2] for m in mati}) == len(mati)
    print("CONTOH", sorted(nomor)[:3])
    print("HASIL N=%d per (awalan,bulan) total=%d ganda=%d salah_bulan=%d lubang=%d mati_ok=%s" % (N, len(nomor), ganda, len(salah_bulan), len(lubang), mati_ok))
    if lubang:
        print("LUBANG", list(lubang.items())[:3])
    print("PASS" if ganda == 0 and not salah_bulan and not lubang and mati_ok else "FAIL")


asyncio.run(main())
