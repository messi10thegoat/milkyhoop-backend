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
    """-> {body (jumlah baris = NETO), subtotal, pajak, pajak_baris[]}. Tarif baris = tax_rate baris bila ada (tax_id/tax_rate), selain itu tax_rate header;
    faktor DPP dari kode pajak (tax_id baris, selain itu tax_id header) lewat resolve_dpp_factor (arah input). Header + baris bertarif ganda tak ditolak: baris menang."""
    from .tax_factor import resolve_dpp_factor
    inklusif = bool(body.harga_termasuk_pajak)
    baris = list(body.line_items) if body.is_itemized and body.line_items else None
    jml = [i.amount for i in baris] if baris else [body.amount or 0]
    tarif, faktor = [], []
    for i in (baris or [None]):
        pakai_baris = i is not None and (i.tax_id or i.tax_rate)
        r = i.tax_rate if pakai_baris else body.tax_rate
        kode = i.tax_id if pakai_baris else body.tax_id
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
