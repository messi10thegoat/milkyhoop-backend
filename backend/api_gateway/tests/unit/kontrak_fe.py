"""Pembangun respons ENDPOINT BARU 9 Des lewat kode handler/penyusun ASLI + koneksi palsu. Hasilnya = STUB resmi FE
(tests/unit/kontrak_fe_20261209.json; buat ulang: python -m tests.unit.kontrak_fe > tests/unit/kontrak_fe_20261209.json)."""
import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as S
from zoneinfo import ZoneInfo

from fastapi.encoders import jsonable_encoder

from app.routers import payroll_runs as PR
from app.routers import bank_recurring as BR
from app.routers import bank_transfers as BT
from app.schemas.bank_transfers import BankTransferDetailResponse
from app.routers import laporan_kasbank as LKR
from app.services import laporan_kasbank as LK
from app.services import bankfeed_aksi as BA
from app.services import bankfeed_tebak as TB
from app.services import biaya_ekspor as BE
from app.services import gaji_riwayat as GR
from app.services import gaji_transfer as GT
from app.services import karyawan_ekspor as KE
from app.services import karyawan_impor as KI
from app.services import kasbank_berulang as KB
from app.services import kasbon_sumber as KSB
from app.services import payroll_laporan_ekspor as LE
from app.services import payroll_laporan_tahunan as LT

T = "t-uji"
U = uuid.UUID(int=1)
ID = uuid.UUID(int=2)
ID2 = uuid.UUID(int=3)
TGL = date(2026, 12, 31)
JAM = datetime(2026, 12, 1, 2, tzinfo=timezone.utc)
REQ = S(state=S(user={"tenant_id": T, "user_id": str(U)}), headers={})


class _Conn:
    def __init__(self, **jawab):
        self.j = jawab

    @asynccontextmanager
    async def transaction(self, **k):
        yield

    async def execute(self, sql, *a):
        return "OK 1"

    async def fetchval(self, sql, *a):
        return self.j.get("fetchval", lambda s, a: True)(sql, a)

    async def fetchrow(self, sql, *a):
        return self.j["fetchrow"](sql, a)

    async def fetch(self, sql, *a):
        return self.j.get("fetch", lambda s, a: [])(sql, a)


def _pool(conn):
    class _P:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    async def f():
        return _P()
    return f


@asynccontextmanager
async def _ganti(*pasangan):
    lama = [(o, n, getattr(o, n)) for o, n, _ in pasangan]
    for o, n, v in pasangan:
        setattr(o, n, v)
    try:
        yield
    finally:
        for o, n, v in lama:
            setattr(o, n, v)


async def berulang_lewati_hentikan():
    t = {"id": ID, "nama": "Sewa ruko", "bank_account_id": ID2, "payload": {"direction": "out", "amount": 5000000, "contra_account_id": str(ID), "description": "Sewa"},
         "frequency": "monthly", "interval_count": 1, "start_date": TGL, "end_date": None, "next_date": TGL, "last_date": None, "last_bank_transaction_id": None,
         "status": "active", "jumlah_dibuat": 0, "created_at": JAM}

    def baris(sql, a):
        if sql == KB.SQL_BACA_KUNCI:
            return dict(t)
        return {**t, "next_date": date(2027, 1, 31)} if "SET next_date" in sql else {**t, "status": "ended"}

    def banyak(sql, a):
        return [{"id": ID2, "account_name": "BCA"}] if sql == KB.SQL_NAMA_BANK else [{"id": ID, "name": "Beban Sewa"}] if sql == KB.SQL_NAMA_AKUN else []
    async with _ganti((BR, "get_pool", _pool(_Conn(fetchrow=baris, fetch=banyak)))):
        return {"berulang_lewati": await BR.lewati(REQ, ID, BR.Jalankan(tanggal_jadwal=TGL)), "berulang_hentikan": await BR.hentikan(REQ, ID)}


async def berulang_daftar():
    """B0 (BE5 10 Des): GET /api/bank-recurring dengan status_text + aksi_tersedia per baris (satu aktif, satu dijeda)."""
    def t(status):
        return {"id": ID, "nama": "Sewa ruko", "bank_account_id": ID2, "payload": {"direction": "out", "amount": 5000000, "contra_account_id": str(ID), "description": "Sewa"},
                "frequency": "monthly", "interval_count": 1, "start_date": TGL, "end_date": None, "next_date": TGL, "last_date": None,
                "last_bank_transaction_id": None, "status": status, "jumlah_dibuat": 0, "created_at": JAM}

    def banyak(sql, a):
        if sql == KB.SQL_NAMA_BANK:
            return [{"id": ID2, "account_name": "BCA"}]
        if sql == KB.SQL_NAMA_AKUN:
            return [{"id": ID, "name": "Beban Sewa"}]
        return [t("active"), t("paused")] if sql.startswith("SELECT " + BR.KOLOM) else []
    async with _ganti((BR, "get_pool", _pool(_Conn(fetchrow=lambda s, a: None, fetch=banyak)))):
        return {"berulang_daftar": BR.DaftarBerulang(**await BR.daftar(REQ)).model_dump()}


async def kasbank_daftar_kas():
    """B0b (10 Des): Daftar Kas dengan selisih kontrol + akun kas tanpa rekening (lewat penyusun asli + response_model router)."""
    rek = [{"id": ID, "account_name": "BCA", "account_number": "001", "bank_name": "BCA", "account_type": "bank", "currency": "IDR", "is_active": True,
            "coa_id": ID2, "account_code": "1-10200"}]
    d = LK.daftar_kas(rek, {ID2: D(500000)}, TGL, D(750000), [{"kode": "1-10300", "nama": "Kas Toko Lama", "saldo": D(250000)}])
    return {"kasbank_daftar_kas": LKR.DaftarKasOut(**d).model_dump()}


class _Baris(dict):
    """Baris palsu: kolom yang tak disebut (kueri rencana void/posting) = None."""
    def __missing__(self, k):
        return None


async def transfer_detail():
    """A12 (BE4 11 Des): GET /api/bank-transfers/{id} lewat handler ASLI + response_model — 8 medan *_text (A11) wajib ada di stub FE."""
    r = {"id": ID, "transfer_number": "TRF-2612-0001", "from_bank_id": ID, "to_bank_id": ID2, "from_account_name": "BCA", "from_account_number": "001",
         "from_bank_name": "BCA", "from_balance": D(1500000), "to_account_name": "Kas Toko", "to_account_number": None, "to_bank_name": None, "to_balance": D(250000),
         "amount": D(1000000), "fee_amount": D(6500), "total_amount": D(1006500), "dibebankan_ke": "pengirim", "fee_account_id": ID2, "fee_account_code": "6-10900",
         "fee_account_name": "Beban Administrasi Bank", "status": "posted", "transfer_date": TGL, "ref_no": None, "notes": None, "journal_id": ID,
         "journal_number": "JV-2612-0001", "from_transaction_id": None, "to_transaction_id": None, "posted_at": JAM, "posted_by": U, "voided_at": None,
         "voided_reason": None, "created_at": JAM, "updated_at": JAM, "created_by": U}
    async with _ganti((BT, "get_pool", _pool(_Conn(fetchrow=lambda s, a: _Baris(r), fetchval=lambda s, a: False)))):
        return {"transfer_detail": BankTransferDetailResponse(**await BT.get_bank_transfer(REQ, ID)).model_dump()}


async def mutasi_pisah_calon():
    m = {"id": ID, "bank_account_id": ID2, "tanggal": TGL, "keterangan": "TRSF GABUNGAN", "arah": "keluar", "nominal": D("100000.00"), "status": "untuk_ditinjau",
         "cara": None, "alasan": None, "diputus_oleh": None, "diputus_pada": None, "duplikat_dari": None, "rekonsiliasi_id": None}

    def baris(sql, a):
        if sql == BA.SQL_PECAH_INFO:
            return {"induk_id": None, "keterangan_normal": "trsf gabungan", "sidik": "s"}
        if sql == BA.SQL_PECAH_BARU:
            return {"id": uuid.UUID(int=10)}
        return m

    async def diam(*a, **k):
        return None
    body = {"bagian": [{"nominal": "97500", "keterangan": "Bayar vendor"}, {"nominal": "2500"}]}
    async with _ganti((BA, "catat_riwayat", diam), (BA, "uuid4", lambda: uuid.UUID(int=9))):
        c = _Conn(fetchrow=baris)
        r = await BA.rencana_pisah(c, T, ID2, ID, body, BA.Blok(True), False)
        pratinjau = {"success": True, "data": BA._keluaran(r, "pisah", body)}
        tulis = {"success": True, "message": r["kalimat"], "data": await BA.tulis(c, {"tenant_id": T, "user_id": str(U)}, ID2, ID, "pisah", body)}
    mutasi = {"id": ID, "tanggal": TGL, "keterangan": "TRSF PT SUMBER REJEKI", "arah": "masuk", "nominal": D("500000.00"), "status": "untuk_ditinjau"}
    kand = [{"id": "b1", "tanggal": TGL, "nominal": D("501000.00"), "arah": "masuk", "kontak_nama": "PT Sumber Rejeki", "nomor": "RCV-1", "jenis": "payment_received",
             "sumber": "RECEIVE_PAYMENT"}]
    calon = {"success": True, **await TB.calon(_Conn(fetchrow=lambda s, a: mutasi, fetch=lambda s, a: kand if "FROM bank_transactions bt" in s else []), T, ID2, ID)}
    return {"mutasi_pisah_pratinjau": pratinjau, "mutasi_pisah": tulis, "mutasi_calon": calon}


async def gaji():
    run = {"id": ID, "tenant_id": T, "payroll_number": "PAY-2027-01-001", "status": "draft", "period_start": date(2027, 1, 1), "period_end": date(2027, 1, 31)}

    async def tulis_run(conn, ctx, body):
        return run

    async def peran(conn, ctx):
        return "OWNER", []
    conn = _Conn(fetchrow=lambda s, a: {"id": ID2, "payroll_number": "PAY-2026-12-001", "payment_method": "transfer", "bank_account_id": ID},
                 fetch=lambda s, a: [{"id": ID, "is_active": True}] if "payroll_run_employees pre" in s else [{"id": ID}])
    async with _ganti((PR, "get_pool", _pool(conn)), (PR, "_tulis_run_draf", tulis_run), (PR, "_pg_filter", peran)):
        salin = await PR.salin_payroll_run(REQ, ID2, PR.SalinPayrollRequest(period_start=date(2027, 1, 1), period_end=date(2027, 1, 31)))
    r = {f"{a}_{s}": None for a in ("created", "submitted", "approved", "rejected", "posted", "voided") for s in ("at", "by")}
    r.update(created_at=JAM, created_by=U, rejection_reason=None, void_reason=None)
    bayar = [{"payment_type": "salary", "amount": 1500000, "created_at": JAM, "created_by": U, "posted_at": None, "posted_by": None, "voided_at": None,
              "voided_by": None, "void_reason": None}]
    riwayat = {"success": True, "data": GR.susun(GR.kejadian(r, bayar), {str(U): "Sinta"}, ZoneInfo("Asia/Jakarta"))}
    return {"gaji_salin": salin, "gaji_riwayat": riwayat}


async def karyawan():
    conn = _Conn(fetchrow=lambda s, a: {"id": ID}, fetch=lambda s, a: [])

    async def catat(*a):
        return None
    baris = [{"nama": "Budi", "rekening": "0012", "bank": "BCA"}, {"nama": ""}]
    r = KI.bersih(await KI.rencana(conn, T, baris, ID, None))
    pratinjau = {"success": True, "data": {**r, "payload": {"baris": baris, "pay_group_id": str(ID)}}}
    tulis = {"success": True, "message": "1 karyawan diimpor.", "data": await KI.tulis(conn, T, baris[:1], ID, None, U, catat)}
    return {"karyawan_impor_pratinjau": pratinjau, "karyawan_impor": tulis}


def berkas():
    """Judul kolom berkas ekspor (urutan = urutan di berkas)."""
    rekap = LE.tabel_rekap(LT.susun_rekap([], 2026))[0]
    return {"berkas_kolom": {"biaya": BE.KOLOM, "karyawan": KE.KOLOM, "transfer_gaji": GT.KOLOM, "rekap_gaji_tahunan": rekap,
                             "pembayaran_gaji": LE.tabel_pembayaran([], "0")[0], "templat_impor_karyawan": [j for _, j in KI.KOLOM]},
            "kode_galat": {"kasbon_sumber": KSB.KODE}}


def semua() -> dict:
    async def f():
        out = {}
        for g in (berulang_lewati_hentikan, berulang_daftar, kasbank_daftar_kas, transfer_detail, mutasi_pisah_calon, gaji, karyawan):
            out.update(await g())
        return out
    return jsonable_encoder({**asyncio.run(f()), **berkas()})


if __name__ == "__main__":
    print("@@KONTRAK@@")
    print(json.dumps(semua(), ensure_ascii=False, indent=1, sort_keys=True))
