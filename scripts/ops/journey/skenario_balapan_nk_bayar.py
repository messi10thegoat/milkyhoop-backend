"""BE4 (10 Des 2026; permintaan WORKSPACE/MASTER, temuan TESTER 2 unit 29): UJI KONKURENSI Nota Kredit POTONGAN x Terima Pembayaran serentak di faktur SAMA.
Hipotesis: apply NK (credit_notes.py:98-108 pastikan_potongan_muat_sisa) membaca sisa faktur TANPA FOR UPDATE; receive-payment mengunci faktur (FOR UPDATE) tapi
apply NK tak ikut mengantre -> keduanya bisa lolos dgn sisa lama -> alokasi total > nilai faktur (sisa < 0).
Faktur 500.000; NK potongan 300.000 (belum bertaut) + bayar 300.000 SERENTAK, N percobaan (faktur+NK baru tiap percobaan).
Urutan sah mana pun menolak SATU sisi (sisa 200.000 < 300.000). TEMBUS = dua-duanya 2xx dan sisa faktur < 0 -> J.gagal (lapor MASTER + usul kunci). Tak ada perubahan kode/aturan uang."""
import asyncio
import uuid

from journey_lib import NAMA, PELANGGAN, T, BARANG
from skenario_so_penuh import so_body
from skenario_pdf_status import BCA_BA

DIKENAL = {}
N = 8   # BE3: di bawah pembatas laju lengan B (24 -> 429 di percobaan 13)
LEBAR = (200, 201, 400, 409, 422, 500)


async def _faktur(J, i):
    _, so = await J.langkah(f"{i:02d}a_so", "POST", "/api/sales-orders", so_body(J),
                            headers={"X-Idempotency-Key": f"journey-{uuid.uuid4()}"})
    so_id = so["data"]["id"]
    await J.langkah(f"{i:02d}b_confirm", "POST", f"/api/sales-orders/{so_id}/confirm")
    _, det = await J.langkah(f"{i:02d}c_detail", "GET", f"/api/sales-orders/{so_id}")
    await J.langkah(f"{i:02d}d_to_invoice", "POST", f"/api/sales-orders/{so_id}/to-invoice",
                    {"items": [{"so_item_id": det["data"]["items"][0]["id"], "quantity": 10}]})
    inv = (await J.faktur_so(so_id))[0]
    await J.langkah(f"{i:02d}e_post", "POST", f"/api/sales-invoices/{inv}/post", {})
    return inv


async def _nk(J, i):
    _, cn = await J.langkah(f"{i:02d}f_nk", "POST", "/api/credit-notes", {
        "customer_id": PELANGGAN, "customer_name": NAMA, "credit_note_date": J.hari.isoformat(),
        "reason": "discount", "reason_detail": "balapan be4",
        "items": [{"item_id": BARANG, "description": "Potongan harga balapan", "quantity": "6", "unit_price": "50000"}]})
    cn_id = ((cn or {}).get("data") or {}).get("id")
    if cn_id:
        await J.langkah(f"{i:02d}g_nk_post", "POST", f"/api/credit-notes/{cn_id}/post")
    return cn_id


async def _sisa(J, inv):
    async with J.pool.acquire() as c:
        r = await c.fetchrow("SELECT outstanding FROM compute_ar_outstanding($1) WHERE invoice_id = $2", T, uuid.UUID(inv))
        return None if r is None else r["outstanding"]


async def jalankan(J):
    tembus, tertahan, aneh = [], 0, []
    for i in range(1, N + 1):
        inv = await _faktur(J, i)
        cn = await _nk(J, i)
        if not cn:
            return J.gagal(f"{i:02d}_prasyarat", "NK tak terbuat")
        s0 = await _sisa(J, inv)
        if s0 != 500000:
            return J.gagal(f"{i:02d}_prasyarat", f"sisa awal faktur {s0}, harap 500000")
        apply_ = J.langkah(f"{i:02d}h_apply_nk", "POST", f"/api/credit-notes/{cn}/apply",
                           {"applications": [{"invoice_id": inv, "amount": "300000"}]}, harap=LEBAR)
        bayar = J.langkah(f"{i:02d}i_bayar", "POST", "/api/receive-payments", {
            "customer_id": PELANGGAN, "payment_date": J.hari.isoformat(), "payment_method": "bank_transfer",
            "bank_account_id": BCA_BA, "total_amount": "300000",
            "allocations": [{"invoice_id": inv, "amount_applied": "300000"}]},
            headers={"X-Idempotency-Key": f"journey-rp-{uuid.uuid4()}"}, harap=LEBAR)
        (sa, _), (sb, _) = await asyncio.gather(apply_, bayar)
        sisa = await _sisa(J, inv)
        ok = lambda s: 200 <= s < 300
        if ok(sa) and ok(sb):
            tembus.append((i, sisa))
        elif ok(sa) != ok(sb) and sisa == 200000:
            tertahan += 1
        else:
            aneh.append((i, sa, sb, str(sisa)))
    print(f"HASIL balapan NK potongan x bayar: N={N} tertahan={tertahan} TEMBUS={len(tembus)} aneh={len(aneh)}", flush=True)
    for t in tembus:
        J.gagal(f"tembus_{t[0]:02d}", f"dua-duanya lolos; sisa faktur akhir {t[1]} (500.000 - 300.000 - 300.000)")
    for a in aneh:
        J.gagal(f"aneh_{a[0]:02d}", f"apply={a[1]} bayar={a[2]} sisa={a[3]} (bukan pola tertahan/tembus)")
