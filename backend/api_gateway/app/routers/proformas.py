"""
Proformas (Faktur Proforma / Tagihan Uang Muka) Router — T200.

Proforma = dokumen PENAGIH UANG MUKA yang merujuk sebuah Sales Order.

MUTLAK NON-POSTING. Berkas ini TIDAK PERNAH menyentuh journal_entries /
journal_lines. Uang tetap masuk lewat customer_deposits (yang menjurnal).

Dua aturan yang menopang kebenarannya:
  1. WHERE tenant_id = $1 di SETIAP query. Gateway konek dengan peran BYPASSRLS,
     jadi RLS TIDAK melindungi jalur ini — klausa inilah penjaga sebenarnya.
  2. TERBAYAR = TURUNAN. Tidak ada kolom terbayar yang disimpan. Angka dihitung
     dari customer_deposits.proforma_id. Atribusi TIDAK PERNAH memakai tanggal
     (tanggal pecah pada cicilan / dua proforma di hari yang sama).
"""

import logging
import uuid as uuid_module
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from typing import Literal, Optional

import asyncpg
from fastapi import APIRouter, HTTPException, Query, Request

from ..utils.tanggal_tenant import tanggal_dokumen
from ..services import nomor_dokumen as NOMOR
from ..services import faktur_cetak as _fc_snap
from ..services import teks_galat as tg
from ..services.proforma_terbayar import bayar_proforma, terbayar_proforma
from ..services.proforma_atribusi import muat_atribusi
from ..services import proforma_aksi as _pa
from ..services.so_riwayat import catat_riwayat
from ..services.default_dokumen import nominal_dari_persen
from ..utils.idempotency import ambil_replay_klien, hash_payload, kunci_idempotensi_klien, simpan_replay_klien
from fastapi.responses import StreamingResponse
from fastapi import Response as _Response
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()
so_router = APIRouter()  # dipasang di /api/sales-orders

# Status SO yang boleh ditagih lewat proforma: 'confirmed' ke atas.
SO_BILLABLE_STATUSES = (
    "confirmed",
    "partial_shipped",
    "shipped",
    "partial_invoiced",
    "invoiced",
    "completed",
)

VALID_PURPOSES = ("DP", "TERMIN", "PELUNASAN")


def _normalisasi_purpose(nilai):
    """Rapikan `purpose` sebelum dicocokkan ke VALID_PURPOSES.

    Enumnya HURUF BESAR, dan sebelum ini dicocokkan mentah-mentah: `"dp"`,
    `"Dp"`, atau `" DP "` sama-sama ditolak 400 padahal maksud penggunanya
    tidak ambigu sedikit pun. Yang ditolak seharusnya nilai yang MEMANG di luar
    daftar (mis. "lunas"), bukan selisih kapitalisasi atau spasi tempel dari
    form.

    Ini PENGERASAN, BUKAN PELEBARAN: himpunan nilai yang diterima tetap tiga.
    Nilai yang dikembalikan inilah yang disimpan, sehingga kolomnya tetap
    kanonik huruf besar dan pembaca hilir tak perlu ikut menormalisasi.

    None diteruskan apa adanya — pada PATCH ia berarti "jangan ubah".
    """
    if nilai is None:
        return None
    return str(nilai).strip().upper()


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    """Extract user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Perlu masuk (login).")

    user = request.state.user
    tenant_id = user.get("tenant_id")
    user_id = user.get("user_id") or user.get("id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Konteks pengguna tidak sah.")

    return {
        "tenant_id": tenant_id,
        "user_id": uuid_module.UUID(user_id) if user_id else None,
    }


_NAMA_404 = {"Customer": "Pelanggan", "Sales Order": "Pesanan penjualan"}


def _uuid_or_404(value: str, what: str = "Proforma") -> uuid_module.UUID:
    try:
        return uuid_module.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail=f"{_NAMA_404.get(what, what)} tidak ditemukan.")


def _f(value) -> Optional[float]:
    """Decimal -> float. Aturan repo: RESPONS pakai float, JANGAN Decimal
    (pydantic v2 menyerialkan Decimal sebagai STRING -> merusak matematika FE)."""
    if value is None:
        return None
    return float(value)


# ============================================================================
# SCHEMAS
# ============================================================================


class CreateProformaRequest(BaseModel):
    sales_order_id: str
    purpose: str = "DP"
    percent_of_order: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    proforma_date: Optional[date] = None
    due_date: Optional[date] = None
    terms: Optional[str] = None
    notes: Optional[str] = None
    currency: Optional[str] = "IDR"
    payment_bank_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_account_holder: Optional[str] = None


class UpdateProformaRequest(BaseModel):
    purpose: Optional[str] = None
    percent_of_order: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    proforma_date: Optional[date] = None
    due_date: Optional[date] = None
    terms: Optional[str] = None
    notes: Optional[str] = None
    payment_bank_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_account_holder: Optional[str] = None


# medan proforma yang bisa diubah PATCH (urutan = urutan kolom di UPDATE) -> riwayat PROFORMA_UPDATED
MEDAN_UBAH_PROFORMA = ("purpose", "percent_of_order", "amount", "proforma_date", "due_date", "terms", "notes",
                       "payment_bank_name", "payment_account_number", "payment_account_holder")


def _js_pf(v):
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


class CancelProformaRequest(BaseModel):
    reason: str = Field(..., min_length=1)


# ============================================================================
# HELPERS (pagar)
# ============================================================================


async def compute_paid_amount(conn, tenant_id: str, proforma_id) -> float:
    """TERBAYAR = TURUNAN. Dihitung dari customer_deposits yang MENUNJUK proforma
    ini lewat proforma_id. BUKAN dari kolom tersimpan, BUKAN dari tanggal."""
    row = await conn.fetchrow(
        """
        SELECT COALESCE(SUM(amount), 0) AS paid, COUNT(*) AS n
        FROM customer_deposits
        WHERE proforma_id = $1 AND tenant_id = $2 AND status <> 'void'
        """,
        proforma_id,
        tenant_id,
    )
    return float(row["paid"] or 0)


async def terbayar_satu(conn, tenant_id: str, row) -> tuple:
    """(paid float, paid_breakdown) untuk TAMPILAN — turunan dari SO (services/proforma_terbayar).
    Pagar batal TIDAK memakai ini (tetap compute_paid_amount = uang muka eksplisit)."""
    tb = await terbayar_proforma(conn, tenant_id, [row["sales_order_id"]])
    t = tb.get(row["id"])
    return (float(t["paid"]), t["paid_breakdown"]) if t else (0.0, None)


async def issued_total_for_order(
    conn, tenant_id: str, sales_order_id, exclude_id=None
) -> float:
    """Jumlah amount proforma berstatus 'issued' SAJA untuk satu SO.
    'draft', 'cancelled', dan 'expired' DIKECUALIKAN — kalau 'expired' ikut
    dihitung, SO terkunci dari penagihan ulang."""
    row = await conn.fetchrow(
        """
        SELECT COALESCE(SUM(amount), 0) AS total
        FROM proformas
        WHERE tenant_id = $1
          AND sales_order_id = $2
          AND status = 'issued'
          AND ($3::uuid IS NULL OR id <> $3::uuid)
        """,
        tenant_id,
        sales_order_id,
        exclude_id,
    )
    return float(row["total"] or 0)


async def deposit_totals_for_order(conn, tenant_id: str, sales_order_id) -> dict:
    """DITERIMA = TURUNAN JURNAL, neto refund (KONTRAK-dp-neto-20261016; satu sumber services/uang_muka_pesanan).

    received_total    = uang muka SO ini (langsung atau lewat proforma) yang BUKAN void/draf: diterima − dikembalikan.
    unbilled_received = bagian dari itu yang TIDAK menunjuk proforma mana pun (uang belum diatribusikan; ditampilkan).
    Draf bukan uang diterima (dulu ikut, dan refund dulu tak mengurangi). 'applied' tetap dihitung: uangnya diterima.
    """
    from ..services.uang_muka_pesanan import uang_muka_pesanan
    u = (await uang_muka_pesanan(conn, tenant_id, [sales_order_id]))[sales_order_id]
    return {
        "received_total": float(u["neto"]),
        "unbilled_received": float(u["neto_tanpa_proforma"]),
    }


def sisa_bisa_ditagih(order_total: float, issued_total: float, tak_tertagih: float) -> float:
    """SATU rumus sisa yang boleh ditagih (MASTER 28 Sep 2026, celah 2):
        max(0, order_total - issued_total - uang_muka_di_luar_tagihan)
    uang_muka_di_luar_tagihan = services.proforma_atribusi (tautan menang; tanpa tautan -> pencocokan nominal ke proforma
    issued yang terbuka; sisanya di luar tagihan). Uang muka yang MEMBAYAR proforma tak dikurangkan dua kali; uang muka
    TANPA tagihan mengurangi plafon (dulu tidak -> PELUNASAN bisa menagih penuh = tagihan ganda)."""
    return round(max(0.0, float(order_total) - float(issued_total) - float(tak_tertagih)), 2)


async def rincian_tagih(conn, tenant_id: str, sales_order_id, order_total: float, exclude_id=None) -> dict:
    """Rincian plafon tagihan SO -- dipakai pagar (buat/ubah/terbit) DAN GET /sales-orders/{id}/proformas."""
    issued = await issued_total_for_order(conn, tenant_id, sales_order_id, exclude_id=exclude_id)
    a = (await muat_atribusi(conn, tenant_id, [sales_order_id], exclude_proforma_id=exclude_id))[sales_order_id]
    return {
        "order_total": round(float(order_total), 2),
        "issued_total": round(issued, 2),
        "received_total": round(float(a["diterima"]), 2),
        "received_not_billed": round(float(a["tak_tertagih"]), 2),
        "billable_remaining": sisa_bisa_ditagih(order_total, issued, a["tak_tertagih"]),
    }


async def assert_within_order_total(
    conn, tenant_id: str, sales_order_id, order_total: float, amount: float, exclude_id=None
):
    """Pagar total: amount ini tidak boleh melebihi sisa_bisa_ditagih (issued lain + uang muka diterima).
    Ditolak dengan pesan yang MENYEBUT komponennya."""
    r = await rincian_tagih(conn, tenant_id, sales_order_id, order_total, exclude_id=exclude_id)
    sisa = r["billable_remaining"]
    if round(amount, 2) > sisa + 0.005:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Nilai proforma {tg.rp(amount)} melebihi sisa yang bisa ditagih. "
                f"Nilai pesanan {tg.rp(order_total)}, sudah ditagih {tg.rp(r['issued_total'])}, "
                f"pembayaran diterima {tg.rp(r['received_total'])} "  # PELUNASAN-TEKS: jumlah uang muka + pelunasan
                f"(di luar tagihan {tg.rp(r['received_not_billed'])}), "
                f"sisa yang bisa ditagih {tg.rp(sisa)}."
            ),
        )


async def fetch_order_or_404(conn, tenant_id: str, sales_order_id):
    order = await conn.fetchrow(
        """
        SELECT id, order_number, customer_id, customer_name, total_amount, status,
               payment_bank_name, payment_account_number, payment_account_holder
        FROM sales_orders
        WHERE id = $1 AND tenant_id = $2
        """,
        sales_order_id,
        tenant_id,
    )
    if not order:
        raise HTTPException(status_code=404, detail="Pesanan penjualan tidak ditemukan.")
    return order


def rupiah(v) -> Decimal:
    """IDR = rupiah penuh (pola NetSuite, putusan pemilik 11 Okt): Decimal HALF_UP ke 1."""
    return Decimal(str(v)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def serialize_proforma(row, order_number=None, paid_amount=None, paid_breakdown=None) -> dict:
    amount = _f(row["amount"]) or 0.0
    data = {
        "id": str(row["id"]),
        "proforma_number": row["proforma_number"],
        "proforma_date": row["proforma_date"].isoformat() if row["proforma_date"] else None,
        "due_date": row["due_date"].isoformat() if row["due_date"] else None,
        "sales_order_id": str(row["sales_order_id"]),
        "sales_order_number": order_number,
        "customer_id": str(row["customer_id"]) if row["customer_id"] else None,
        "customer_name": row["customer_name"],
        "purpose": row["purpose"],
        "percent_of_order": _f(row["percent_of_order"]),
        "amount": amount,
        "currency": row["currency"],
        "terms": row["terms"],
        "notes": row["notes"],
        "payment_bank_name": row["payment_bank_name"],
        "payment_account_number": row["payment_account_number"],
        "payment_account_holder": row["payment_account_holder"],
        "status": row["status"],
        "issued_at": row["issued_at"].isoformat() if row["issued_at"] else None,
        "cancelled_at": row["cancelled_at"].isoformat() if row["cancelled_at"] else None,
        "cancelled_reason": row["cancelled_reason"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }
    if paid_amount is not None:
        b = bayar_proforma(row["amount"], paid_amount)
        data["paid_amount"] = float(b["paid_amount"])
        data["outstanding_amount"] = float(b["outstanding_amount"])
        data["excess_amount"] = float(b["excess_amount"])
        data["is_fully_paid"] = b["is_fully_paid"]
    if paid_breakdown is not None:
        data["paid_breakdown"] = paid_breakdown
    return data


# ============================================================================
# READ
# ============================================================================


def _syarat_cari(search, mulai: int) -> tuple:
    """(predikat, [parameter]) ?search= -- SATU sumber untuk daftar dan /summary?search= (alias `p`; $1 = tenant)."""
    from ..services.kode_order import sql_cari_so_induk
    if not isinstance(search, str) or not search:
        return None, []
    q = f"${mulai}"
    return (f"(p.proforma_number ILIKE {q} OR p.customer_name ILIKE {q} "
            f"OR p.search_text ILIKE {q} OR p.customer_id::text IN "
            f"(SELECT c.id::text FROM customers c WHERE c.tenant_id = p.tenant_id "
            f"AND c.search_text ILIKE {q}) OR "
            + sql_cari_so_induk("proforma", "p", "$1", q) + ")"), [f"%{search}%"]


@router.get("")
async def list_proformas(
    request: Request,
    # Kosakata = CHECK constraint tabel (hidup di MIGRASI, jadi ia KODE) UNION
    # nilai khusus yang punya CABANG SENDIRI di handler ini. Mengambilnya dari
    # `SELECT DISTINCT status` akan MEMBEKUKAN DRIFT jadi spesifikasi: `posted`
    # ada di constraint sales_invoices tapi nol baris memakainya, dan
    # `unpaid`/`active`/`overdue`/`all` tak pernah tersimpan sebagai nilai kolom
    # sama sekali -- mereka dihitung. Sebelum ini `status` adalah str polos,
    # jadi nilai asing dijawab 200 daftar kosong dan pemanggil tak bisa
    # membedakan "tidak ada data" dari "parameter tidak dimengerti".
    status: Optional[
        Literal["all", "draft", "issued", "cancelled", "expired"]
    ] = Query("all"),
    customer_id: Optional[str] = Query(None),
    sales_order_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    # 21 Okt 2026 (paginasi seragam, aditif): page/offset/per_page setara modul lain (prioritas offset > page > skip; per_page = alias limit)
    page: int = Query(1, ge=1),
    offset: int = Query(0, ge=0),
    per_page: Optional[int] = Query(None, ge=1, le=100),
    # 5 Okt 2026: SATU pemilih dengan kartu "Terbit belum lunas" (kelas_bayar_terbit), aditif terhadap filter lain
    tugas: Optional[Literal["terbit_belum_lunas"]] = Query(None),
    # 14 Okt 2026: pill AKSI -- keanggotaan ditentukan SERVER (services/proforma_aksi, tanggal bisnis), nilai asing = 422
    aksi: Optional[Literal["perlu_diterbitkan", "menunggu_bayar", "segera_tempo", "lewat_tempo", "belum_dibayar"]] = Query(None),
    # 21 Okt 2026 (PENJUALAN-SERAGAM): sum_total/sum_sisa atas SEMUA hasil filter, opt-in (FE: muat pertama saja)
    with_totals: bool = Query(False),
):
    """List proformas with filters."""
    _i = lambda v, d: v if isinstance(v, int) else d  # noqa: E731  (panggilan langsung tanpa argumen = objek Query)
    limit = _i(per_page, _i(limit, 20))
    skip = _i(offset, 0) if _i(offset, 0) > 0 else ((_i(page, 1) - 1) * limit if _i(page, 1) > 1 else _i(skip, 0))
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # tenant_id SELALU kondisi pertama dan tertulis LITERAL di tiap SQL.
            extras = []
            params = [ctx["tenant_id"]]
            idx = 2

            if status and status != "all":
                extras.append(f"p.status = ${idx}")
                params.append(status)
                idx += 1
            if tugas:
                extras.append(f"p.id = ANY(${idx}::uuid[])")
                params.append(await id_terbit_belum_lunas(conn, ctx["tenant_id"]))
                idx += 1
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            from ..services.pengingat import ambang_segera
            _ambang = await ambang_segera(conn, ctx["tenant_id"])  # SATU definisi "segera" (N hari tenant)
            if aksi in _pa.AKSI:  # FastAPI memvalidasi Literal; panggilan langsung tanpa aksi = Query(None)
                extras.append(f"p.id = ANY(${idx}::uuid[])")
                params.append([pid for pid, (k, _) in
                               (await aksi_semua_proforma(conn, ctx["tenant_id"], hari_ini, ambang=_ambang)).items() if k == aksi])
                idx += 1
            elif isinstance(aksi, str) and aksi in _pa.SARING:  # 23 Okt: belum_dibayar = gabungan kunci terbit (bukan pill)
                extras.append(f"p.id = ANY(${idx}::uuid[])")
                params.append([pid for pid, (k, _) in
                               (await aksi_semua_proforma(conn, ctx["tenant_id"], hari_ini, ambang=_ambang)).items() if k in _pa.BELUM_DIBAYAR])
                idx += 1
            if customer_id:
                extras.append(f"p.customer_id = ${idx}::uuid")
                params.append(_uuid_or_404(customer_id, "Customer"))
                idx += 1
            if sales_order_id:
                extras.append(f"p.sales_order_id = ${idx}::uuid")
                params.append(_uuid_or_404(sales_order_id, "Sales Order"))
                idx += 1
            if search:  # predikat di _syarat_cari -- SATU sumber dgn /summary?search=
                _pred_cari, _par_cari = _syarat_cari(search, idx)
                extras.append(_pred_cari)
                params.extend(_par_cari)
                idx += 1

            extra = ("".join(f" AND {c}" for c in extras)) if extras else ""

            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM proformas p WHERE p.tenant_id = $1{extra}",
                *params,
            )

            jumlah = {}
            if with_totals is True:  # panggilan langsung (uji) = objek Query -> mati; agregat atas WHERE yang SAMA dgn COUNT
                _tr = await conn.fetch(f"SELECT p.id, p.sales_order_id, p.status, p.amount FROM proformas p WHERE p.tenant_id = $1{extra}", *params)
                _kls = await kelas_bayar_terbit(conn, ctx["tenant_id"], _tr)
                jumlah = {"sum_total": float(sum((Decimal(str(r["amount"] or 0)) for r in _tr if SG.berlaku("proforma", r["status"])), Decimal("0"))),
                          "sum_sisa": float(sum((max(Decimal("0"), nom - bayar) for _, nom, bayar in _kls.values()), Decimal("0")))}

            rows = await conn.fetch(
                f"""
                SELECT p.*, so.order_number, so.status AS so_status
                FROM proformas p
                LEFT JOIN sales_orders so
                       ON so.id = p.sales_order_id AND so.tenant_id = p.tenant_id
                WHERE p.tenant_id = $1{extra}
                ORDER BY p.proforma_date DESC, p.created_at DESC, p.id
                LIMIT ${idx} OFFSET ${idx + 1}
                """,
                *params,
                limit,
                skip,
            )

            tb = await terbayar_proforma(conn, ctx["tenant_id"], [r["sales_order_id"] for r in rows])
            items = [
                serialize_proforma(r, r["order_number"], float(tb[r["id"]]["paid"]) if r["id"] in tb else 0.0,
                                   tb[r["id"]]["paid_breakdown"] if r["id"] in tb else None)
                for r in rows
            ]
            # 14 Okt 2026: aksi per baris = SATU aturan dgn ?aksi= & /summary (terbayar = sumber yang sama dgn kolom `paid`)
            from ..services import proforma_daftar as _pd
            _kel = await _pd.kelompok_untuk(conn, ctx["tenant_id"], [{"id": r["id"], "sales_order_id": r["sales_order_id"]} for r in rows])
            for it, r in zip(items, rows):
                _lunas = _pa.proforma_lunas(r["amount"], tb[r["id"]]["paid"] if r["id"] in tb else 0)
                it["aksi"] = _pa.aksi_proforma(r["status"], r["so_status"], _lunas, r["due_date"], hari_ini, _ambang)
                # 21 Okt 2026 (PENJUALAN-SERAGAM): keadaan jatuh tempo + documents[] (bundel tanpa rekap, satu definisi)
                it.update(_pd.jatuh_tempo_fakta(r["status"], r["so_status"], _lunas, r["due_date"], hari_ini))
                it["position_text"] = _pd.position_text(r["status"], r["amount"], tb[r["id"]]["paid"] if r["id"] in tb else 0)
                it["documents"] = _pd.documents_baris(_kel.get(r["id"], []))
                it["doc_count"] = len(it["documents"])
            from ..services.kode_order import tempel_kode as _tempel_kode
            await _tempel_kode(conn, ctx["tenant_id"], "proforma", items)

            page = (skip // limit) + 1 if limit > 0 else 1
            total_pages = (total + limit - 1) // limit if limit > 0 else 1

            return {
                "items": items,
                "total": total,
                "has_more": (skip + limit) < total,
                "page": page,
                "limit": limit,
                "total_pages": total_pages,
                **jumlah,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing proformas: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar proforma.")


async def kelas_bayar_terbit(conn, tid: str, rows) -> dict:
    """{id proforma TERBIT: (kelas 'lunas'|'sebagian'|'belum', nominal, terbayar)} -- SATU pemilih untuk kartu
    "Terbit belum lunas" (summary issued_unpaid + issued_partially_paid) DAN ?tugas=terbit_belum_lunas (5 Okt 2026).
    Rumus = serialize_proforma: lunas = terbayar + 0,005 >= nominal."""
    terbit = [r for r in rows if r["status"] == "issued"]
    tb = await terbayar_proforma(conn, tid, [r["sales_order_id"] for r in terbit]) if terbit else {}
    hasil = {}
    for r in terbit:
        nominal = Decimal(str(r["amount"] or 0))
        bayar = Decimal(str(tb[r["id"]]["paid"])) if r["id"] in tb else Decimal("0")
        kelas = "lunas" if _pa.proforma_lunas(nominal, bayar) else ("sebagian" if bayar > 0 else "belum")
        hasil[r["id"]] = (kelas, nominal, bayar)
    return hasil


async def aksi_semua_proforma(conn, tid: str, hari_ini, cari=None, ambang=None) -> dict:
    """{id proforma: (kunci aksi, nilai Decimal)} untuk SEMUA proforma tenant yang punya aksi -- SATU pemilih untuk
    ?aksi= daftar DAN /summary (14 Okt 2026). Nilai: draf = nominal, terbit = SISA (nominal - terbayar). lunas =
    kelas_bayar_terbit (rumus tunggal proforma_lunas)."""
    pred, par = cari if cari else (None, [])  # 21 Okt 2026: ?search= /summary (predikat daftar _syarat_cari)
    if ambang is None:  # 22 Okt 2026: SATU definisi "segera" = N hari tenant (pengingat.ambang_segera)
        from ..services.pengingat import ambang_segera
        ambang = await ambang_segera(conn, tid)
    rows = await conn.fetch(
        """SELECT p.id, p.sales_order_id, p.status, p.amount, p.due_date, so.status AS so_status
             FROM proformas p LEFT JOIN sales_orders so ON so.id = p.sales_order_id AND so.tenant_id = p.tenant_id
            WHERE p.tenant_id = $1""" + (f" AND {pred}" if pred else ""), tid, *par)
    kelas = await kelas_bayar_terbit(conn, tid, rows)
    hasil = {}
    for r in rows:
        if r["id"] in kelas:
            k, nominal, bayar = kelas[r["id"]]
            lunas, nilai = k == "lunas", max(Decimal("0"), nominal - bayar)
        else:
            lunas, nilai = False, Decimal(str(r["amount"] or 0))
        a = _pa.aksi_proforma(r["status"], r["so_status"], lunas, r["due_date"], hari_ini, ambang)
        if a:
            hasil[r["id"]] = (a, nilai)
    return hasil


async def id_terbit_belum_lunas(conn, tid: str) -> list:
    rows = await conn.fetch("SELECT id, sales_order_id, status, amount FROM proformas WHERE tenant_id = $1", tid)
    return [pid for pid, (k, _, _) in (await kelas_bayar_terbit(conn, tid, rows)).items() if k != "lunas"]


@router.get("/summary")
async def get_proforma_summary(request: Request, search: Optional[str] = Query(None)):
    """Kartu ringkasan Proforma (U2 CW, 4 Okt 2026), pola /sales-orders/summary. Terbayar = SUMBER YANG SAMA dengan
    daftar (services/proforma_terbayar.terbayar_proforma, atribusi bersama plafon & PDF) dan RUMUS yang sama dengan
    serialize_proforma (lunas = terbayar + 0,005 >= nominal; sisa = nominal - terbayar). Tenant eksplisit. DI ATAS
    /{proforma_id}."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 21 Okt 2026 (PENJUALAN-SERAGAM): ?search= membatasi SEMUA hitungan/nilai (predikat daftar). Tanpa search = perilaku lama persis.
        _pred, _par = _syarat_cari(search, 2)
        rows = await conn.fetch("SELECT p.id, p.sales_order_id, p.status, p.amount FROM proformas p WHERE p.tenant_id = $1" + (f" AND {_pred}" if _pred else ""), tid, *_par)
        kelas = await kelas_bayar_terbit(conn, tid, rows)
        aksi_map = await aksi_semua_proforma(conn, tid, await tanggal_dokumen(conn, tid), (_pred, _par) if _pred else None)
    per = {}
    for r in rows:
        n, j = per.get(r["status"], (0, Decimal("0")))
        per[r["status"]] = (n + 1, j + Decimal(str(r["amount"] or 0)))
    terbayar = sisa = Decimal("0")
    lunas = sebagian = belum = 0
    for k, nominal, bayar in kelas.values():
        terbayar += bayar
        sisa += max(Decimal("0"), nominal - bayar)
        if k == "lunas":
            lunas += 1
        elif k == "sebagian":
            sebagian += 1
        else:
            belum += 1
    def _n(s): return per.get(s, (0, Decimal("0")))[0]
    def _j(s): return float(per.get(s, (0, Decimal("0")))[1])
    return {"success": True, "data": {
        "total_count": len(rows),
        "draft_count": _n("draft"), "draft_amount": _j("draft"),
        "issued_count": _n("issued"), "issued_amount": _j("issued"),
        "issued_paid_amount": float(terbayar), "issued_outstanding_amount": float(sisa),
        "issued_paid_count": lunas, "issued_partially_paid_count": sebagian, "issued_unpaid_count": belum,
        "cancelled_count": _n("cancelled"), "cancelled_amount": _j("cancelled"),
        "expired_count": _n("expired"),
        # 14 Okt 2026: pill AKSI (aksi_semua_proforma == ?aksi= daftar); nilai: draf nominal, terbit SISA
        **{f"{k}_count": sum(1 for a, _ in aksi_map.values() if a == k) for k in _pa.AKSI},
        **{f"{k}_value": float(sum((v for a, v in aksi_map.values() if a == k), Decimal("0"))) for k in _pa.AKSI},
        # 23 Okt 2026: saring "Belum dibayar" (bukan pill) = Σ kunci terbit; == ?aksi=belum_dibayar daftar
        "belum_dibayar_count": sum(1 for a, _ in aksi_map.values() if a in _pa.BELUM_DIBAYAR),
        "belum_dibayar_value": float(sum((v for a, v in aksi_map.values() if a in _pa.BELUM_DIBAYAR), Decimal("0"))),
    }}


@router.get("/{proforma_id}/history")
async def get_proforma_history(request: Request, proforma_id: str, limit: int = Query(200, ge=1, le=500)):
    """Riwayat proforma, bentuk SAMA dengan GET /sales-orders/{id}/history (services/so_riwayat.riwayat_proforma)."""
    ctx = get_user_context(request)
    pid = _uuid_or_404(proforma_id)
    from ..services.dashboard_izin import boleh_baca
    from ..services.so_riwayat import riwayat_proforma
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_proforma(conn, ctx["tenant_id"], pid, lambda m: boleh_baca(request, m), limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Proforma tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{proforma_id}")
async def get_proforma_detail(request: Request, proforma_id: str):
    """Get one proforma. `paid_amount` adalah TURUNAN dari customer_deposits."""
    try:
        ctx = get_user_context(request)
        pid = _uuid_or_404(proforma_id)
        pool = await get_pool()

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT p.*, so.order_number, so.total_amount AS order_total_amount, so.status AS so_status
                FROM proformas p
                LEFT JOIN sales_orders so
                       ON so.id = p.sales_order_id AND so.tenant_id = p.tenant_id
                WHERE p.id = $1 AND p.tenant_id = $2
                """,
                pid,
                ctx["tenant_id"],
            )
            if not row:
                raise HTTPException(status_code=404, detail="Proforma tidak ditemukan.")

            paid, paid_breakdown = await terbayar_satu(conn, ctx["tenant_id"], row)
            deposits = await conn.fetch(
                """
                SELECT id, deposit_number, deposit_date, amount, status
                FROM customer_deposits
                WHERE proforma_id = $1 AND tenant_id = $2 AND status <> 'void'
                ORDER BY deposit_date, created_at
                """,
                pid,
                ctx["tenant_id"],
            )

            data = serialize_proforma(row, row["order_number"], paid, paid_breakdown)
            data["order_total_amount"] = _f(row["order_total_amount"])
            from ..services import proforma_daftar as _pd  # 21 Okt 2026: keadaan jatuh tempo (aditif; fungsi SAMA dgn daftar)
            _hari_d = await tanggal_dokumen(conn, ctx["tenant_id"])
            _lunas_d = _pa.proforma_lunas(row["amount"], paid)
            data.update(_pd.jatuh_tempo_fakta(row["status"], row["so_status"], _lunas_d, row["due_date"], _hari_d))
            data["position_text"] = _pd.position_text(row["status"], row["amount"], paid)
            # paritas detail == baris daftar (21 Okt 2026): aksi + documents[]/doc_count dari fungsi SAMA dgn daftar
            from ..services.pengingat import ambang_segera as _ambang_segera_d
            data["aksi"] = _pa.aksi_proforma(row["status"], row["so_status"], _lunas_d, row["due_date"], _hari_d,
                                             await _ambang_segera_d(conn, ctx["tenant_id"]))
            _kel_d = await _pd.kelompok_untuk(conn, ctx["tenant_id"], [{"id": row["id"], "sales_order_id": row["sales_order_id"]}])
            data["documents"] = _pd.documents_baris(_kel_d.get(row["id"], []))
            data["doc_count"] = len(data["documents"])
            data["deposits"] = [
                {
                    "id": str(d["id"]),
                    "deposit_number": d["deposit_number"],
                    "deposit_date": d["deposit_date"].isoformat()
                    if d["deposit_date"]
                    else None,
                    "amount": _f(d["amount"]),
                    "status": d["status"],
                }
                for d in deposits
            ]

            from ..services.kode_order import tempel_kode as _tempel_kode
            await _tempel_kode(conn, ctx["tenant_id"], "proforma", [data])
            data["aksi_tersedia"] = await aksi_tersedia_pf(conn, ctx, pid)  # gelombang 3 J1b: satu transaksi READ ONLY
            return {"success": True, "data": data}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat proforma.")


@so_router.get("/{order_id}/proformas")
async def list_proformas_for_order(request: Request, order_id: str):
    """Semua proforma milik satu Sales Order."""
    try:
        ctx = get_user_context(request)
        oid = _uuid_or_404(order_id, "Sales Order")
        pool = await get_pool()

        async with pool.acquire() as conn:
            order = await fetch_order_or_404(conn, ctx["tenant_id"], oid)

            rows = await conn.fetch(
                """
                SELECT p.*
                FROM proformas p
                WHERE p.tenant_id = $1 AND p.sales_order_id = $2
                ORDER BY p.proforma_date, p.created_at
                """,
                ctx["tenant_id"],
                oid,
            )

            tb = await terbayar_proforma(conn, ctx["tenant_id"], [oid])
            items = [
                serialize_proforma(
                    r, order["order_number"], float(tb[r["id"]]["paid"]) if r["id"] in tb else 0.0,
                    tb[r["id"]]["paid_breakdown"] if r["id"] in tb else None,
                )
                for r in rows
            ]
            order_total = _f(order["total_amount"]) or 0.0
            rincian = await rincian_tagih(conn, ctx["tenant_id"], oid, order_total)
            issued_total = rincian["issued_total"]
            # T201: agregat "diterima". Dihitung, tidak disimpan — tak satu pun
            # kolom ringkasan ditambahkan ke tabel mana pun.
            diterima = await deposit_totals_for_order(conn, ctx["tenant_id"], oid)

            return {
                "items": items,
                "total": len(items),
                "has_more": False,
                # `order_total_amount` dipertahankan (dipakai FE sejak T200);
                # `order_total` adalah nama kanonik panel agregat.
                "order_total_amount": order_total,
                "order_total": order_total,
                "issued_total": issued_total,
                "billable_remaining": rincian["billable_remaining"],
                "billable_breakdown": {k: rincian[k] for k in (
                    "order_total", "issued_total", "received_total", "received_not_billed")},
                "received_total": diterima["received_total"],
                "unbilled_received": diterima["unbilled_received"],
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing proformas for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar proforma.")


# ============================================================================
# WRITE (NON-POSTING — nol sentuhan journal_entries)
# ============================================================================


def _blok_purpose_buat(body) -> Optional[dict]:
    if _normalisasi_purpose(body.purpose) not in VALID_PURPOSES:
        return _blok("PROFORMA_PURPOSE_INVALID", 400, f"purpose harus salah satu dari {list(VALID_PURPOSES)}")
    return None


def blok_so_proforma(order) -> Optional[dict]:
    """Penjaga STATUS SO untuk buat proforma: _rencana_buat (penulis + pratinjau) DAN aksi_tersedia `proforma` detail SO."""
    if order["status"] not in SO_BILLABLE_STATUSES:
        return _blok("SO_NOT_BILLABLE", 400, {"code": "SO_NOT_BILLABLE", "message": (  # 3 Okt: kode stabil
            f"Pesanan berstatus {tg.status_id('so', order['status'])} tidak bisa ditagih "
            f"dengan proforma. Konfirmasi pesanannya dulu.")})
    return None


async def _rencana_buat(conn, ctx: dict, body, oid, pratinjau: bool = False) -> dict:
    """Penentu BUAT proforma (PROFORMA-PRATINJAU-BUAT, 2 Nov 2026, disetujui MASTER): SEMUA blok, urutan & kalimat = pemeriksaan
    POST /proformas lama (tujuan -> SO -> persen/nominal -> plafon). Nominal hasil persen dihitung SERVER (nominal_dari_persen,
    Decimal HALF_UP ke rupiah, Law 9/25). Dipakai POST /proformas (sesudah kunci) DAN POST /proformas/preview (baca saja)."""
    tid = ctx["tenant_id"]
    blocks = []
    b = _blok_purpose_buat(body)
    if b:
        blocks.append(b)
    order = await fetch_order_or_404(conn, tid, oid)
    b = blok_so_proforma(order)
    if b:
        blocks.append(b)
    order_total = _f(order["total_amount"]) or 0.0
    percent = _f(body.percent_of_order)
    amount = float(rupiah(body.amount)) if body.amount is not None else None  # IDR rupiah penuh (11 Okt)
    if percent is None and amount is None:
        blocks.append(_blok("PROFORMA_AMOUNT_REQUIRED", 400, "Isi salah satu: persen dari pesanan atau jumlah."))
    elif percent is not None and (percent <= 0 or percent > 100):
        blocks.append(_blok("PROFORMA_PERCENT_INVALID", 400, "Persen dari pesanan harus di antara 0 dan 100."))
        amount = None
    else:
        if percent is not None:  # 11 Okt (Pergatsi): persen -> nominal SEKALI
            amount = float(nominal_dari_persen(order["total_amount"], body.percent_of_order))
        if amount is None or amount <= 0:
            blocks.append(_blok("PROFORMA_AMOUNT_INVALID", 400, "amount harus lebih besar dari 0."))
        else:
            try:  # pagar plafon YANG SAMA dengan ubah/terbit
                await assert_within_order_total(conn, tid, oid, order_total, amount)
            except HTTPException as e:
                blocks.append(_blok("PROFORMA_EXCEEDS_BILLABLE", e.status_code, e.detail))
    impact = {"amount": amount}
    if pratinjau:  # dampak plafon hanya untuk pratinjau (jalur buat tak membaca apa pun di luar pemeriksaan lama)
        impact["before"] = _ringkas_tagih(await rincian_tagih(conn, tid, oid, order_total))
    return {"order": order, "blocks": blocks, "percent": percent, "amount": amount, "impact": impact}


@router.post("/preview")
async def preview_create_proforma(request: Request, body: CreateProformaRequest):
    """PROFORMA-PRATINJAU-BUAT (2 Nov 2026): pratinjau BUAT -- penentu YANG SAMA dengan POST /proformas (_rencana_buat), transaksi
    READ ONLY tanpa kunci, nol tulis. -> nominal rupiah dari SERVER (persen -> nominal), semua blok (kalimat = 400 buat), plafon
    tagih SO sebelum, payload POST ternormalisasi. Izin = buat proforma (middleware ^/api/proformas POST -> proforma C)."""
    ctx = get_user_context(request)
    oid = _uuid_or_404(body.sales_order_id, "Sales Order")
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            r = await _rencana_buat(conn, ctx, body, oid, pratinjau=True)
    o = r["order"]
    return {"success": True, "data": {
        "sales_order_id": str(oid), "order_number": o["order_number"], "can_proceed": not r["blocks"],
        "blocks": [{"code": b["code"], "message": b["message"]} for b in r["blocks"]],
        "amount": r["amount"], "percent_of_order": r["percent"], "order_total_amount": _f(o["total_amount"]),
        "impact": r["impact"],
        "payload": (body.model_dump(mode="json") if not r["blocks"] else None)}}  # badan POST apa adanya (server menghitung ulang)


@router.post("", status_code=201)
async def create_proforma(request: Request, body: CreateProformaRequest):
    """Buat proforma (status draft) dari sebuah Sales Order."""
    try:
        ctx = get_user_context(request)
        oid = _uuid_or_404(body.sales_order_id, "Sales Order")

        _b = _blok_purpose_buat(body)  # PROFORMA-PRATINJAU-BUAT: kalimat SAMA dengan blok pratinjau
        if _b:
            raise HTTPException(status_code=_b["status"], detail=_b["detail"])
        _purpose = _normalisasi_purpose(body.purpose)

        try:
            kunci_klien = kunci_idempotensi_klien(request)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # C3 (26 Sep 2026): dulu tanpa transaksi/kunci/kunci-idempotensi -> klik ganda = DUA draf DP,
                # dan keduanya bisa diterbitkan (plafon hanya menghitung 'issued'). Kini: (1) kunci SO yang SAMA
                # dengan terbit (serialkan plafon per SO); (2) X-Idempotency-Key klien -> replay / 409 bila isi beda.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PROFORMA_SO:{ctx['tenant_id']}:{oid}")
                kunci_penuh = sidik = None
                if kunci_klien:
                    kunci_penuh = f"PROFORMA_CREATE:{ctx['user_id']}:{kunci_klien}"
                    sidik = hash_payload(body.model_dump(mode="json"))
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"IDEM:{ctx['tenant_id']}:{kunci_penuh}")
                    try:
                        lama = await ambil_replay_klien(conn, ctx["tenant_id"], kunci_penuh, sidik)
                    except LookupError as e:
                        asli = ((getattr(e, "respons", None) or {}).get("data") or {})
                        raise HTTPException(status_code=409, detail={
                            "code": "IDEMPOTENCY_KEY_REUSED",
                            "message": "Idempotency-Key sudah dipakai untuk proforma lain dengan isi berbeda",
                            "proforma_id": asli.get("id"), "proforma_number": asli.get("proforma_number"),
                        })
                    if lama is not None:
                        return lama
                # PROFORMA-PRATINJAU-BUAT (2 Nov 2026): penentu SATU dengan POST /proformas/preview; blok pertama diangkat
                # dengan status + detail YANG SAMA seperti pemeriksaan lama (urutan: SO -> persen/nominal -> plafon).
                r = await _rencana_buat(conn, ctx, body, oid)
                _angkat_blok_pertama(r)
                order, percent, amount = r["order"], r["percent"], r["amount"]

                number = await NOMOR.nomor_otomatis(
                    conn, ctx["tenant_id"], "SELECT generate_proforma_number($1)", NOMOR.medan(body, "proforma_date")
                )

                row = await conn.fetchrow(
                    """
                    INSERT INTO proformas (
                        tenant_id, proforma_number, proforma_date, due_date,
                        sales_order_id, customer_id, customer_name,
                        purpose, percent_of_order, amount, currency, terms, notes,
                        payment_bank_name, payment_account_number, payment_account_holder,
                        status, created_by
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                        $14, $15, $16, 'draft', $17
                    )
                    RETURNING *
                    """,
                    ctx["tenant_id"],
                    number,
                    body.proforma_date or await tanggal_dokumen(conn, ctx["tenant_id"]),  # t10-tanggal-bisnis
                    body.due_date,
                    oid,
                    order["customer_id"],
                    order["customer_name"],
                    _purpose,
                    Decimal(str(percent)) if percent is not None else None,
                    Decimal(str(amount)),
                    body.currency or "IDR",
                    body.terms,
                    body.notes,
                    body.payment_bank_name or order["payment_bank_name"],
                    body.payment_account_number or order["payment_account_number"],
                    await _fc_snap.pemilik_cetak(conn, ctx["tenant_id"], body.payment_bank_name or order["payment_bank_name"], body.payment_account_number or order["payment_account_number"], body.payment_account_holder or order["payment_account_holder"]),  # 28 Sep: snapshot pemilik rekening, bukan nama akun
                    ctx["user_id"],
                )

                hasil = {
                    "success": True,
                    "data": serialize_proforma(row, order["order_number"], 0.0),
                }
                if kunci_penuh:
                    await simpan_replay_klien(conn, ctx["tenant_id"], kunci_penuh, "PROFORMA_CREATE", sidik,
                                              hasil, row["id"])
                return hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating proforma: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat proforma.")


@router.patch("/{proforma_id}")
async def update_proforma(request: Request, proforma_id: str, body: UpdateProformaRequest, response: _Response = None):
    """Ubah proforma. HANYA saat status 'draft'. Penentu = _rencana_ubah (SAMA dengan /update/preview), penulis =
    _tulis_ubah: SATU transaksi + kunci PROFORMA_SO yang sama dengan buat/terbit + riwayat PROFORMA_UPDATED (medan
    yang BERUBAH, lama -> baru) di transaksi yang sama (Law 12). X-Idempotency-Key opsional (U2b 5 Okt): balasan
    hilang lalu diulang = respons pertama; kunci sama + isi beda -> 409."""
    try:
        ctx = get_user_context(request)
        pid = _uuid_or_404(proforma_id)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                kp, sd, lama = await _idem_aksi(conn, ctx, request, "UPDATE", pid,
                                                body.model_dump(mode="json", exclude_unset=True), response)
                if lama is not None:
                    return lama
                cur = await _kunci_proforma(conn, ctx, pid)
                r = await _rencana_ubah(conn, ctx, cur, body)
                _angkat_blok_pertama(r)
                row = await _tulis_ubah(conn, ctx, cur, body, r)
                paid, paid_breakdown = await terbayar_satu(conn, ctx["tenant_id"], row)
                return await _simpan_idem_aksi(conn, ctx, kp, sd, "PROFORMA_UPDATE", {
                    "success": True,
                    "data": serialize_proforma(row, r["order"]["order_number"], paid, paid_breakdown),
                }, pid)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memperbarui proforma.")


# ============================================================================
# TERBIT / BATAL -- SATU penentu untuk TULIS dan PRATINJAU (U2 Proforma CW, 4 Okt 2026, MASTER GO).
# Penentu MENGUMPULKAN semua blok; jalur tulis mengangkat blok PERTAMA dengan status + detail yang SAMA seperti
# sebelumnya (urutan sama: status -> SO -> plafon; batal: status -> alasan -> terbayar). NON-POSTING: nol jurnal.
# ============================================================================

def _blok(code: str, status: int, detail) -> dict:
    pesan = detail if isinstance(detail, str) else (detail.get("message") if isinstance(detail, dict) else str(detail))
    return {"code": code, "status": status, "detail": detail, "message": pesan}


def _angkat_blok_pertama(r: dict) -> None:
    if r["blocks"]:
        b = r["blocks"][0]
        raise HTTPException(status_code=b["status"], detail=b["detail"])


async def _kunci_proforma(conn, ctx: dict, pid):
    """Proforma tenant ini + kunci SO yang SAMA dengan buat/terbit (C3 PROFORMA_SO), lalu baca ULANG di bawah kunci."""
    cur = await conn.fetchrow("SELECT * FROM proformas WHERE id = $1 AND tenant_id = $2", pid, ctx["tenant_id"])
    if not cur:
        raise HTTPException(status_code=404, detail="Proforma tidak ditemukan.")
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                       f"PROFORMA_SO:{ctx['tenant_id']}:{cur['sales_order_id']}")
    return await conn.fetchrow("SELECT * FROM proformas WHERE id = $1 AND tenant_id = $2", pid, ctx["tenant_id"])


def _ringkas_tagih(r: dict) -> dict:
    return {k: r[k] for k in ("order_total", "issued_total", "received_total", "received_not_billed",
                              "billable_remaining")}


async def _rencana_terbit(conn, ctx: dict, cur) -> dict:
    tid, pid = ctx["tenant_id"], cur["id"]
    blocks = []
    if cur["status"] != "draft":
        blocks.append(_blok("PROFORMA_NOT_DRAFT", 400,
                            f"Hanya proforma berstatus Draf yang bisa diterbitkan (sekarang {tg.status_id('proforma', cur['status'])})."))
    order = await fetch_order_or_404(conn, tid, cur["sales_order_id"])
    if order["status"] not in SO_BILLABLE_STATUSES:
        blocks.append(_blok("SO_NOT_BILLABLE", 400, {
            "code": "SO_NOT_BILLABLE", "message": f"Pesanan berstatus {tg.status_id('so', order['status'])} tidak bisa ditagih."}))
    total, nominal = _f(order["total_amount"]) or 0.0, _f(cur["amount"]) or 0.0
    try:  # pagar plafon YANG SAMA dengan buat/ubah (assert_within_order_total)
        await assert_within_order_total(conn, tid, cur["sales_order_id"], total, nominal, exclude_id=pid)
    except HTTPException as e:
        blocks.append(_blok("PROFORMA_EXCEEDS_BILLABLE", e.status_code, e.detail))
    sebelum = await rincian_tagih(conn, tid, cur["sales_order_id"], total, exclude_id=pid)
    return {"order": order, "blocks": blocks, "linked_deposits": [],
            "impact": {"amount": nominal, "before": _ringkas_tagih(sebelum)}}


async def _rencana_batal(conn, ctx: dict, cur, alasan) -> dict:
    tid, pid = ctx["tenant_id"], cur["id"]
    blocks = []
    if cur["status"] == "cancelled":
        blocks.append(_blok("PROFORMA_ALREADY_CANCELLED", 400, "Proforma sudah dibatalkan."))
    if not (alasan or "").strip():
        blocks.append(_blok("CANCEL_REASON_REQUIRED", 422, "Alasan pembatalan wajib diisi."))
    dps = await conn.fetch(
        """SELECT id, deposit_number, amount, status FROM customer_deposits
           WHERE proforma_id = $1 AND tenant_id = $2 AND status <> 'void' ORDER BY created_at""", pid, tid)
    terbayar = await compute_paid_amount(conn, tid, pid)  # pagar = uang muka EKSPLISIT (bukan atribusi tampilan)
    if terbayar > 0:
        blocks.append(_blok("PROFORMA_HAS_PAYMENT", 400, (
            f"Proforma sudah menerima pembayaran {tg.rp(terbayar)}. "
            f"Tidak bisa dibatalkan — lakukan refund uang muka terlebih dahulu.")))
    order = await fetch_order_or_404(conn, tid, cur["sales_order_id"])
    total = _f(order["total_amount"]) or 0.0
    sebelum = await rincian_tagih(conn, tid, cur["sales_order_id"], total)
    return {"order": order, "blocks": blocks,
            "linked_deposits": [{"id": str(d["id"]), "deposit_number": d["deposit_number"],
                                 "amount": float(d["amount"]), "status": d["status"]} for d in dps],
            "impact": {"amount": _f(cur["amount"]) or 0.0, "before": _ringkas_tagih(sebelum)}}


async def _rencana_ubah(conn, ctx: dict, cur, body) -> dict:
    """Penentu ubah draf (U2b 5 Okt): SEMUA blok, urutan & pesan = pemeriksaan PATCH lama (status -> tujuan -> persen ->
    nominal -> plafon). Nominal hasil persen dihitung SERVER (sama dengan PATCH)."""
    tid, pid = ctx["tenant_id"], cur["id"]
    blocks = []
    if cur["status"] != "draft":
        blocks.append(_blok("PROFORMA_NOT_DRAFT", 400, (
            f"Proforma berstatus {tg.status_id('proforma', cur['status'])} tidak bisa diubah. "
            "Hanya proforma berstatus Draf yang bisa diubah.")))
    order = await fetch_order_or_404(conn, tid, cur["sales_order_id"])
    total = _f(order["total_amount"]) or 0.0
    purpose = _normalisasi_purpose(body.purpose)
    if purpose is not None and purpose not in VALID_PURPOSES:
        blocks.append(_blok("PROFORMA_PURPOSE_INVALID", 400, "Tujuan proforma tidak dikenal."))
    percent = _f(body.percent_of_order)
    amount = float(rupiah(body.amount)) if body.amount is not None else None  # IDR rupiah penuh (11 Okt)
    if percent is not None:
        if percent <= 0 or percent > 100:
            blocks.append(_blok("PROFORMA_PERCENT_INVALID", 400, "Persen dari pesanan harus di antara 0 dan 100."))
            amount = None
        else:
            amount = float(nominal_dari_persen(order["total_amount"], body.percent_of_order))  # rupiah, sama dgn buat
    if amount is not None:
        if amount <= 0:
            blocks.append(_blok("PROFORMA_AMOUNT_INVALID", 400, "Nilai proforma harus lebih dari Rp 0."))
        else:
            try:  # pagar plafon YANG SAMA dengan buat/terbit
                await assert_within_order_total(conn, tid, cur["sales_order_id"], total, amount, exclude_id=pid)
            except HTTPException as e:
                blocks.append(_blok("PROFORMA_EXCEEDS_BILLABLE", e.status_code, e.detail))
    sebelum = await rincian_tagih(conn, tid, cur["sales_order_id"], total, exclude_id=pid)
    return {"order": order, "blocks": blocks, "linked_deposits": [], "purpose": purpose, "percent": percent,
            "amount": amount,
            "impact": {"amount_before": _f(cur["amount"]) or 0.0,
                       "amount": amount if amount is not None else (_f(cur["amount"]) or 0.0),
                       "before": _ringkas_tagih(sebelum)}}


async def _tulis_ubah(conn, ctx: dict, cur, body, r: dict):
    """SATU penulis ubah draf untuk PATCH DAN /update/preview (yang di-rollback); savepoint."""
    percent, amount, pid = r["percent"], r["amount"], cur["id"]
    async with conn.transaction():
        row = await conn.fetchrow(
            """
            UPDATE proformas SET
                purpose = COALESCE($3, purpose),
                percent_of_order = CASE WHEN $4::numeric IS NOT NULL THEN $4::numeric
                                        WHEN $5::numeric IS NOT NULL THEN NULL
                                        ELSE percent_of_order END,
                amount = COALESCE($6::numeric, amount),
                proforma_date = COALESCE($7::date, proforma_date),
                due_date = COALESCE($8::date, due_date),
                terms = COALESCE($9, terms),
                notes = COALESCE($10, notes),
                payment_bank_name = COALESCE($11, payment_bank_name),
                payment_account_number = COALESCE($12, payment_account_number),
                payment_account_holder = COALESCE($13, payment_account_holder)
            WHERE id = $1 AND tenant_id = $2 AND status = 'draft'
            RETURNING *
            """,
            pid, ctx["tenant_id"], r["purpose"],
            Decimal(str(percent)) if percent is not None else None,
            Decimal(str(body.amount)) if body.amount is not None else None,
            Decimal(str(amount)) if amount is not None else None,
            body.proforma_date, body.due_date, body.terms, body.notes,
            body.payment_bank_name, body.payment_account_number, body.payment_account_holder,
        )
        if not row:
            raise HTTPException(status_code=409, detail="Proforma sudah berubah status.")
        ubah = {m: [_js_pf(cur[m]), _js_pf(row[m])] for m in MEDAN_UBAH_PROFORMA if cur[m] != row[m]}
        if ubah:
            medan = sorted(ubah)
            await catat_riwayat(
                conn, ctx["tenant_id"], "proformas", pid, row["proforma_number"], "PROFORMA_UPDATED",
                ctx.get("user_id"), f"Proforma {row['proforma_number'] or ''} diubah ({', '.join(medan)})".replace("  ", " "),
                {"fields": medan, "changes": ubah, "total": [_js_pf(cur["amount"]), _js_pf(row["amount"])],
                 "sales_order_id": str(cur["sales_order_id"])},
                source="api:proformas.update",
            )
    return row


def _payload_ubah(body, r: dict) -> dict:
    """Badan PATCH ternormalisasi (FE mengirimnya APA ADANYA): hanya medan yang diisi; persen menang atas nominal."""
    p = body.model_dump(mode="json", exclude_unset=True)
    if "purpose" in p:
        p["purpose"] = r["purpose"]
    if r["percent"] is not None:
        p.pop("amount", None)
    return p


def _bentuk_pratinjau(cur, r: dict) -> dict:
    return {"proforma_id": str(cur["id"]), "proforma_number": cur["proforma_number"], "status_now": cur["status"],
            "can_proceed": not r["blocks"],
            "blocks": [{"code": b["code"], "message": b["message"]} for b in r["blocks"]],
            "sales_order": {"id": str(r["order"]["id"]), "order_number": r["order"]["order_number"]},
            "impact": r["impact"], "linked_deposits": r["linked_deposits"], "preview": True}


async def _idem_aksi(conn, ctx: dict, request, aksi: str, pid, isi: dict, response):
    """X-Idempotency-Key opsional (pola W0): (kunci_penuh, sidik, respons_lama|None). Kunci sama + isi beda -> 409."""
    try:
        kunci = kunci_idempotensi_klien(request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not kunci:
        return None, None, None
    kp = f"PROFORMA_{aksi}:{ctx['user_id']}:{pid}:{kunci}"
    sidik = hash_payload(isi)
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"IDEM:{ctx['tenant_id']}:{kp}")
    try:
        lama = await ambil_replay_klien(conn, ctx["tenant_id"], kp, sidik)
    except LookupError:
        raise HTTPException(status_code=409, detail={
            "code": "IDEMPOTENCY_KEY_REUSED",
            "message": "Idempotency-Key sudah dipakai untuk aksi proforma dengan isi berbeda"})
    if lama is not None and response is not None:
        response.headers["X-Idempotent-Replay"] = "true"
    return kp, sidik, lama


async def _simpan_idem_aksi(conn, ctx: dict, kp, sidik, sumber: str, resp: dict, pid) -> dict:
    from fastapi.encoders import jsonable_encoder
    resp = jsonable_encoder(resp)
    if kp:
        await simpan_replay_klien(conn, ctx["tenant_id"], kp, sumber, sidik, resp, result_id=pid)
    return resp


async def _tulis_terbit(conn, ctx: dict, cur):
    """draft -> issued + riwayat, satu savepoint. SATU penulis untuk /issue DAN pratinjau (yang di-rollback)."""
    async with conn.transaction():
        row = await conn.fetchrow(
            """UPDATE proformas SET status = 'issued', issued_at = NOW()
               WHERE id = $1 AND tenant_id = $2 AND status = 'draft' RETURNING *""", cur["id"], ctx["tenant_id"])
        if not row:
            raise HTTPException(status_code=409, detail="Proforma sudah berubah status.")
        # Riwayat SO: issued_at tak punya kolom aktor -> audit_logs, tx yang sama (Law 12)
        await catat_riwayat(
            conn, ctx["tenant_id"], "proformas", cur["id"], row["proforma_number"], "PROFORMA_ISSUED",
            ctx.get("user_id"), f"Proforma {row['proforma_number'] or ''} diterbitkan".replace("  ", " "),
            {"sales_order_id": str(cur["sales_order_id"])}, source="api:proformas.issue",
        )
    return row


async def _tulis_batal(conn, ctx: dict, cur, alasan: str):
    """-> cancelled + riwayat, satu savepoint. SATU penulis untuk /cancel DAN pratinjau (yang di-rollback)."""
    async with conn.transaction():
        row = await conn.fetchrow(
            """UPDATE proformas SET status = 'cancelled', cancelled_at = NOW(), cancelled_reason = $3
               WHERE id = $1 AND tenant_id = $2 AND status <> 'cancelled' RETURNING *""",
            cur["id"], ctx["tenant_id"], alasan)
        if not row:
            raise HTTPException(status_code=409, detail="Proforma sudah berubah status.")
        await catat_riwayat(
            conn, ctx["tenant_id"], "proformas", cur["id"], row["proforma_number"], "PROFORMA_CANCELLED",
            ctx.get("user_id"),
            f"Proforma {row['proforma_number'] or ''} dibatalkan".replace("  ", " ") + (f": {alasan}" if alasan else ""),
            {"reason": alasan, "sales_order_id": str(cur["sales_order_id"])}, source="api:proformas.cancel",
        )
    return row


class _BatalkanPratinjau(Exception):
    def __init__(self, data):
        self.data = data


async def _pratinjau(ctx: dict, pid, aksi: str, alasan=None, body=None) -> dict:
    """Penentu YANG SAMA + (bila tak terblok) PENULIS YANG SAMA, lalu ROLLBACK. Dampak 'sesudah' = rincian tagih
    NYATA sesudah tulis: atribusi uang muka bisa berpindah (uang muka tak tertaut dicocokkan nominal ke proforma yang
    baru terbit; terukur 4 Okt PRO-2609-0028: di luar tagihan 400rb -> 0), jadi tak bisa dihitung dengan menambah."""
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                cur = await _kunci_proforma(conn, ctx, pid)
                if aksi == "update":
                    r = await _rencana_ubah(conn, ctx, cur, body)
                else:
                    r = await (_rencana_terbit(conn, ctx, cur) if aksi == "issue" else _rencana_batal(conn, ctx, cur, alasan))
                r["impact"]["after"] = r["impact"]["before"]
                if not r["blocks"]:
                    if aksi == "issue":
                        await _tulis_terbit(conn, ctx, cur)
                    elif aksi == "update":
                        await _tulis_ubah(conn, ctx, cur, body, r)
                    else:
                        await _tulis_batal(conn, ctx, cur, alasan)
                    total = _f(r["order"]["total_amount"]) or 0.0
                    r["impact"]["after"] = _ringkas_tagih(
                        await rincian_tagih(conn, ctx["tenant_id"], cur["sales_order_id"], total))
                data = _bentuk_pratinjau(cur, r)
                if aksi == "update":
                    data["payload"] = _payload_ubah(body, r)
                raise _BatalkanPratinjau(data)
    except _BatalkanPratinjau as b:
        return b.data


class PratinjauBatalProforma(BaseModel):
    reason: Optional[str] = None  # opsional DI PRATINJAU supaya "alasan wajib" tampil sebagai blok, bukan 422 skema


@router.post("/{proforma_id}/update/preview")
async def preview_update_proforma(request: Request, proforma_id: str, body: UpdateProformaRequest):
    """Pratinjau ubah draf (U2b 5 Okt): penentu + penulis YANG SAMA dengan PATCH lalu ROLLBACK (nol tulis); semua blok,
    nominal hasil (persen -> nominal server), plafon tagih SO sebelum/sesudah, payload PATCH ternormalisasi."""
    ctx = get_user_context(request)
    return {"success": True, "data": await _pratinjau(ctx, _uuid_or_404(proforma_id), "update", body=body)}


@router.post("/{proforma_id}/issue/preview")
async def preview_issue_proforma(request: Request, proforma_id: str):
    """Pratinjau terbit: penentu + penulis YANG SAMA dengan /issue lalu ROLLBACK (nol tulis), semua blok + dampak
    plafon tagih SO sebelum/sesudah (sesudah = nyata, lihat _pratinjau)."""
    ctx = get_user_context(request)
    return {"success": True, "data": await _pratinjau(ctx, _uuid_or_404(proforma_id), "issue")}


@router.post("/{proforma_id}/cancel/preview")
async def preview_cancel_proforma(request: Request, proforma_id: str, body: Optional[PratinjauBatalProforma] = None):
    """Pratinjau batal: penentu + penulis YANG SAMA dengan /cancel lalu ROLLBACK, semua blok (sudah batal, alasan
    wajib, uang muka tertaut) + uang muka tertaut + dampak plafon tagih SO sebelum/sesudah."""
    ctx = get_user_context(request)
    return {"success": True, "data": await _pratinjau(ctx, _uuid_or_404(proforma_id), "cancel",
                                                       body.reason if body else None)}


@router.post("/{proforma_id}/issue")
async def issue_proforma(request: Request, proforma_id: str, response: _Response = None):
    """draft -> issued. NON-POSTING: tidak ada jurnal yang dibuat. Penentu = _rencana_terbit (sama dengan pratinjau).
    X-Idempotency-Key opsional: retry sesudah balasan hilang = respons pertama (bukan 400 'bukan draf')."""
    try:
        ctx = get_user_context(request)
        pid = _uuid_or_404(proforma_id)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                kp, sd, lama = await _idem_aksi(conn, ctx, request, "ISSUE", pid, {"proforma_id": str(pid)}, response)
                if lama is not None:
                    return lama
                cur = await _kunci_proforma(conn, ctx, pid)
                r = await _rencana_terbit(conn, ctx, cur)
                _angkat_blok_pertama(r)
                order = r["order"]

                row = await _tulis_terbit(conn, ctx, cur)

                paid, paid_breakdown = await terbayar_satu(conn, ctx["tenant_id"], row)
                return await _simpan_idem_aksi(conn, ctx, kp, sd, "PROFORMA_ISSUE", {
                    "success": True,
                    "data": serialize_proforma(row, order["order_number"], paid, paid_breakdown),
                }, pid)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error issuing proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menerbitkan proforma.")


async def batal_proforma_core(conn, ctx: dict, pid, alasan, hanya_draf: bool = False) -> dict:
    """Inti POST /proformas/{id}/cancel, di transaksi PEMANGGIL: rute tunggal DAN batal-draf massal (U1b F4). Isi = langkah rute lama
    (kunci proforma -> kunci baris SO -> _rencana_batal -> blok pertama -> _tulis_batal) tanpa perubahan; `hanya_draf` (massal) menolak
    yang bukan draf SEBELUM menulis. -> proforma terserialisasi (data respons)."""
    cur = await _kunci_proforma(conn, ctx, pid)
    if hanya_draf and cur["status"] != "draft":
        raise HTTPException(status_code=400, detail={"code": "PROFORMA_BUKAN_DRAF", "message": (
            f"Proforma berstatus {tg.status_id('proforma', cur['status'])}; hanya proforma Draf yang bisa dibatalkan massal.")})
    await conn.execute("SELECT 1 FROM sales_orders WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                       cur["sales_order_id"], ctx["tenant_id"])
    r = await _rencana_batal(conn, ctx, cur, alasan)
    _angkat_blok_pertama(r)
    order = r["order"]

    row = await _tulis_batal(conn, ctx, cur, alasan)
    return serialize_proforma(row, order["order_number"], 0.0)


@router.post("/{proforma_id}/cancel")
async def cancel_proforma(request: Request, proforma_id: str, body: CancelProformaRequest,
                          response: _Response = None):
    """Batalkan proforma. DITOLAK bila sudah ada deposit yang menunjuk padanya. Penentu = _rencana_batal (sama dengan
    pratinjau). 4 Okt 2026: SELURUHNYA satu transaksi + kunci PROFORMA_SO + FOR UPDATE baris SO (mutex dengan BUAT
    uang muka, yang mengunci baris SO yang sama) -- dulu cek terbayar di LUAR transaksi: uang muka yang menaut proforma
    bisa masuk di antara cek dan UPDATE. X-Idempotency-Key opsional (pola W0)."""
    try:
        ctx = get_user_context(request)
        pid = _uuid_or_404(proforma_id)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                kp, sd, lama = await _idem_aksi(conn, ctx, request, "CANCEL", pid, body.model_dump(mode="json"), response)
                if lama is not None:
                    return lama
                data = await batal_proforma_core(conn, ctx, pid, body.reason)
                return await _simpan_idem_aksi(conn, ctx, kp, sd, "PROFORMA_CANCEL", {
                    "success": True,
                    "data": data,
                }, pid)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error cancelling proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan proforma.")


# ============================================================================
# KOREKSI NOMINAL PROFORMA TERBIT (11 Okt 2026, putusan pemilik lewat MASTER; pola SAP down-payment request: dokumen
# permintaan NON-POSTING boleh dikoreksi dengan jejak). Latar: Pergatsi PRO-2610-0016 5.000.377,50 (persen tampilan dipakai
# ulang) dibayar DP 5.000.000 -> "Menunggu DP"; batal ditolak (sudah dibayar), proforma baru ditolak plafon (lama masih
# ditagih), ubah hanya untuk draf. Koreksi = SATU langkah: nominal baru (rupiah), percent_of_order dikosongkan (nominal =
# sumber kebenaran), riwayat PROFORMA_AMOUNT_CORRECTED "Nominal dikoreksi Rp X -> Rp Y: <alasan>". NOL jurnal (proforma
# tak memposting). Syarat: terbit; alasan WAJIB; nominal > 0; plafon YANG SAMA dengan buat/ubah/terbit dengan proforma ini
# DIKECUALIKAN. Nominal di bawah terbayar BOLEH (kelebihan = excess_amount, kontrak P2). Izin: middleware proforma:U +
# handler proforma:C (= izin batal/terbit) -> tidak lebih longgar dari batal. Nominal sama = no-op idempoten.
# ============================================================================
class KoreksiNominalRequest(BaseModel):
    amount: Decimal
    reason: Optional[str] = None  # WAJIB -- kosong = blok CORRECT_REASON_REQUIRED (pratinjau menampilkannya sebagai blok)


async def _wajib_izin(request: Request, aksi: str, modul: str) -> None:
    """Izin tambahan di handler (gagal TERTUTUP), di atas peta middleware."""
    try:
        from ..services.policy_engine_client import get_policy_engine
        user = getattr(request.state, "user", None) or {}
        eng = get_policy_engine()
        uc = await eng.get_user_context(user_id=user["user_id"], tenant_id=user["tenant_id"],
                                        subscription_role=user.get("role", "USER"))
        boleh = bool(await eng.can(uc, aksi, modul))
    except Exception as e:  # noqa: BLE001
        logger.error(f"[PROFORMA_KOREKSI_IZIN] pemeriksaan gagal -> ditolak: {type(e).__name__}: {e}")
        boleh = False
    if not boleh:
        raise HTTPException(status_code=403, detail="Anda tidak punya izin mengoreksi nominal proforma.")


async def _rencana_koreksi(conn, ctx: dict, cur, body: KoreksiNominalRequest) -> dict:
    tid, pid = ctx["tenant_id"], cur["id"]
    blocks = []
    if cur["status"] != "issued":
        blocks.append(_blok("PROFORMA_NOT_ISSUED", 400, (
            f"Hanya proforma berstatus Terbit yang nominalnya bisa dikoreksi (sekarang {tg.status_id('proforma', cur['status'])}). "
            "Proforma Draf diubah lewat Ubah.")))
    if not (body.reason or "").strip():
        blocks.append(_blok("CORRECT_REASON_REQUIRED", 422, "Alasan koreksi wajib diisi."))
    baru = rupiah(body.amount)
    if baru <= 0:
        blocks.append(_blok("PROFORMA_AMOUNT_INVALID", 400, "Nilai proforma harus lebih dari Rp 0."))
    order = await fetch_order_or_404(conn, tid, cur["sales_order_id"])
    if baru > 0:
        try:  # pagar plafon YANG SAMA dengan buat/ubah/terbit, proforma ini dikecualikan
            await assert_within_order_total(conn, tid, cur["sales_order_id"], _f(order["total_amount"]) or 0.0,
                                            float(baru), exclude_id=pid)
        except HTTPException as e:
            blocks.append(_blok("PROFORMA_EXCEEDS_BILLABLE", e.status_code, e.detail))
    lama = Decimal(str(cur["amount"]))
    return {"order": order, "blocks": blocks, "lama": lama, "baru": baru, "noop": baru == lama and not blocks}


async def _bayar_satu(conn, tid: str, cur) -> dict:
    paid, _bd = await terbayar_satu(conn, tid, cur)
    b = bayar_proforma(cur["amount"], paid)
    return {"amount": float(cur["amount"]), "paid_amount": float(b["paid_amount"]),
            "outstanding_amount": float(b["outstanding_amount"]), "excess_amount": float(b["excess_amount"]),
            "is_fully_paid": b["is_fully_paid"]}


async def _tulis_koreksi(conn, ctx: dict, cur, r: dict, alasan: str):
    row = await conn.fetchrow(
        """UPDATE proformas SET amount = $3, percent_of_order = NULL
           WHERE id = $1 AND tenant_id = $2 AND status = 'issued' AND amount = $4 RETURNING *""",
        cur["id"], ctx["tenant_id"], r["baru"], r["lama"])
    if not row:
        raise HTTPException(status_code=409, detail="Proforma sudah berubah. Muat ulang lalu coba lagi.")
    await catat_riwayat(
        conn, ctx["tenant_id"], "proformas", cur["id"], cur["proforma_number"], "PROFORMA_AMOUNT_CORRECTED",
        ctx.get("user_id"), f"Nominal dikoreksi {tg.rp(r['lama'])} → {tg.rp(r['baru'])}: {alasan}",
        {"amount": [_js_pf(r["lama"]), _js_pf(r["baru"])],
         "percent_of_order": [_js_pf(cur["percent_of_order"]), None], "reason": alasan,
         "sales_order_id": str(cur["sales_order_id"])},
        source="api:proformas.correct_amount")
    return row


class _BatalKoreksi(Exception):
    def __init__(self, data):
        self.data = data


async def _jalankan_koreksi(request: Request, proforma_id: str, body: KoreksiNominalRequest, pratinjau: bool) -> dict:
    ctx = get_user_context(request)
    await _wajib_izin(request, "C", "proforma")  # = izin batal/terbit; middleware sudah menuntut proforma:U
    pid = _uuid_or_404(proforma_id)
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                cur = await _kunci_proforma(conn, ctx, pid)
                r = await _rencana_koreksi(conn, ctx, cur, body)
                sebelum = await _bayar_satu(conn, ctx["tenant_id"], cur)
                if r["blocks"] and not pratinjau:
                    _angkat_blok_pertama(r)
                row, sesudah = cur, None
                if not r["blocks"]:
                    if not r["noop"]:
                        row = await _tulis_koreksi(conn, ctx, cur, r, body.reason.strip())
                    sesudah = await _bayar_satu(conn, ctx["tenant_id"], row)
                data = {"proforma_id": str(cur["id"]), "proforma_number": cur["proforma_number"],
                        "status_now": cur["status"], "can_proceed": not r["blocks"], "no_change": r["noop"],
                        "blocks": [{"code": b["code"], "message": b["message"]} for b in r["blocks"]],
                        "impact": {"amount_before": float(r["lama"]), "amount_after": float(r["baru"]),
                                   "before": sebelum, "after": sesudah},
                        "journals": [], "preview": pratinjau}
                if pratinjau:
                    raise _BatalKoreksi(data)
                paid, bd = await terbayar_satu(conn, ctx["tenant_id"], row)
                data["data"] = serialize_proforma(row, r["order"]["order_number"], paid, bd)
                return data
        except _BatalKoreksi as b:
            return b.data


@router.post("/{proforma_id}/correct-amount")
async def correct_proforma_amount(request: Request, proforma_id: str, body: KoreksiNominalRequest):
    """Koreksi nominal proforma TERBIT (alasan wajib, plafon, nol jurnal). Nominal sama = no-op."""
    try:
        return {"success": True, "data": await _jalankan_koreksi(request, proforma_id, body, False)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error correcting proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mengoreksi nilai proforma.")


@router.post("/{proforma_id}/correct-amount/preview")
async def preview_correct_proforma_amount(request: Request, proforma_id: str, body: KoreksiNominalRequest):
    """Pratinjau koreksi: penentu + penulis YANG SAMA lalu rollback -> before/after paid/outstanding/excess."""
    try:
        return {"success": True, "data": await _jalankan_koreksi(request, proforma_id, body, True)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing proforma correction {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau koreksi proforma.")


# ============================================================================
# PDF
# ============================================================================


# Baris konteks PDF proforma -- SATU SQL untuk rute /pdf dan render dokumen (P3 SO-dokumen).
SQL_PDF_PROFORMA = """
                SELECT p.*, so.order_number, so.order_date, so.total_amount AS order_total_amount,
                       so.subtotal AS order_subtotal, so.discount_amount AS order_discount,
                       so.shipping_amount AS order_shipping, so.tax_amount AS order_tax
                FROM proformas p
                LEFT JOIN sales_orders so
                       ON so.id = p.sales_order_id AND so.tenant_id = p.tenant_id
                WHERE p.id = $1 AND p.tenant_id = $2
                """


async def muat_pdf_proforma_id(conn, ctx, pid) -> dict:
    """Pemuat PDF proforma berdasar id (render dokumen P3): baris SQL_PDF_PROFORMA + muat_pdf_proforma; 404 bila tak ada."""
    row = await conn.fetchrow(SQL_PDF_PROFORMA, pid, ctx["tenant_id"])
    if not row:
        raise HTTPException(status_code=404, detail="Proforma tidak ditemukan.")
    return await muat_pdf_proforma(conn, ctx, row)


async def muat_pdf_proforma(conn, ctx, row) -> dict:
    """Konteks PDF proforma dari baris SQL_PDF_PROFORMA (P3 SO-dokumen: SATU sumber). Dipindah VERBATIM
    dari get_proforma_pdf. -> {proforma_data, tenant_info}."""
    paid, paid_breakdown = await terbayar_satu(conn, ctx["tenant_id"], row)

    # Rincian item Sales Order untuk tabel Keterangan.
    # `sales_order_items` TIDAK punya kolom `deleted_at` (diukur
    # 2026-09-03 lewat information_schema), jadi tak ada saringan
    # soft-delete yang bisa dipasang -- baris yang ada adalah baris
    # yang berlaku.
    _order_items = []
    if row["sales_order_id"]:
        _oi = await conn.fetch(
            """
            SELECT description, quantity, unit, unit_price, discount_percent, line_total, tax_amount
            FROM sales_order_items
            WHERE sales_order_id = $1
            ORDER BY sort_order, id  -- 6 Okt 2026: penentu stabil = id (dulu description = urut abjad, beda dari isian)
            """,
            row["sales_order_id"],
        )
        _order_items = [
            {
                "description": r["description"],
                "quantity": _f(r["quantity"]),
                "unit": r["unit"],
                "unit_price": _f(r["unit_price"]),
                "discount_percent": _f(r["discount_percent"]),   # PDF seragam 4 Nov 2026: kolom Diskon tabel_barang
                # 30 Sep: jumlah baris = NETO (line_total SO = neto + PPN baris). Dasar SAMA dengan
                # subtotal SO (Σ neto) -> baris Subtotal/Diskon/Ongkir/PPN di bawahnya tak menghitung
                # PPN dua kali. Tanpa PPN (grapgrap) = line_total, tak berubah.
                "line_total": _f(r["line_total"] - (r["tax_amount"] or 0)),
            }
            for r in _oi
        ]

    # Kop = muat_kop SATU sumber (nama/alamat/telepon/NPWP/logo) + is_pkp.
    from ..services.rekap_pesanan import muat_kop
    tenant_info = await muat_kop(conn, ctx["tenant_id"], "is_pkp")
    # 12 Okt 2026 (putusan pemilik): catatan "BUKAN faktur pajak" HANYA untuk tenant PKP. Sumber SAMA dengan penjaga PPN
    # faktur (pkp_guard: "Tenant".is_pkp); ketat `is True` -- tak pernah bawaan (Law-34: V154 dulu DEFAULT true).
    _catatan_pajak = tenant_info["is_pkp"] is True

    amount = _f(row["amount"]) or 0.0
    # Tanggal lunas JUJUR: bila uang muka yang TERTAUT ke proforma ini (proforma_id) sendiri menutupinya = tanggal
    # uang muka terakhir itu. Lunas dari kolam pesanan (pembayaran faktur / uang muka SO tanpa tautan) tak punya
    # satu tanggal yang benar -> None (stempel tanpa tanggal; tak mengarang).
    _tanggal_lunas = None
    _tertaut = await conn.fetchrow(
        """SELECT COALESCE(SUM(amount), 0) AS jml, MAX(deposit_date) AS tgl FROM customer_deposits
           WHERE tenant_id = $1 AND proforma_id = $2 AND status <> 'void' AND journal_id IS NOT NULL""",
        ctx["tenant_id"], row["id"],
    )
    if _tertaut and amount > 0 and float(_tertaut["jml"] or 0) >= amount and _tertaut["tgl"]:
        _tanggal_lunas = _tertaut["tgl"].isoformat()
    # Celah 1 (MASTER 28 Sep): angka ringkasan dari proforma LAIN & uang muka, rumus sama dengan plafon.
    _total_so = _f(row["order_total_amount"]) or 0.0
    _billed_before = await issued_total_for_order(conn, ctx["tenant_id"], row["sales_order_id"], exclude_id=row["id"]) \
        if row["sales_order_id"] else 0.0
    _atr = (await muat_atribusi(conn, ctx["tenant_id"], [row["sales_order_id"]]))[row["sales_order_id"]] \
        if row["sales_order_id"] else None
    _milik_ini = (_atr["per_proforma"].get(row["id"], {}) if _atr else {})
    # diterima SEBELUM tagihan ini = semua uang muka SO kecuali yang diatribusikan ke proforma INI (tautan/cocok)
    _received_before = float(_atr["diterima"] - _milik_ini.get("tertaut", 0) - _milik_ini.get("dicocokkan", 0)) \
        if _atr else 0.0
    _tak_tertagih = float(_atr["tak_tertagih"]) if _atr else 0.0
    from ..services import faktur_cetak as _fc
    _rek_cetak = await _fc.muat_rekening(conn, ctx["tenant_id"])
    proforma_data = {
        "catatan_bukan_faktur_pajak": _catatan_pajak,
        "id": str(row["id"]),
        "proforma_number": row["proforma_number"],
        "proforma_date": row["proforma_date"].isoformat()
        if row["proforma_date"]
        else None,
        "due_date": row["due_date"].isoformat() if row["due_date"] else None,
        "sales_order_number": row["order_number"],
        "sales_order_date": row["order_date"].isoformat()
        if row["order_date"]
        else None,
        "order_total_amount": _f(row["order_total_amount"]),
        # 30 Sep (pemilik, PRO-2609-0069): komposisi Nilai Pesanan dari kolom SO yang SAMA dengan detail
        # SO (tidak dihitung ulang): Subtotal (neto) -> Diskon -> Ongkos kirim -> PPN (baris + ongkir) -> Nilai.
        "order_subtotal": _f(row["order_subtotal"]),
        "order_discount": _f(row["order_discount"]),
        "order_shipping": _f(row["order_shipping"]),
        "order_tax": _f(row["order_tax"]),
        "customer_name": row["customer_name"],
        "purpose": row["purpose"],
        "percent_of_order": _f(row["percent_of_order"]),
        "amount": amount,
        # P2 (11 Okt): sama dengan serialize_proforma -- tanpa sisa negatif di PDF saat lebih bayar
        "paid_amount": float(bayar_proforma(row["amount"], paid)["paid_amount"]),
        "outstanding_amount": float(bayar_proforma(row["amount"], paid)["outstanding_amount"]),
        "excess_amount": float(bayar_proforma(row["amount"], paid)["excess_amount"]),
        # ── angka turunan untuk ringkasan kanan ──
        # Persen ditampilkan HANYA bila nilai SO > 0; tanpa penjaga itu
        # proforma tanpa SO membagi dengan nol.
        "order_items": _order_items,
        "dp_percent_display": (
            int(round(amount / _f(row["order_total_amount"]) * 100))
            if _f(row["order_total_amount"])
            else None
        ),
        # Celah 1: sisa SESUDAH tagihan ini = max(0, total - max(ditagih_sebelum + ini, diterima_sebelum)).
        # Dulu total - amount INI saja -> salah untuk PELUNASAN dan uang muka kedua.
        "billed_before": round(_billed_before, 2),
        "received_before": round(_received_before, 2),
        "remaining_after_this": (
            sisa_bisa_ditagih(_total_so, _billed_before + amount, _tak_tertagih) if _total_so else None
        ),
        # Baris "Sudah Dibayar"/"Sisa Tagihan Ini" HANYA saat proforma
        # dibayar SEBAGIAN. Belum dibayar sama sekali -> nol baris sisa.
        "is_partially_paid": bool(0 < paid < amount),
        # 1 Okt 2026 (MASTER/pemilik, pola faktur 27 Sep "Lunas: JANGAN Rp 0 sebagai angka besar"): proforma terbit
        # yang LUNAS -> angka besar = nominal tagihan + stempel LUNAS; tanggal hanya bila jujur diketahui.
        "is_paid": bool(row["status"] == "issued" and amount > 0 and paid >= amount),
        "paid_date": _tanggal_lunas,
        "currency": row["currency"],
        "terms": row["terms"],
        "notes": row["notes"],
        "payment_bank_name": row["payment_bank_name"],
        "payment_account_number": row["payment_account_number"],
        "payment_account_holder": row["payment_account_holder"],
        "rekening_pemilik_cetak": _fc.pemilik_dari(
            _rek_cetak, row["payment_bank_name"], row["payment_account_number"], row["payment_account_holder"]),
        "status": row["status"],
        # tanda DIBATALKAN pada proforma yang dibatalkan (pdf_service._tanda_batal)
        "cancelled_at": row["cancelled_at"],
        "cancelled_reason": row["cancelled_reason"],
    }
    # 12 Okt 2026 (putusan pemilik, pola SAP/NetSuite/Accurate): No. SPK/kode order = nomor INTERNAL produksi, TIDAK dicetak di dokumen konsumen.
    from ..services.pdf_service import PDFService   # PDF seragam 4 Nov 2026: tabel_barang + ringkasan bersama -> rupiah(has_cents)
    proforma_data["has_cents"] = PDFService.money_has_cents(
        *[proforma_data.get(k) for k in ("amount", "order_subtotal", "order_discount", "order_shipping", "order_tax", "order_total_amount",
                                         "paid_amount", "outstanding_amount", "received_before", "remaining_after_this")],
        *[x for i in _order_items for x in (i["unit_price"], i["line_total"])])
    return {"proforma_data": proforma_data, "tenant_info": tenant_info}


@router.get("/{proforma_id}/pdf")
async def get_proforma_pdf(
    request: Request,
    proforma_id: str,
    format: Literal["url", "inline"] = Query(
        "inline",
        description="'inline' (bawaan, perilaku lama) = byte PDF; 'url' = path relatif gateway ke PDF ini (pola Unit 2 faktur)",
    ),
):
    """PDF tagihan uang muka. BUKAN faktur pajak. Draf bertanda DRAF, batal bertanda DIBATALKAN (26 Sep 2026)."""
    try:
        ctx = get_user_context(request)
        pid = _uuid_or_404(proforma_id)
        pool = await get_pool()

        async with pool.acquire() as conn:
            row = await conn.fetchrow(SQL_PDF_PROFORMA, pid, ctx["tenant_id"])
            if not row:
                raise HTTPException(status_code=404, detail="Proforma tidak ditemukan.")
            if format == "url":
                # Pola Unit 2 (utils/pdf_url): path relatif gateway, dirender saat diunduh (izin + pagar tenant
                # berlaku tiap unduhan), tanpa salinan di MinIO, tanpa kedaluwarsa.
                from ..utils.pdf_url import respons_pdf_url
                return respons_pdf_url("proformas", pid, f"{row['proforma_number'] or 'proforma'}.pdf")

            _m = await muat_pdf_proforma(conn, ctx, row)
        proforma_data, tenant_info = _m["proforma_data"], _m["tenant_info"]

        from ..services.pdf_service import get_pdf_service

        pdf_bytes = get_pdf_service().generate_proforma_pdf(proforma_data, tenant_info)

        proforma_num = row['proforma_number'] or str(proforma_id)[:8]
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        filename = sanitize_filename(proforma_num) + ".pdf"
        return StreamingResponse(
            BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={
                "Content-Disposition": pdf_content_disposition(proforma_num),
                "Cache-Control": "no-store",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating PDF for proforma {proforma_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat PDF.")


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL PROFORMA (gelombang 3 J1b, kontrak KONTRAK-jualbeli-aksi-standar-so §2/§5/§6/§8; kunci = KUNCI-aksi-detail-per-modul
# §3, hanya jenis tulis/tulis·kilat, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail);
# isian wajib (alasan, nominal, rekening, tujuan) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_PF = ("terbit", "ubah", "batal", "koreksi")


async def aksi_tersedia_pf(conn, ctx: dict, pid) -> dict:
    """{kunci: {tersedia, alasan}} detail proforma. Penentu = _rencana_* penulis (tanpa _kunci_proforma: baca saja).
    Pemanggil TIDAK di dalam transaksi."""
    from ..services import aksi_detail as AD
    tid = ctx["tenant_id"]

    async def cur(c):
        return await c.fetchrow("SELECT * FROM proformas WHERE id = $1 AND tenant_id = $2", pid, tid)

    async def terbit(c):
        return AD.alasan_blok((await _rencana_terbit(c, ctx, await cur(c)))["blocks"], None)

    async def ubah(c):  # isi = isian
        return AD.alasan_blok((await _rencana_ubah(c, ctx, await cur(c), UpdateProformaRequest()))["blocks"], ("PROFORMA_NOT_DRAFT",))

    async def batal(c):
        return AD.alasan_blok((await _rencana_batal(c, ctx, await cur(c), None))["blocks"], None, kecuali=("CANCEL_REASON_REQUIRED",))

    async def koreksi(c):  # nominal + alasan = isian
        p = await cur(c)
        r = await _rencana_koreksi(c, ctx, p, KoreksiNominalRequest(amount=p["amount"] or 0))
        return AD.alasan_blok(r["blocks"], ("PROFORMA_NOT_ISSUED",))

    fn = {"terbit": terbit, "ubah": ubah, "batal": batal, "koreksi": koreksi}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_PF])
