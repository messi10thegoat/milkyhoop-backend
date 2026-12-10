"""BE3 (10 Des 2026; putusan MASTER via WORKSPACE): UJI KONKURENSI dua apply Nota Kredit BERBEDA ke faktur SAMA serentak.
Hipotesis (baca kode deploy/master): apply_nota_kredit_core mengunci CREDIT_NOTE_APPLY:<cn_id> (per NK, bukan per faktur);
pastikan_cn_muat_faktur (SUM credit_notes bertaut) + pastikan_potongan_muat_sisa membaca tanpa kunci faktur -> di READ COMMITTED
kedua transaksi tak melihat tautan satu sama lain -> keduanya lolos -> NK bertaut 600.000 > faktur 500.000 (sisa < 0).
Faktur 500.000; NK A 300.000 + NK B 300.000 (potongan), apply SERENTAK, N percobaan. Urutan sah menolak satu sisi.
TEMBUS = dua 2xx dan sisa < 0 -> J.gagal. Tanpa perubahan perilaku."""
import asyncio

from skenario_balapan_nk_bayar import LEBAR, _faktur, _nk, _sisa

N = 8   # di bawah pembatas laju lengan B (24 -> 429 di percobaan 11)


async def jalankan(J):
    # KONTROL berurutan: NK kedua TANPA balapan harus ditolak (bila lolos, masalahnya logika, bukan konkurensi)
    inv = await _faktur(J, 90)
    a, b = await _nk(J, 91), await _nk(J, 92)
    body = {"applications": [{"invoice_id": inv, "amount": "300000"}]}
    s1, _ = await J.langkah("90h_kontrol_a", "POST", f"/api/credit-notes/{a}/apply", body, harap=LEBAR)
    s2, _ = await J.langkah("90i_kontrol_b", "POST", f"/api/credit-notes/{b}/apply", body, harap=LEBAR)
    print(f"KONTROL berurutan: apply_a={s1} apply_b={s2} sisa={await _sisa(J, inv)}", flush=True)
    if not (200 <= s1 < 300 and s2 == 400):
        J.gagal("90_kontrol", f"berurutan harus 2xx lalu 400; dapat {s1}/{s2}")
    tembus, tertahan, aneh = [], 0, []
    for i in range(1, N + 1):
        inv = await _faktur(J, i)
        a, b = await _nk(J, i), await _nk(J, 100 + i)
        if not (a and b):
            return J.gagal(f"{i:02d}_prasyarat", "NK tak terbuat")
        s0 = await _sisa(J, inv)
        if s0 != 500000:
            return J.gagal(f"{i:02d}_prasyarat", f"sisa awal faktur {s0}, harap 500000")
        body = {"applications": [{"invoice_id": inv, "amount": "300000"}]}
        (sa, _), (sb, _) = await asyncio.gather(
            J.langkah(f"{i:02d}h_apply_a", "POST", f"/api/credit-notes/{a}/apply", body, harap=LEBAR),
            J.langkah(f"{i:02d}i_apply_b", "POST", f"/api/credit-notes/{b}/apply", body, harap=LEBAR))
        sisa = await _sisa(J, inv)
        ok = lambda s: 200 <= s < 300
        if ok(sa) and ok(sb):
            tembus.append((i, sisa))
        elif ok(sa) != ok(sb) and sisa == 200000:
            tertahan += 1
        else:
            aneh.append((i, sa, sb, str(sisa)))
    print(f"HASIL balapan NK x NK: N={N} tertahan={tertahan} TEMBUS={len(tembus)} aneh={len(aneh)}", flush=True)
    for t in tembus:
        J.gagal(f"tembus_{t[0]:02d}", f"dua NK lolos; sisa faktur akhir {t[1]} (500.000 - 300.000 - 300.000)")
    for x in aneh:
        J.gagal(f"aneh_{x[0]:02d}", f"apply_a={x[1]} apply_b={x[2]} sisa={x[3]} (bukan pola tertahan/tembus)")
