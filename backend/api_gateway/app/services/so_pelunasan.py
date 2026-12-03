"""Pratinjau "Terima pelunasan" dari Pesanan Penjualan (28 Sep 2026, MASTER/WORKSPACE, halaman CW).

POST /api/sales-orders/{id}/receive-payment/preview. NOL tulisan: seluruhnya di transaksi yang SELALU
di-ROLLBACK. Dua lapis:
  1. RENCANA (di sini): faktur TERBIT milik SO, sisa per faktur dari compute_ar_outstanding (Law 1/16/29,
     journal-derived; SAMA dengan yang dipakai validator create), alokasi TERTUA-DULU (services/alokasi_tertua),
     rekening bawaan, tanggal bawaan. SEMUA penghalang rencana dikumpulkan (tidak berhenti di yang pertama).
  2. TULIS-SUNGGUHAN-LALU-ROLLBACK: bila rencana bersih, `payload` (badan PERSIS untuk POST /api/receive-payments)
     dijalankan lewat receive_payments.buat_penerimaan -- inti yang SAMA dengan rute create -- di savepoint,
     lalu hasilnya dibaca (sisa sesudah dari compute_ar_outstanding, nomor, metode, uang muka kelebihan).
     Penolakan inti -> blok RP_REJECTED berisi pesan inti apa adanya (inti berhenti di galat pertama).
Tulis = FE mengirim `payload` ke POST /api/receive-payments (+ X-Idempotency-Key); tak ada jalur tulis baru.

ATURAN yang diikuti (bukan dibuat di sini):
  * Kelebihan bayar (amount > total sisa) = BUKAN penghalang: jalur create membukukan sisanya ke Uang Muka
    Pelanggan (Cr CUSTOMER_DEPOSIT_LIABILITY) dan membuat uang muka OVP otomatis (tak tertaut SO) -> `notes`.
  * Uang muka milik SO yang belum terpakai TIDAK dipotong di sini (penerimaan kas tak menerapkan uang muka;
    penerapan = alur uang muka) -> `deposits_unapplied` + catatan info.
"""
from datetime import date
from decimal import Decimal
from typing import List, Literal, Optional
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from ..schemas.receive_payments import GiroPenerimaanInput
from . import alokasi_tertua as AT
from . import teks_galat as tg

_NOL = Decimal("0")


class SOReceivePaymentPreviewRequest(BaseModel):
    payment_date: Optional[date] = None           # kosong -> tanggal bisnis tenant
    bank_account_id: Optional[str] = None         # bank_accounts.id ATAU CoA id; kosong -> bawaan server
    amount: Optional[Decimal] = None              # kosong -> lunasi seluruh sisa faktur terpilih
    invoice_ids: Optional[List[str]] = None       # kosong -> semua faktur TERBIT milik SO
    reference_number: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None


def _f(v):
    return float(v) if v is not None else None


def _rp(x) -> str:
    return tg.rp(x)  # Rupiah baku (services/teks_galat)


async def _rekening(conn, tenant_id: str, diminta: Optional[str], so) -> tuple:
    """(rekening|None, sumber, blok|None). Diminta: bank_accounts.id atau CoA id (inti menerima keduanya).
    Bawaan: rekening yang TERTULIS di SO (nomor rekening sama) -> is_default tunggal -> satu-satunya aktif."""
    kol = """SELECT ba.id, ba.coa_id, ba.account_name, ba.bank_name, ba.account_number, ba.account_type, ba.is_active
             FROM bank_accounts ba WHERE ba.tenant_id = $1"""
    if diminta:
        try:
            u = UUID(str(diminta))
        except (ValueError, TypeError):
            return None, "body", {"code": "RP_ACCOUNT_INVALID", "message": "Rekening penerimaan tidak dikenal."}
        r = await conn.fetchrow(kol + " AND (ba.id = $2 OR ba.coa_id = $2) ORDER BY (ba.id = $2) DESC LIMIT 1", tenant_id, u)
        if r:
            if not r["is_active"]:
                return None, "body", {"code": "RP_ACCOUNT_INACTIVE", "message": f"Rekening {r['account_name']} tidak aktif."}
            return {"id": str(r["id"]), "label": r["account_name"], "type": r["account_type"]}, "body", None
        coa = await conn.fetchrow(
            "SELECT id, name, account_type FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", u, tenant_id)
        if coa:  # akun Kas tanpa baris bank_accounts: inti yang memutuskan (wajib ASSET)
            return {"id": str(coa["id"]), "label": coa["name"], "type": "coa"}, "body", None
        return None, "body", {"code": "RP_ACCOUNT_INVALID", "message": "Rekening penerimaan tidak dikenal."}
    aktif = await conn.fetch(kol + " AND ba.is_active ORDER BY ba.account_name", tenant_id)
    no_so = "".join(ch for ch in str(so.get("payment_account_number") or "") if ch.isdigit())
    if no_so:
        cocok = [r for r in aktif if "".join(ch for ch in str(r["account_number"] or "") if ch.isdigit()) == no_so]
        if len(cocok) == 1:
            r = cocok[0]
            return {"id": str(r["id"]), "label": r["account_name"], "type": r["account_type"]}, "so", None
    for sumber, calon in (("default", [r for r in aktif if r.get("is_default")]), ("tunggal", aktif)):
        if len(calon) == 1:
            r = calon[0]
            return {"id": str(r["id"]), "label": r["account_name"], "type": r["account_type"]}, sumber, None
    return None, None, {"code": "RP_ACCOUNT_REQUIRED", "message": "Pilih rekening penerimaan."}


async def rencana_pelunasan_so(conn, ctx: dict, so_id: UUID, body: SOReceivePaymentPreviewRequest) -> dict:
    """Lapis 1: rencana + SEMUA penghalang rencana. Nol tulisan."""
    tid = ctx["tenant_id"]
    so = await conn.fetchrow(
        """SELECT id, order_number, status, customer_id, customer_name, payment_account_number
           FROM sales_orders WHERE id = $1 AND tenant_id = $2""",
        so_id, tid,
    )
    if not so:
        raise HTTPException(status_code=404, detail="Pesanan penjualan tidak ditemukan.")
    so = dict(so)
    blocks, notes = [], []

    semua = await conn.fetch(
        """SELECT id, invoice_number, invoice_date, due_date, status FROM sales_invoices
           WHERE tenant_id = $1 AND sales_order_id = $2 AND status <> 'void'
           ORDER BY invoice_date, invoice_number, id""",
        tid, so_id,
    )
    draf = [r["invoice_number"] for r in semua if r["status"] == "draft"]
    terbit = sorted((r for r in semua if r["status"] != "draft"),
                    key=lambda r: AT.kunci_tertua(r["due_date"], r["invoice_date"], r["invoice_number"], r["id"]))
    if draf:
        notes.append({"code": "RP_DRAFT_INVOICES",
                      "message": f"Faktur draf {', '.join(draf)} belum terbit — tidak ikut dilunasi."})
    if body.invoice_ids:
        ada = {str(r["id"]) for r in terbit}
        luar = [i for i in body.invoice_ids if str(i).lower() not in ada]
        if luar:
            blocks.append({"code": "RP_INVOICE_NOT_IN_SO",
                           "message": f"{len(luar)} faktur yang dipilih bukan faktur terbit pesanan {so['order_number']}.",
                           "invoice_ids": luar})
        pilih = {str(i).lower() for i in body.invoice_ids}
        terbit = [r for r in terbit if str(r["id"]) in pilih]

    sisa = {}
    if terbit:
        for r in await conn.fetch(
            """SELECT invoice_id, SUM(outstanding) AS outstanding FROM compute_ar_outstanding($1)
               WHERE invoice_id = ANY($2::uuid[]) GROUP BY invoice_id""",
            tid, [r["id"] for r in terbit],
        ):
            sisa[str(r["invoice_id"])] = Decimal(str(r["outstanding"] or 0))
    faktur = [{"invoice_id": r["id"], "invoice_number": r["invoice_number"], "invoice_date": r["invoice_date"],
               "due_date": r["due_date"], "status": r["status"],
               "remaining": max(sisa.get(str(r["id"]), _NOL), _NOL)} for r in terbit]
    total_sisa = sum((f["remaining"] for f in faktur), _NOL)
    if not faktur and not body.invoice_ids:
        blocks.append({"code": "RP_NO_OPEN_INVOICES",
                       "message": f"Pesanan {so['order_number']} belum punya faktur terbit untuk dilunasi."})
    elif faktur and total_sisa <= 0:
        blocks.append({"code": "RP_NOTHING_DUE", "message": "Semua faktur pesanan ini sudah lunas."})

    jumlah = body.amount if body.amount is not None else total_sisa
    if body.amount is not None and body.amount <= 0:
        blocks.append({"code": "RP_AMOUNT_INVALID", "message": "Jumlah diterima harus lebih dari 0."})
    applied = AT.selesaikan([{"remaining": f["remaining"], "manual": None} for f in faktur], jumlah if jumlah > 0 else _NOL)
    for f, a in zip(faktur, applied):
        f["applied"] = a
        f["remaining_after"] = f["remaining"] - a
    total_applied = sum(applied, _NOL)
    kelebihan = max(jumlah - total_applied, _NOL) if total_sisa > 0 else _NOL
    if kelebihan > 0:
        notes.append(AT.catatan_lebih_pelanggan(kelebihan))

    if not so["customer_id"]:
        blocks.append({"code": "RP_CUSTOMER_MISSING", "message": "Pesanan tidak tertaut ke pelanggan."})

    rekening, sumber_rek, blok_rek = await _rekening(conn, tid, body.bank_account_id, so)
    if blok_rek:
        blocks.append(blok_rek)

    from ..utils.tanggal_tenant import tanggal_dokumen
    from ..routers.receive_payments import check_period_is_open
    tgl = body.payment_date or await tanggal_dokumen(conn, tid)
    try:
        await check_period_is_open(conn, tid, tgl)
    except HTTPException as e:
        blocks.append({"code": "RP_PERIOD_CLOSED", "message": str(e.detail)})

    from ..routers.customer_deposits import compute_deposit_remaining, linked_so_deposits
    dp = []
    for d in await linked_so_deposits(conn, tid, so["id"]):
        rem = await compute_deposit_remaining(conn, tid, d["id"])
        if rem > 0:
            dp.append({"deposit_id": str(d["id"]), "deposit_number": d["deposit_number"], "remaining": rem})
    if dp:
        from .deposit_jenis import frasa_daftar, label_deposit_banyak  # PELUNASAN-TEKS
        _lb = await label_deposit_banyak(conn, tid, [UUID(x["deposit_id"]) for x in dp])
        notes.append({"code": "RP_DEPOSIT_AVAILABLE",
                      "message": frasa_daftar([f"{_lb.get(UUID(x['deposit_id']), 'Uang muka')} {x['deposit_number']} (sisa {_rp(x['remaining'])})"
                                               for x in dp])
                                 + " belum dipotong dari faktur — penerimaan ini tidak memakainya."})

    payload = None
    if not blocks:
        payload = {
            "customer_id": str(so["customer_id"]),
            "payment_date": tgl.isoformat(),
            "bank_account_id": rekening["id"],
            "total_amount": str(jumlah),
            "allocations": [{"invoice_id": str(f["invoice_id"]), "amount_applied": str(f["applied"])}
                            for f in faktur if f["applied"] > 0],
            "reference_number": body.reference_number,
            "notes": body.notes,
            "save_as_draft": False,
        }
    return {"so": so, "blocks": blocks, "notes": notes, "invoices": faktur, "total_remaining": total_sisa,
            "total_applied": total_applied, "amount": jumlah, "overpayment": kelebihan, "bank_account": rekening,
            "bank_account_source": sumber_rek, "payment_date": tgl, "deposits_unapplied": dp, "payload": payload}


async def _jalankan_inti(conn, ctx: dict, r: dict):
    """Lapis 2 bersama (SO dan faktur) -- U-P4b-1 (2 Nov 2026, disetujui MASTER): BACA SAJA. Dulu payload dijalankan lewat
    buat_penerimaan ASLI di savepoint (+ advisory RECEIVE_PAYMENT_CREATE, FOR UPDATE, kunci baris penghitung nomor) lalu
    di-rollback; kini penentu YANG SAMA tanpa kunci/tulis (receive_payments.rencana_penerimaan_ro: pemeriksaan buat_penerimaan
    + baris jurnal _post_payment). Penolakan pemeriksaan -> blok RP_REJECTED (kalimat inti apa adanya, galat pertama -- sama).
    Mengubah r di tempat; kembalikan hasil atau None. Nomor = PERKIRAAN (penghitung tabel dibaca, tak dinaikkan)."""
    from ..routers.receive_payments import rencana_penerimaan_ro
    from ..schemas.receive_payments import CreateReceivePaymentRequest

    hasil = None
    if r["payload"] is not None:
        rr = await rencana_penerimaan_ro(conn, ctx, CreateReceivePaymentRequest(**r["payload"]))
        if rr["blocks"]:
            b = rr["blocks"][0]
            r["blocks"].append({"code": b.get("code") or "RP_REJECTED", "message": b["message"]})  # kode GIRO_* diteruskan
            r["payload"] = None
            return None
        sesudah = {x["invoice_id"]: Decimal(str(x["remaining_after"])) for x in rr["invoices"]}
        for f in r["invoices"]:
            f["remaining_after"] = sesudah.get(str(f["invoice_id"]), f["remaining"])  # tak dialokasi = tak berubah
        hasil = {"payment_number": rr["payment_number"], "payment_method": rr["payment_method"],
                 "overpayment_deposit_number": rr["overpayment_deposit_number"],
                 # U-P4c (2 Nov 2026): jurnal + cermin bank dari penentu YANG SAMA (rencana_penerimaan_ro), bukan hitungan kedua
                 "journals": rr["journals"], "bank_transactions": rr["bank_transactions"]}
    return hasil


def _jurnal_bank(hasil) -> dict:
    """U-P4c (aditif, pola /receive-payments/preview): journals[{journal_number: null, lines}] + bank_transactions[]; [] bila diblok."""
    return {"journals": hasil["journals"] if hasil else [], "bank_transactions": hasil["bank_transactions"] if hasil else []}


async def pratinjau_pelunasan_so(conn, ctx: dict, so_id: UUID, body: SOReceivePaymentPreviewRequest) -> dict:
    """Lapis 1 + lapis 2 di transaksi PEMANGGIL (pemanggil WAJIB me-ROLLBACK)."""
    r = await rencana_pelunasan_so(conn, ctx, so_id, body)
    hasil = await _jalankan_inti(conn, ctx, r)
    so = r["so"]
    return {
        "order_number": so["order_number"],
        "can_save": not r["blocks"],
        "blocks": r["blocks"],
        "notes": r["notes"],
        "invoices": [{"invoice_id": str(f["invoice_id"]), "invoice_number": f["invoice_number"],
                      "invoice_date": f["invoice_date"].isoformat() if f["invoice_date"] else None,
                      "due_date": f["due_date"].isoformat() if f["due_date"] else None,
                      "status": f["status"], "remaining": _f(f["remaining"]), "applied": _f(f["applied"]),
                      "remaining_after": _f(f["remaining_after"])} for f in r["invoices"]],
        "total_remaining": _f(r["total_remaining"]),
        "total_applied": _f(r["total_applied"]),
        "total_remaining_after": _f(sum((f["remaining_after"] for f in r["invoices"]), _NOL)),
        "amount": _f(r["amount"]),
        "overpayment": _f(r["overpayment"]),
        "overpayment_deposit_number": hasil["overpayment_deposit_number"] if hasil else None,
        "bank_account": ({**r["bank_account"], "source": r["bank_account_source"]} if r["bank_account"] else None),
        "payment_method": hasil["payment_method"] if hasil else None,
        "payment_date": r["payment_date"].isoformat(),
        "payment_number_preview": hasil["payment_number"] if hasil else None,
        "payment_number_estimated": True,  # U-P4b-1: perkiraan dari penghitung (pratinjau baca saja)
        "deposits_unapplied": [{"deposit_id": x["deposit_id"], "deposit_number": x["deposit_number"],
                                "remaining": _f(x["remaining"])} for x in r["deposits_unapplied"]],
        "payload": r["payload"],
        **_jurnal_bank(hasil),
    }


# =====================================================================================================================
# Faktur tunggal (F2 a, 30 Sep 2026): POST /api/sales-invoices/{id}/receive-payment/preview -- rencana yang SAMA
# (sisa compute_ar_outstanding, rekening _rekening, periode, kelebihan = uang muka) untuk SATU faktur, lapis 2 =
# _jalankan_inti (buat_penerimaan di savepoint). Tulis = POST /api/receive-payments dengan `payload`.
# =====================================================================================================================


class SIReceivePaymentPreviewRequest(BaseModel):
    payment_date: Optional[date] = None           # kosong -> tanggal bisnis tenant
    bank_account_id: Optional[str] = None         # bank_accounts.id ATAU CoA id; kosong -> bawaan server
    amount: Optional[Decimal] = None              # kosong -> lunasi sisa faktur (+ faktur kolam: bayar semua)
    # U-B (4 Nov 2026): faktur LAIN pelanggan yang sama ikut dilunasi tertua-dulu (services/alokasi_tertua); kosong = faktur ini saja
    invoice_ids: Optional[List[str]] = None
    reference_number: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    # B1a pratinjau (BE-BUTUH MILKYBOOK 3 Des): giro -> akun Giro Diterima diselesaikan SERVER, rekening tak dipakai
    payment_method: Optional[Literal["giro"]] = None
    giro: Optional[GiroPenerimaanInput] = None

    @model_validator(mode="after")
    def _giro_berpasangan(self):
        if (self.payment_method == "giro") != (self.giro is not None):
            raise ValueError("payment_method 'giro' dan data giro wajib berpasangan.")
        return self


async def _kolam_pelanggan(conn, tid: str, inv: dict, ids: list, blocks: list, notes: list) -> list:
    """Faktur kolam milik pelanggan YANG SAMA (selain faktur ini, dedup). Pelanggan lain / tak ada -> blok; tanpa sisa -> catatan."""
    kecil, sah = [], []
    for i in ids:
        k = str(i).strip().lower()
        if k and k != str(inv["id"]) and k not in kecil:
            kecil.append(k)
    for k in kecil:
        try:
            sah.append(UUID(k))
        except ValueError:
            pass
    rows = {str(r["id"]): r for r in await conn.fetch(
        """SELECT id, invoice_number, invoice_date, due_date, status, customer_id FROM sales_invoices
           WHERE tenant_id = $1 AND id = ANY($2::uuid[])""", tid, sah)}
    sisa = {str(r["invoice_id"]): Decimal(str(r["s"] or 0)) for r in await conn.fetch(
        """SELECT invoice_id, SUM(outstanding) s FROM compute_ar_outstanding($1) WHERE invoice_id = ANY($2::uuid[])
           GROUP BY invoice_id""", tid, sah)} if sah else {}
    out, nol = [], []
    for k in kecil:
        r = rows.get(k)
        if not r:
            blocks.append({"code": "RP_INVOICE_NOT_FOUND", "message": "Faktur yang dialokasikan tidak ditemukan."})
            continue
        if str(r["customer_id"]) != str(inv["customer_id"]):
            blocks.append({"code": "RP_INVOICE_OTHER_CUSTOMER", "message": f"Faktur {r['invoice_number']} milik pelanggan lain."})
            continue
        s = max(sisa.get(k, _NOL), _NOL) if r["status"] not in ("draft", "void") else _NOL
        if s <= 0:
            nol.append(r["invoice_number"])
        out.append({"invoice_id": r["id"], "invoice_number": r["invoice_number"], "invoice_date": r["invoice_date"],
                    "due_date": r["due_date"], "status": r["status"], "remaining": s})
    if nol:
        notes.append({"code": "RP_TANPA_SISA", "message": f"Faktur {', '.join(nol)} tanpa sisa tagihan — tidak ikut dibayar."})
    return out


async def rencana_pelunasan_faktur(conn, ctx: dict, invoice_id: UUID, body: SIReceivePaymentPreviewRequest) -> dict:
    """Lapis 1 untuk satu faktur: SEMUA penghalang, nol tulisan."""
    tid = ctx["tenant_id"]
    inv = await conn.fetchrow(
        """SELECT id, invoice_number, invoice_date, due_date, status, customer_id, customer_name, sales_order_id,
                  payment_account_number
           FROM sales_invoices WHERE id = $1 AND tenant_id = $2""",
        invoice_id, tid,
    )
    if not inv:
        raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
    inv = dict(inv)
    blocks, notes = [], []
    if inv["status"] == "draft":
        blocks.append({"code": "RP_INVOICE_DRAFT", "message": f"Faktur {inv['invoice_number']} masih draf — terbitkan dulu."})
    elif inv["status"] == "void":
        blocks.append({"code": "RP_INVOICE_VOID", "message": f"Faktur {inv['invoice_number']} sudah dibatalkan."})
    sisa = _NOL
    if inv["status"] not in ("draft", "void"):
        sisa = Decimal(str(await conn.fetchval(
            "SELECT COALESCE(SUM(outstanding), 0) FROM compute_ar_outstanding($1) WHERE invoice_id = $2",
            tid, invoice_id) or 0))
        sisa = max(sisa, _NOL)
        if sisa <= 0:
            blocks.append({"code": "RP_NOTHING_DUE", "message": f"Faktur {inv['invoice_number']} sudah lunas."})
    faktur = [{"invoice_id": inv["id"], "invoice_number": inv["invoice_number"], "invoice_date": inv["invoice_date"],
               "due_date": inv["due_date"], "status": inv["status"], "remaining": sisa}]
    if body.invoice_ids:  # U-B: kolam pelanggan sama, urut tertua-dulu (faktur ini ikut diurutkan)
        faktur = sorted(faktur + await _kolam_pelanggan(conn, tid, inv, body.invoice_ids, blocks, notes),
                        key=lambda f: AT.kunci_tertua(f["due_date"], f["invoice_date"], f["invoice_number"], f["invoice_id"]))
    total_sisa = sum((f["remaining"] for f in faktur), _NOL)

    jumlah = body.amount if body.amount is not None else total_sisa
    if body.amount is not None and body.amount <= 0:
        blocks.append({"code": "RP_AMOUNT_INVALID", "message": "Jumlah diterima harus lebih dari 0."})
    applied = AT.selesaikan([{"remaining": f["remaining"], "manual": None} for f in faktur], jumlah if jumlah > 0 else _NOL)
    for f, x in zip(faktur, applied):
        f["applied"] = x
        f["remaining_after"] = f["remaining"] - x
    a = sum(applied, _NOL)
    kelebihan = max(jumlah - a, _NOL) if total_sisa > 0 else _NOL
    if kelebihan > 0:
        notes.append(AT.catatan_lebih_pelanggan(kelebihan))
    if not inv["customer_id"]:
        blocks.append({"code": "RP_CUSTOMER_MISSING", "message": "Faktur tidak tertaut ke pelanggan."})

    giro = body.payment_method == "giro"
    rekening, sumber_rek, blok_rek = (None, None, None) if giro else await _rekening(conn, tid, body.bank_account_id, inv)
    if blok_rek:
        blocks.append(blok_rek)

    from ..utils.tanggal_tenant import tanggal_dokumen
    from ..routers.receive_payments import check_period_is_open
    tgl = body.payment_date or await tanggal_dokumen(conn, tid)
    try:
        await check_period_is_open(conn, tid, tgl)
    except HTTPException as e:
        blocks.append({"code": "RP_PERIOD_CLOSED", "message": str(e.detail)})

    dp = []
    if inv["sales_order_id"]:
        from ..routers.customer_deposits import compute_deposit_remaining, linked_so_deposits
        for d in await linked_so_deposits(conn, tid, inv["sales_order_id"]):
            rem = await compute_deposit_remaining(conn, tid, d["id"])
            if rem > 0:
                dp.append({"deposit_id": str(d["id"]), "deposit_number": d["deposit_number"], "remaining": rem})
    if dp:
        from .deposit_jenis import frasa_daftar, label_deposit_banyak  # PELUNASAN-TEKS
        _lb = await label_deposit_banyak(conn, tid, [UUID(x["deposit_id"]) for x in dp])
        notes.append({"code": "RP_DEPOSIT_AVAILABLE",
                      "message": frasa_daftar([f"{_lb.get(UUID(x['deposit_id']), 'Uang muka')} {x['deposit_number']} (sisa {_rp(x['remaining'])})"
                                               for x in dp])
                                 + " belum dipotong dari faktur — penerimaan ini tidak memakainya."})

    payload = None
    if not blocks:
        payload = {
            "customer_id": str(inv["customer_id"]),
            "payment_date": tgl.isoformat(),
            "bank_account_id": "" if giro else rekening["id"],
            "total_amount": str(jumlah),
            "allocations": [{"invoice_id": str(f["invoice_id"]), "amount_applied": str(f["applied"])} for f in faktur if f["applied"] > 0],
            "reference_number": body.reference_number,
            "notes": body.notes,
            "save_as_draft": False,
        }
        if giro:  # gema persis untuk POST /api/receive-payments (giro diperiksa inti: periksa_giro tulis=False)
            payload["payment_method"] = "giro"
            payload["giro"] = body.giro.model_dump(mode="json")
    return {"doc": inv, "blocks": blocks, "notes": notes, "invoices": faktur, "total_remaining": total_sisa,
            "total_applied": a, "amount": jumlah, "overpayment": kelebihan, "bank_account": rekening,
            "bank_account_source": sumber_rek, "payment_date": tgl, "deposits_unapplied": dp, "payload": payload}


async def pratinjau_pelunasan_faktur(conn, ctx: dict, invoice_id: UUID, body: SIReceivePaymentPreviewRequest) -> dict:
    """Lapis 1 + lapis 2 di transaksi PEMANGGIL (pemanggil WAJIB me-ROLLBACK). Bentuk = pratinjau SO, dengan
    invoice_number + customer menggantikan order_number."""
    r = await rencana_pelunasan_faktur(conn, ctx, invoice_id, body)
    hasil = await _jalankan_inti(conn, ctx, r)
    inv = r["doc"]
    return {
        "invoice_id": str(inv["id"]),
        "invoice_number": inv["invoice_number"],
        "customer": {"id": str(inv["customer_id"]) if inv["customer_id"] else None, "name": inv["customer_name"]},
        "can_save": not r["blocks"],
        "blocks": r["blocks"],
        "notes": r["notes"],
        "invoices": [{"invoice_id": str(f["invoice_id"]), "invoice_number": f["invoice_number"],
                      "invoice_date": f["invoice_date"].isoformat() if f["invoice_date"] else None,
                      "due_date": f["due_date"].isoformat() if f["due_date"] else None,
                      "status": f["status"], "remaining": _f(f["remaining"]), "applied": _f(f["applied"]),
                      "remaining_after": _f(f["remaining_after"])} for f in r["invoices"]],
        "total_remaining": _f(r["total_remaining"]),
        "total_applied": _f(r["total_applied"]),
        "total_remaining_after": _f(sum((f["remaining_after"] for f in r["invoices"]), _NOL)),
        "amount": _f(r["amount"]),
        "overpayment": _f(r["overpayment"]),
        "overpayment_deposit_number": hasil["overpayment_deposit_number"] if hasil else None,
        "bank_account": ({**r["bank_account"], "source": r["bank_account_source"]} if r["bank_account"] else None),
        "payment_method": hasil["payment_method"] if hasil else None,
        "payment_date": r["payment_date"].isoformat(),
        "payment_number_preview": hasil["payment_number"] if hasil else None,
        "payment_number_estimated": True,  # U-P4b-1: perkiraan dari penghitung (pratinjau baca saja)
        "deposits_unapplied": [{"deposit_id": x["deposit_id"], "deposit_number": x["deposit_number"],
                                "remaining": _f(x["remaining"])} for x in r["deposits_unapplied"]],
        "payload": r["payload"],
        **_jurnal_bank(hasil),
    }
