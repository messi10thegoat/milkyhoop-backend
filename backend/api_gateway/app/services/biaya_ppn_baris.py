"""PPN Biaya per baris + harga termasuk pajak (V534; flag gelap biaya_ppn_baris_v1; putusan pemilik LANGSUNG 5 Des: "PPN biaya PKP").

SATU kalkulator murni (tanpa DB) untuk buat/ubah/pratinjau/hitung biaya. Per baris:
  tarif efektif = tax_rate x dpp_factor (pecahan eksak num/den, services/tax_factor) / 100
  eksklusif: neto = jumlah,           pajak = ROUND_HALF_UP(neto x tarif efektif)
  inklusif : neto = ROUND_HALF_UP(bruto / (1 + tarif efektif)), pajak = bruto - neto  (selisih pembulatan DI baris itu -> Sigma neto + Sigma pajak = Sigma bruto persis)
Rupiah penuh (putusan pembulatan 4 Nov). Hasil dipakai apa adanya oleh jalur lama: expense_items.amount = NETO, expenses.subtotal = Sigma neto,
expenses.tax_amount = Sigma pajak -> create_expense_journal / posting draf TAK berubah (Dr beban neto + Dr PPN Masukan; non-PKP kapitalisasi).
"""
from decimal import ROUND_HALF_UP, Decimal
from typing import List, Optional, Sequence, Tuple

FLAG = "biaya_ppn_baris_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SATU = Decimal("1")


def hitung_baris(jumlah: Sequence[int], tarif: Sequence, faktor: Sequence[Tuple[int, int]], inklusif: bool) -> List[Tuple[int, int]]:
    """-> [(neto, pajak)] per baris, bilangan bulat rupiah."""
    hasil = []
    for j, r, (num, den) in zip(jumlah, tarif, faktor):
        eff = Decimal(str(r or 0)) * Decimal(num) / Decimal(den) / Decimal(100)
        j = Decimal(int(j))
        if inklusif:
            neto = (j / (SATU + eff)).quantize(SATU, rounding=ROUND_HALF_UP)
            hasil.append((int(neto), int(j - neto)))
        else:
            hasil.append((int(j), int((j * eff).quantize(SATU, rounding=ROUND_HALF_UP))))
    return hasil


def jumlah(hasil: Sequence[Tuple[int, int]]) -> Tuple[int, int]:
    return sum(n for n, _ in hasil), sum(p for _, p in hasil)


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


def dipakai(body) -> bool:
    """Jalur V534 hanya bila permintaan MEMAKAINYA (tanpa itu: jalur lama persis, flag tak dibaca)."""
    return bool(getattr(body, "harga_termasuk_pajak", False)) or any(
        (i.tax_id or i.tax_rate) for i in (body.line_items or []) if body.is_itemized)


async def rencana(conn, tid: str, body) -> dict:
    """-> {body (jumlah baris = NETO), subtotal, pajak, pajak_baris[]}. Mode per baris (ada baris ber-tax_id/tax_rate): tarif = milik baris, selain itu 0. Pajak header hanya dipakai bila TAK ADA baris berpajak.
    Faktor DPP dari kode pajak lewat resolve_dpp_factor (arah input)."""
    from .tax_factor import resolve_dpp_factor
    inklusif = bool(body.harga_termasuk_pajak)
    baris = list(body.line_items) if body.is_itemized and body.line_items else None
    jml = [i.amount for i in baris] if baris else [body.amount or 0]
    tarif, faktor = [], []
    per_baris = any(i.tax_id or i.tax_rate for i in (baris or []))   # satu baris berpajak -> baris lain TANPA pajak (header diabaikan)
    for i in (baris or [None]):
        r = i.tax_rate if per_baris else body.tax_rate
        kode = i.tax_id if per_baris else body.tax_id
        tarif.append(r)
        faktor.append(await resolve_dpp_factor(conn, tid, kode, r, "input"))
    hasil = hitung_baris(jml, tarif, faktor, inklusif)
    sub, pajak = jumlah(hasil)
    if baris:
        baru = [i.model_copy(update={"amount": n}) for i, (n, _) in zip(baris, hasil)]
        body = body.model_copy(update={"line_items": baru, "tax_rate": body.tax_rate})
    else:
        body = body.model_copy(update={"amount": hasil[0][0]})
    return {"body": body, "subtotal": sub, "pajak": pajak, "pajak_baris": [p for _, p in hasil]}


SENTUH = ("amount", "line_items", "tax_rate", "tax_id", "is_itemized", "harga_termasuk_pajak")
SQL_BARIS_PAKAI = "SELECT EXISTS (SELECT 1 FROM expense_items WHERE expense_id = $1 AND tenant_id = $2 AND (tax_id IS NOT NULL OR tax_rate > 0))"
KIRIM_ULANG = "Draf ini memakai PPN per baris / harga termasuk pajak. Kirim ulang jumlah (semua baris) bersama perubahan pajak atau nominal."


async def rencana_ubah(conn, tid: str, expense_id: str, lama, body, data: dict) -> Optional[dict]:
    """Ubah draf. None = jalur lama persis. {"pertahankan": True} = perubahan tak menyentuh uang: pajak tersimpan dipakai (JANGAN hitung ulang dari tarif header).
    Selain itu hasil rencana(): jumlah dikirim ulang oleh pemanggil (yang tersimpan = NETO, tak boleh dihitung ulang sebagai bruto)."""
    patch = bool(data.get("harga_termasuk_pajak")) or any((i.tax_id or i.tax_rate) for i in (body.line_items or []))
    dulu = bool(lama.get("harga_termasuk_pajak")) or (await conn.fetchval(SQL_BARIS_PAKAI, expense_id, tid)) is True
    if not (patch or dulu):
        return None
    if not any(k in data for k in SENTUH):
        return {"pertahankan": True, "pajak": int(lama["tax_amount"] or 0)}
    from fastapi import HTTPException
    if not await aktif(conn, tid):
        raise HTTPException(status_code=422, detail={"code": "PPN_BARIS_BELUM_AKTIF", "message": "PPN per baris / harga termasuk pajak belum diaktifkan untuk usaha ini."})
    eff = lambda k: data[k] if k in data else lama.get(k)
    itemized = True if body.line_items else bool(eff("is_itemized"))
    if (itemized and not body.line_items) or (not itemized and body.amount is None):
        raise HTTPException(status_code=422, detail={"code": "PPN_BARIS_KIRIM_ULANG", "message": KIRIM_ULANG})
    from ..schemas.expenses import CreateExpenseRequest
    gabung = CreateExpenseRequest.model_construct(
        is_itemized=itemized, line_items=body.line_items, amount=body.amount, tax_rate=eff("tax_rate") or 0,
        tax_id=eff("tax_id"), harga_termasuk_pajak=bool(eff("harga_termasuk_pajak")))
    r = await rencana(conn, tid, gabung)
    r["inklusif"] = gabung.harga_termasuk_pajak
    r["baris_pajak"] = [(i.tax_id, i.tax_rate or 0, p) for i, p in zip(body.line_items, r["pajak_baris"])] if itemized else []
    return r
