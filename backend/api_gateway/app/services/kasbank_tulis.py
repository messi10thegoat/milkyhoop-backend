"""B8 Kas & Bank TULIS: penentu BERSAMA pratinjau dan tulis untuk Uang Masuk/Keluar manual, hitung fisik (penyesuaian), dan
transfer (buat + posting). Pratinjau = penentu yang sama di transaksi READ ONLY (NOL tulisan); tulis = blok pertama dilempar (Blok).

Putusan pemilik LANGSUNG di sesi BACKEND, 6 Nov 2026:
1. Uang keluar/transfer yang membuat saldo KAS (cash/petty_cash) minus -> DITOLAK (KAS_MINUS) + tawaran hitung fisik.
   Bank/e-wallet boleh minus pada Uang Keluar manual. Posting transfer dan penyesuaian tetap menolak saldo minus seperti dulu.
2. Hitung fisik: pengguna mengetik JUMLAH FISIK; server menghitung selisih terhadap saldo jurnal per tanggal penyesuaian.
3. X-Idempotency-Key opsional (services/idem_buat) -- dipasang di rute, bukan di sini.
Saldo = SUM(debit) - SUM(credit) jurnal POSTED pada coa_id rekening (Law 1/16), tenant eksplisit (Law 24).

K1 kas-negatif (6 Nov 2026, putusan pemilik LANGSUNG di sesi BACKEND2 + lingkup MASTER, pola Accurate "kas tidak boleh minus" untuk
dokumen KAS KELUAR; void/koreksi tidak dikunci, pola NetSuite/SAP): SATU aturan untuk Uang Keluar, transfer, biaya, bayar tagihan,
uang muka vendor, refund nota kredit, refund uang muka pelanggan. Tulis = kunci advisory per CoA kas (kunci_kas, `KAS_KELUAR:{tenant}:
{coa}`) SEBELUM saldo dibaca -> dua kas keluar serentak tak bisa sama-sama lolos. Pratinjau tanpa kunci."""
import uuid as uuid_module
from contextvars import ContextVar
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException

from . import teks_galat as tg
from . import pagar_adjustment
from .bayar_keluar_rencana import Blok, periode_terbuka
from .jaga_rekonsiliasi import tolak_void_baris_bila_terekonsiliasi, tolak_void_bila_terekonsiliasi
from .pagar_uang_muka import tolak_akun_lawan_bank
from .role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
from ..utils.tanggal_tenant import tanggal_dokumen

TIPE_KAS = ("cash", "petty_cash")
SEN = Decimal("0.01")

SQL_AKUN = """SELECT ba.id, ba.account_name, ba.account_type, ba.coa_id, ba.is_active,
       COALESCE((SELECT SUM(jl.debit) - SUM(jl.credit) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                 WHERE jl.account_id = ba.coa_id AND is_effective_journal(je.id) AND je.tenant_id = ba.tenant_id
                   AND ($3::date IS NULL OR je.journal_date <= $3::date)), 0) AS saldo
FROM bank_accounts ba WHERE ba.id = $1 AND ba.tenant_id = $2"""


def _d(x) -> Decimal:
    return Decimal(str(x or 0))


def _uuid(bl: Blok, x, code: str, pesan: str):
    try:
        return UUID(str(x))
    except (ValueError, TypeError):
        bl.galat(code, 400, pesan)
        return None


async def akun(conn, tid: str, ba_id, per_tanggal=None):
    """Rekening + saldo jurnal (per_tanggal None = semua tanggal)."""
    return await conn.fetchrow(SQL_AKUN, ba_id, tid, per_tanggal)


SQL_REKENING_DARI_COA = "SELECT 1 AS ada FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2 LIMIT 1"
SQL_AKUN_COA = SQL_AKUN.replace("WHERE ba.id = $1 AND ba.tenant_id = $2", "WHERE ba.coa_id = $1 AND ba.tenant_id = $2 AND ba.is_active = true")


async def kunci_kas(conn, tid: str, coa_id) -> None:
    """K1: kunci transaksi per CoA kas/bank (Law 13) -- SEMUA jalur kas keluar memakai kunci ini SEBELUM membaca saldo."""
    if coa_id:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"KAS_KELUAR:{tid}:{coa_id}")


SQL_TANDAI_VOID = """UPDATE bank_transactions SET status = 'VOIDED', voided_by = $2, voided_at = NOW(), void_reason = $3
                     WHERE tenant_id = $1 AND status <> 'VOIDED' AND """


async def tandai_baris_void(conn, tid: str, user_id, alasan: str, *, tx_id=None, referensi: tuple = None) -> str:
    """ROW (n): SATU penanda baris mutasi bank batal -- status VOIDED (CHECK V110) + aktor + waktu + alasan -- untuk void manual
    (kasbank_v2), void biaya, dan void transfer. Per baris (`tx_id`) atau per dokumen asal (`referensi` = (reference_type, id)).
    Dulu UPDATE disalin tiga kali; void transfer tak mengisi aktor dan alasan."""
    if tx_id is not None:
        return await conn.execute(SQL_TANDAI_VOID + "id = $4", tid, user_id, alasan, tx_id)
    jenis, ref_id = referensi
    return await conn.execute(SQL_TANDAI_VOID + "reference_type = $4 AND reference_id = $5", tid, user_id, alasan, jenis, ref_id)


async def tolak_kas_minus_coa(conn, tid: str, coa_id, keluar, bl: Blok = None, kunci: bool = None) -> list:
    """Aturan kas minus untuk jalur yang hanya tahu CoA kredit (biaya, bayar tagihan, uang muka vendor, refund NK/UM). Tanpa bl = tulis
    (melempar KAS_MINUS); dengan Blok(True) = pratinjau (blok dikumpulkan). CoA bukan rekening kas -> tak ada blok.
    kunci (bawaan: tulis) -> kunci_kas DULU, baru saldo dibaca."""
    bl = bl or Blok(False)
    if (not bl.pratinjau) if kunci is None else kunci:
        await kunci_kas(conn, tid, coa_id)
    a = await conn.fetchrow(SQL_AKUN_COA, coa_id, tid, None) if coa_id else None
    if a:
        _kas_minus(bl, a, _d(keluar), await minus_izin(conn, tid))
    return bl.daftar


async def tolak_kas_minus_baris(conn, tid: str, baris, bl: Blok = None, kunci: bool = None) -> list:
    """K1: kas keluar dari RENCANA baris jurnal [(akun, debit, kredit, ...)] -- bersih (kredit - debit) per CoA > 0 diperiksa; urutan CoA
    tetap (kunci tanpa deadlock). Satu penentu untuk pratinjau dan penulis jalur yang sudah punya baris jurnal."""
    bl = bl or Blok(False)
    bersih, asli = {}, {}
    for b in baris or []:
        if b[0]:
            k = str(b[0])
            asli[k] = b[0]
            bersih[k] = bersih.get(k, Decimal(0)) + _d(b[2]) - _d(b[1])
    for k in sorted(bersih):
        if bersih[k] > 0:
            await tolak_kas_minus_coa(conn, tid, asli[k], bersih[k], bl, kunci)
    return bl.daftar


FLAG_BIAYA_TRANSFER = "kasbank_biaya_transfer_v1"


async def biaya_transfer_aktif(conn, tid: str) -> bool:
    """Unit 1 BE4: flag per tenant (tenant_features, tanpa migrasi kode; kolom dibebankan_ke = V538 menunggu window). NYALA = 'Dibebankan ke' + pilih akun beban."""
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG_BIAYA_TRANSFER)) is True


async def hitung_transfer(conn, tid: str, body, bl: Blok) -> dict:
    """SATU penentu angka transfer (pratinjau + penulis). Flag MATI/field kosong = rumus LAMA persis (amount, fee, total=amount+fee).
    Dibebankan ke TUJUAN: pengirim membayar G=body.amount, tujuan menerima G-biaya, biaya = beban. Disimpan sebagai amount=G-biaya, fee=biaya, total=G,
    sehingga jurnal (Dr tujuan amount, Dr beban fee, Cr asal total), bank_transactions, void, dan laporan TIDAK BERUBAH."""
    gross, fee = int(body.amount), int(body.fee_amount)
    hasil = {"amount": gross, "fee_amount": fee, "total_amount": gross + fee, "dibebankan_ke": None, "fee_account_id": None}
    dk, fa = getattr(body, "dibebankan_ke", None), getattr(body, "fee_account_id", None)
    if dk is None and fa is None:
        return hasil
    if not await biaya_transfer_aktif(conn, tid):
        bl.galat("FITUR_BIAYA_TRANSFER_MATI", 400, "Pilihan 'Dibebankan ke' dan akun beban biaya transfer belum aktif untuk usaha ini.")
        return hasil
    dk = dk or "pengirim"
    hasil["dibebankan_ke"] = dk
    if dk == "tujuan":
        if fee <= 0:
            bl.galat("BIAYA_TRANSFER_KOSONG", 400, "Dibebankan ke tujuan butuh biaya transfer lebih dari nol.")
        elif fee >= gross:
            bl.galat("BIAYA_TRANSFER_MELEBIHI_JUMLAH", 400, "Biaya transfer harus lebih kecil dari jumlah transfer bila dibebankan ke tujuan.")
        else:
            hasil.update(amount=gross - fee, total_amount=gross)
    if fa is not None:
        if fee <= 0:
            bl.galat("AKUN_BIAYA_TANPA_BIAYA", 400, "Akun beban hanya dipilih bila ada biaya transfer.")
            return hasil
        i = _uuid(bl, fa, "AKUN_BIAYA_TIDAK_SAH", "Akun beban biaya transfer tidak valid.")
        c = await conn.fetchrow("SELECT id, account_type, is_header FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", i, tid) if i else None
        if i and not c:
            bl.galat("AKUN_BIAYA_TIDAK_DITEMUKAN", 400, "Akun beban biaya transfer tidak ditemukan.")
        elif c and (c["account_type"] not in ("EXPENSE", "OTHER_EXPENSE") or c["is_header"]):
            bl.galat("AKUN_BIAYA_BUKAN_BEBAN", 400, "Biaya transfer harus dibebankan ke akun beban (bukan akun induk/non-beban).")
        elif c:
            hasil["fee_account_id"] = c["id"]
    return hasil


FLAG_MINUS_IZIN = "kasbank_saldo_minus_izin_v1"
PERINGATAN_REQ: ContextVar = ContextVar("kasbank_peringatan_req", default=None)  # butir 26 fase 2: pengumpul per-REQUEST (diset middleware pratinjau)


async def minus_izin(conn, tid: str) -> bool:
    """Butir 26: flag per tenant (tenant_features, tanpa migrasi). NYALA = ikut Accurate: tak ada akun kas/bank yang diblok karena saldo, hanya peringatan."""
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG_MINUS_IZIN)) is True


def _kas_minus(bl: Blok, a, keluar: Decimal, izin: bool = False) -> None:
    """SATU penentu saldo untuk semua jalur kas/bank keluar. Saldo sesudah >= 0 = tak ada apa-apa. Minus:
    kas (cash/petty_cash) dan flag MATI -> blok KAS_MINUS (putusan 6 Nov: kas fisik tak mungkin minus; tawarkan hitung fisik);
    selain itu (bank/e-wallet = overdraft B8, atau flag NYALA = pola Accurate) -> PERINGATAN SALDO_MINUS 'saldo akan Rp -X'."""
    sesudah = _d(a["saldo"]) - keluar
    if sesudah >= 0:
        return
    if a["account_type"] in TIPE_KAS and not izin:
        bl.galat("KAS_MINUS", 400, f"Saldo {a['account_name']} sekarang {tg.rp(a['saldo'])}, tidak cukup untuk {tg.rp(keluar)}; "
                                   "kas tidak bisa minus. Bila uang di laci berbeda dengan catatan, hitung fisik kas dulu.")
    else:
        w = {"code": "SALDO_MINUS", "message": f"Saldo {a['account_name']} akan menjadi {tg.rp(sesudah)}."}
        bl.peringatan.append(w)
        kol = PERINGATAN_REQ.get()
        if kol is not None and w not in kol:  # fase 2: semua jalur pratinjau (bayar, biaya, uang muka, refund, kasbon...) disuntik middleware
            kol.append(w)


def _saldo(a, gerak: Decimal) -> dict:
    return {"bank_account_id": str(a["id"]), "account_name": a["account_name"], "sebelum": _d(a["saldo"]),
            "sesudah": _d(a["saldo"]) + gerak}


async def cek_akun_lawan(conn, tid: str, bl: Blok, a, lawan_mentah):
    """Penentu SATU untuk akun lawan Uang Masuk/Keluar (dipakai jalur tunggal DAN tiap baris C1). -> (uuid lawan | None)."""
    lawan = _uuid(bl, lawan_mentah, "AKUN_LAWAN_TIDAK_SAH", "Akun lawan tidak valid.")
    c = await conn.fetchrow("SELECT id, account_type FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", lawan, tid) if lawan else None
    if lawan and not c:
        bl.galat("AKUN_LAWAN_TIDAK_DITEMUKAN", 400, "Akun lawan tidak ditemukan.")
    if c:
        if c["account_type"] in ("RECEIVABLE", "PAYABLE"):
            bl.galat("AKUN_LAWAN_PIUTANG_HUTANG", 400, "Gunakan modul Terima Pembayaran untuk piutang, atau Bayar Tagihan untuk hutang. (Law 29)")
        await bl.coba("AKUN_LAWAN_UANG_MUKA", tolak_akun_lawan_bank(conn, tid, c["id"]))
        # Dr X / Cr X pada akun yang sama seimbang TAPI ekonomis nol -> bank_transaction tanpa gerak saldo (kasus MT-C4057F2C).
        if str(c["id"]) == str(a["coa_id"]):
            bl.galat("AKUN_LAWAN_SAMA", 400, "Akun lawan tidak boleh sama dengan rekening ini. Pilih akun lawan, misalnya Modal Pemilik.")
        elif await conn.fetchrow(SQL_REKENING_DARI_COA, c["id"], tid):
            # Mutasi hanya memuat baris bank_transactions rekening itu: lawan kas/bank = kas pindah tanpa baris di rekening lawan
            # (saldo header ≠ Mutasi; kasus grapgrap 22 Nov: setoran modal kas dicatat dua kali). Pola Accurate: pindah kas = Transfer.
            bl.galat("AKUN_LAWAN_REKENING_KAS_BANK", 422, "Akun lawan adalah rekening kas/bank — pakai Transfer.")
    return lawan


BATAS_NOMINAL_KECIL = Decimal(100)


def _peringatan_kecil(bl: Blok, hasil: dict, pratinjau: bool) -> dict:
    """Pratinjau Uang Masuk/Keluar: nominal (gerak saldo rekening) di bawah Rp 100 -> PERINGATAN (bukan blok); jalur tulis tak berubah."""
    if pratinjau and hasil["saldo"]:
        gerak = abs(hasil["saldo"][0]["sesudah"] - hasil["saldo"][0]["sebelum"])
        if 0 < gerak < BATAS_NOMINAL_KECIL:
            bl.peringatan.append({"code": "NOMINAL_SANGAT_KECIL", "message": "Nominal sangat kecil, benar?"})
    return hasil


async def rencana_tx_manual(conn, tid: str, ba_id, body, pratinjau: bool) -> dict:
    """POST /{id}/transactions (+/preview). Urutan blok = urutan pemeriksaan lama; KAS_MINUS (baru) terakhir."""
    bl = Blok(pratinjau)
    hasil = {"blocks": bl.daftar, "peringatan": bl.peringatan, "akun": None, "baris": [], "saldo": []}
    a = await akun(conn, tid, ba_id)
    if not a:
        bl.galat("REKENING_TIDAK_DITEMUKAN", 404, "Akun tidak ditemukan di usaha ini.")
        return hasil
    hasil["akun"] = a
    if not a["is_active"]:
        bl.galat("REKENING_NONAKTIF", 400, "Akun ini nonaktif.")
    if body.direction not in ("in", "out"):
        bl.galat("ARAH_TIDAK_SAH", 400, "Arah harus 'in' (uang masuk) atau 'out' (uang keluar).")
    if getattr(body, "baris", None):     # C1 (flag kasbank_multibaris_v1): beberapa baris akun + pajak -- jalur tunggal di bawah tak berubah
        from . import kasbank_multibaris as KM
        return _peringatan_kecil(bl, await KM.rencana(conn, tid, ba_id, body, pratinjau, bl, hasil, a), pratinjau)
    lawan = await cek_akun_lawan(conn, tid, bl, a, body.contra_account_id)
    await periode_terbuka(conn, tid, body.transaction_date, bl)
    from . import kasbank_kunci_rekon as KK  # C3 (flag kasbank_kunci_rekon_v1): tanggal <= rekon selesai terakhir = blok REKON_TERKUNCI (SESUDAH pagar lama: urutan galat tak bergeser)
    await KK.tolak_bila_terkunci(conn, tid, a, body.transaction_date, bl)
    jumlah = _d(body.amount)
    if body.direction == "out":
        if not pratinjau:  # K1: kunci per CoA lalu saldo dibaca ULANG (dibaca di atas tanpa kunci)
            await kunci_kas(conn, tid, a["coa_id"])
            a = await akun(conn, tid, ba_id)
        _kas_minus(bl, a, jumlah, await minus_izin(conn, tid))
    masuk = body.direction == "in"
    bank, lwn = (a["coa_id"], jumlah, Decimal(0), body.description), (lawan, Decimal(0), jumlah, body.description)
    hasil["baris"] = [bank, lwn] if masuk else [(lawan, jumlah, Decimal(0), body.description), (a["coa_id"], Decimal(0), jumlah, body.description)]
    hasil["saldo"] = [_saldo(a, jumlah if masuk else -jumlah)]
    return _peringatan_kecil(bl, hasil, pratinjau)


FLAG_FISIK_KAS = "kasbank_hitung_fisik_kas_v1"
ALASAN_BUKAN_KAS = "Untuk rekening bank gunakan Rekonsiliasi."


async def bukan_kas_ditolak(conn, tid: str, account_type) -> bool:
    """Flag NYALA: hitung fisik hanya untuk akun kas (TIPE_KAS). Flag mati = perilaku lama (kueri flag hanya untuk non-kas)."""
    if account_type in TIPE_KAS:
        return False
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)",
                                tid, FLAG_FISIK_KAS)) is True


async def rencana_hitung_fisik(conn, tid: str, ba_id, body, pratinjau: bool) -> dict:
    """POST /{id}/adjust (+/preview). jumlah_fisik (putusan 2) -> selisih = fisik - saldo jurnal s.d. adjustment_date;
    adjustment_amount (bentuk lama) -> selisih apa adanya terhadap saldo semua tanggal."""
    bl = Blok(pratinjau)
    hasil = {"blocks": bl.daftar, "akun": None, "baris": [], "saldo": [], "selisih": Decimal(0), "akun_penyesuaian": None}
    fisik = getattr(body, "jumlah_fisik", None)
    a = await akun(conn, tid, ba_id, body.adjustment_date if fisik is not None else None)
    if not a:
        bl.galat("REKENING_TIDAK_DITEMUKAN", 404, "Akun tidak ditemukan di usaha ini.")
        return hasil
    hasil["akun"] = a
    if not a["is_active"]:
        bl.galat("REKENING_NONAKTIF", 400, "Rekening nonaktif tidak bisa disesuaikan.")
    if fisik is not None and await bukan_kas_ditolak(conn, tid, a["account_type"]):   # adjustment_amount (bentuk lama) tak diubah
        bl.galat("REKENING_BUKAN_KAS", 400, ALASAN_BUKAN_KAS)
        return hasil
    selisih = _d(fisik) - _d(a["saldo"]) if fisik is not None else _d(body.adjustment_amount)
    hasil["selisih"] = selisih
    if selisih == 0:
        bl.galat("SELISIH_NOL", 400, "Uang fisik sama dengan saldo catatan; tidak ada yang perlu disesuaikan."
                 if fisik is not None else "Selisih penyesuaian tidak boleh nol.")
        return hasil
    if _d(a["saldo"]) + selisih < 0:
        bl.galat("SALDO_MINUS", 400, f"Penyesuaian membuat saldo {a['account_name']} minus ({tg.rp(_d(a['saldo']) + selisih)}).")
    await periode_terbuka(conn, tid, body.adjustment_date, bl)
    peran = AccountRole.BANK_ADJUSTMENT_GAIN if selisih > 0 else AccountRole.BANK_ADJUSTMENT_LOSS
    try:
        adj = await resolve_account_id_by_role(conn, tid, peran)
    except AccountRoleUnmappedError:
        bl.galat("AKUN_PENYESUAIAN_BELUM_DIATUR", 400, "Akun penyesuaian saldo (selisih lebih/kurang) belum diatur untuk usaha ini. "
                                                       "Atur akun Pendapatan/Beban Lain-lain dulu.")
        return hasil
    hasil["akun_penyesuaian"] = adj
    n, alasan = abs(selisih), body.reason
    # Rekening di satu sisi, akun peran penyesuaian di sisi lain -- tak pernah akun yang sama (test_ii_adjust_never_net_zero_same_account).
    hasil["baris"] = ([(a["coa_id"], n, Decimal(0), f"Penyesuaian Saldo - {alasan}"), (adj, Decimal(0), n, f"Koreksi Saldo (selisih lebih) - {alasan}")]
                      if selisih > 0 else
                      [(adj, n, Decimal(0), f"Koreksi Saldo (selisih kurang) - {alasan}"), (a["coa_id"], Decimal(0), n, f"Penyesuaian Saldo - {alasan}")])
    hasil["saldo"] = [_saldo(a, selisih)]
    return hasil


def keterangan_transfer(t, arah: str) -> str:
    """BUG-083: keterangan ketikan pengguna (bank_transfers.notes) bila ada, selain itu teks bawaan per arah. Satu penentu untuk memo baris
    jurnal (mutasi B2) dan deskripsi bank_transactions (mutasi lama); data lama dibaca lewat COALESCE notes di pembacanya."""
    ket = (t.get("notes") or "").strip()
    if ket:
        return ket
    return f"Transfer masuk dari {t['from_name']}" if arah == "masuk" else f"Transfer keluar ke {t['to_name']}"


async def rencana_posting_transfer(conn, tid: str, t, bl: Blok) -> dict:
    """Posting transfer dari baris t (bank_transfers + nama/coa/saldo/tipe rekening asal). Dipakai _post_transfer dan pratinjau."""
    hasil = {"baris": [], "saldo": [], "akun_biaya": None}
    if t["status"] != "draft":
        bl.galat("TRANSFER_BUKAN_DRAF", 400, f"Transfer berstatus '{t['status']}' tidak bisa diposting.")
    from . import kasbank_kunci_rekon as KK  # C3: posting draf bertanggal di periode terkunci (asal DAN tujuan)
    for _id, _nm in ((t["from_bank_id"], t["from_name"]), (t["to_bank_id"], t["to_name"])):
        await KK.tolak_bila_terkunci(conn, tid, {"id": _id, "account_name": _nm}, t["transfer_date"], bl)
    total, jumlah, biaya = _d(t["total_amount"]), _d(t["amount"]), _d(t["fee_amount"])
    asal = {"id": t["from_bank_id"], "account_name": t["from_name"], "account_type": t["from_type"], "saldo": t["from_balance"]}
    if not bl.pratinjau:  # K1: kunci per CoA sumber lalu saldo dibaca ULANG (t dibaca pemanggil tanpa kunci)
        await kunci_kas(conn, tid, t["from_coa_id"])
        segar = await akun(conn, tid, t["from_bank_id"])
        if segar:
            asal["saldo"] = segar["saldo"]
    izin = await minus_izin(conn, tid)
    if izin or t["from_type"] in TIPE_KAS:
        _kas_minus(bl, asal, total, izin)   # butir 26: SATU penentu (kas MATI = blok KAS_MINUS; NYALA = hanya peringatan, ikut Accurate)
    elif _d(asal["saldo"]) < total:         # flag MATI: transfer dari BANK tetap diblok PERSIS perilaku LIVE (MASTER 3 Des: tenant nyata tak berubah)
        bl.galat("SALDO_TIDAK_CUKUP", 400, f"Saldo {t['from_name']} {tg.rp(asal['saldo'])} tidak cukup untuk {tg.rp(total)}.")
    await periode_terbuka(conn, tid, t["transfer_date"], bl)
    if biaya > 0 and t.get("fee_account_id"):   # Unit 1 BE4: akun beban pilihan pengguna (terisi saat dibuat bila flag nyala; draf lama NULL -> peran)
        hasil["akun_biaya"] = t["fee_account_id"]
    elif biaya > 0:
        try:
            hasil["akun_biaya"] = await resolve_account_id_by_role(conn, tid, AccountRole.BANK_FEE)
        except AccountRoleUnmappedError:
            bl.galat("AKUN_BIAYA_TRANSFER_BELUM_DIATUR", 400, "Akun biaya transfer bank belum diatur untuk usaha ini.")
    hasil["baris"] = [(t["to_coa_id"], jumlah, Decimal(0), keterangan_transfer(t, "masuk"))]
    if biaya > 0 and hasil["akun_biaya"]:
        hasil["baris"].append((hasil["akun_biaya"], biaya, Decimal(0), f"Biaya transfer - {t['transfer_number']}"))
    hasil["baris"].append((t["from_coa_id"], Decimal(0), total, keterangan_transfer(t, "keluar")))
    tujuan_saldo = t.get("to_balance")
    hasil["saldo"] = [_saldo(asal, -total)] + ([_saldo({"id": t["to_bank_id"], "account_name": t["to_name"], "saldo": tujuan_saldo}, jumlah)]
                                               if tujuan_saldo is not None else [])
    return hasil


SQL_TRANSFER_POSTING = """SELECT bt.*, fb.account_name AS from_name, fb.coa_id AS from_coa_id, fb.account_type AS from_type,
       COALESCE((SELECT SUM(jl.debit) - SUM(jl.credit) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                 WHERE jl.account_id = fb.coa_id AND is_effective_journal(je.id) AND je.tenant_id = bt.tenant_id), 0) AS from_balance,
       tb.account_name AS to_name, tb.coa_id AS to_coa_id,
       COALESCE((SELECT SUM(jl.debit) - SUM(jl.credit) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                 WHERE jl.account_id = tb.coa_id AND is_effective_journal(je.id) AND je.tenant_id = bt.tenant_id), 0) AS to_balance
FROM bank_transfers bt
LEFT JOIN bank_accounts fb ON bt.from_bank_id = fb.id
LEFT JOIN bank_accounts tb ON bt.to_bank_id = tb.id
WHERE bt.id = $1 AND bt.tenant_id = $2"""


async def rencana_posting_transfer_id(conn, tid: str, transfer_id) -> dict:
    """POST /bank-transfers/{id}/post/preview: baris SAMA dengan _post_transfer (SQL_TRANSFER_POSTING) + penentu posting."""
    bl = Blok(True)
    t = await conn.fetchrow(SQL_TRANSFER_POSTING, transfer_id, tid)
    if not t:
        bl.galat("TRANSFER_TIDAK_DITEMUKAN", 404, "Transfer tidak ditemukan di usaha ini.")
        return {"blocks": bl.daftar, "baris": [], "saldo": []}
    from . import kasbank_persetujuan as KP  # C6a: blok persetujuan di pratinjau posting
    await KP.pagar_posting(conn, tid, transfer_id, t["amount"], bl)
    return {"blocks": bl.daftar, "peringatan": bl.peringatan, **await rencana_posting_transfer(conn, tid, t, bl)}


async def rencana_buat_transfer(conn, tid: str, body, pratinjau: bool) -> dict:
    """POST /bank-transfers (+/preview): rekening asal/tujuan milik tenant + aktif; auto_post -> penentu posting juga (blok ikut)."""
    bl = Blok(pratinjau)
    hasil = {"blocks": bl.daftar, "peringatan": bl.peringatan, "asal": None, "tujuan": None, "baris": [], "saldo": []}
    i_asal = _uuid(bl, body.from_bank_id, "REKENING_ASAL_TIDAK_DITEMUKAN", "Rekening asal tidak ditemukan.")
    f = await akun(conn, tid, i_asal) if i_asal else None
    if i_asal and not f:
        bl.galat("REKENING_ASAL_TIDAK_DITEMUKAN", 400, "Rekening asal tidak ditemukan.")
    elif f and not f["is_active"]:
        bl.galat("REKENING_ASAL_NONAKTIF", 400, "Rekening asal nonaktif.")
    i_tujuan = _uuid(bl, body.to_bank_id, "REKENING_TUJUAN_TIDAK_DITEMUKAN", "Rekening tujuan tidak ditemukan.")
    t = await akun(conn, tid, i_tujuan) if i_tujuan else None
    if i_tujuan and not t:
        bl.galat("REKENING_TUJUAN_TIDAK_DITEMUKAN", 400, "Rekening tujuan tidak ditemukan.")
    elif t and not t["is_active"]:
        bl.galat("REKENING_TUJUAN_NONAKTIF", 400, "Rekening tujuan nonaktif.")
    hasil["asal"], hasil["tujuan"] = f, t
    if not (f and t):
        return hasil
    hit = await hitung_transfer(conn, tid, body, bl)
    baris = {"status": "draft", "amount": hit["amount"], "fee_amount": hit["fee_amount"], "total_amount": hit["total_amount"], "fee_account_id": hit["fee_account_id"],
             "transfer_date": body.transfer_date, "transfer_number": "(nomor terbit saat disimpan)", "from_bank_id": f["id"],
             "from_name": f["account_name"], "from_type": f["account_type"], "from_balance": f["saldo"], "from_coa_id": f["coa_id"],
             "to_bank_id": t["id"], "to_name": t["account_name"], "to_coa_id": t["coa_id"], "to_balance": t["saldo"], "notes": body.notes}
    # Draf tanpa auto_post tak menggerakkan saldo -> pemeriksaan posting hanya bila auto_post; jurnal tetap ditampilkan.
    p = await rencana_posting_transfer(conn, tid, baris, bl if body.auto_post else Blok(True))
    hasil["baris"], hasil["saldo"] = p["baris"], p["saldo"]
    return hasil


# ---------------------------------------------------------------- BATAL (void) -- Kas&Bank standar SO, 9 Nov 2026
# Penentu BERSAMA pratinjau /void/preview dan tulis /void (mutasi manual + transfer). Urutan blok = urutan pemeriksaan lama.
# K3 (lingkup MASTER 6 Nov): void/koreksi TIDAK dikunci saldo -- saldo[].minus hanya isyarat, bukan blok. Tanpa aturan uang baru.

# Mutasi manual SAH (daftar /api/bank-transactions == yang boleh di-void manual): asal MANUAL, tanpa dokumen rujukan, jurnalnya milik
# baris itu sendiri. SATU predikat SQL untuk daftar (kasbank_daftar) dan void (dulu `asal_sah` Python di kasbank_v2).
ASAL_MANUAL = ("(bt.origin_type = 'MANUAL' AND bt.reference_type IS NULL AND bt.reference_id IS NULL AND EXISTS ("
               "SELECT 1 FROM journal_entries ja WHERE ja.id = bt.journal_id AND ja.tenant_id = bt.tenant_id "
               "AND ja.source_type = 'BANK_TRANSACTION' AND ja.source_id = bt.id))")

# Void penyesuaian Hitung fisik (8 Des, pola Accurate): hanya tenant ber-flag; predikat batal = mutasi manual ATAU penyesuaian itu
ASAL_PENYESUAIAN = ("(bt.transaction_type = 'adjustment' AND bt.reference_type = 'adjustment' AND EXISTS (SELECT 1 FROM journal_entries jp "
                    "WHERE jp.id = bt.journal_id AND jp.tenant_id = bt.tenant_id AND jp.source_type = 'ADJUSTMENT' AND jp.source_id = bt.bank_account_id) "
                    "AND EXISTS (SELECT 1 FROM tenant_features tf WHERE tf.tenant_id = bt.tenant_id AND tf.feature = 'kasbank_hitung_fisik_kas_v1' AND tf.enabled))")
ASAL_BATAL = f"({ASAL_MANUAL} OR {ASAL_PENYESUAIAN})"

SQL_MUTASI_VOID = f"""SELECT bt.*, ba.coa_id AS bank_coa_id, {ASAL_BATAL} AS asal_sah
FROM bank_transactions bt JOIN bank_accounts ba ON ba.id = bt.bank_account_id AND ba.tenant_id = bt.tenant_id
WHERE bt.id = $1 AND bt.tenant_id = $2"""


async def _coba_rekon(bl: Blok, conn, tid: str, source_id) -> None:
    """Penjaga rekonsiliasi (409, detail {code, message}); pratinjau -> blok berkode SAMA, tulis -> lempar apa adanya."""
    try:
        await tolak_void_bila_terekonsiliasi(conn, tid, source_id)
    except HTTPException as e:
        if not bl.pratinjau:
            raise
        d = e.detail if isinstance(e.detail, dict) else {"code": "TEREKONSILIASI", "message": str(e.detail)}
        bl.daftar.append({"code": d.get("code"), "message": d.get("message"), "status": e.status_code})


async def _coba_rekon_baris(bl: Blok, conn, tid: str, bt_id) -> None:
    """_coba_rekon untuk penyesuaian hitung fisik (jurnalnya tak bersumber baris)."""
    try:
        await tolak_void_baris_bila_terekonsiliasi(conn, tid, bt_id)
    except HTTPException as e:
        if not bl.pratinjau:
            raise
        bl.daftar.append({"code": e.detail.get("code"), "message": e.detail.get("message"), "status": e.status_code})


def penyesuaian(tx) -> bool:
    return tx["transaction_type"] == "adjustment" and tx.get("reference_type") == "adjustment"


def _balik(lines) -> list:
    """Baris jurnal pembalik: debit <-> kredit, memo "Reversal - …" (sama dengan tulis lama)."""
    return [(x["account_id"], _d(x["credit"]), _d(x["debit"]), f"Reversal - {x['memo'] or ''}") for x in lines]


async def rencana_void_manual(conn, tid: str, tx_id, alasan, bl: Blok, kunci: bool = False) -> dict:
    """POST /api/bank-transactions/{id}/void (+/preview). kunci=True (tulis) -> FOR UPDATE baris + jurnal (pratinjau READ ONLY tanpa)."""
    hasil = {"blocks": bl.daftar, "baris": [], "saldo": [], "tx": None, "je": None, "jumlah": Decimal(0)}
    await _coba_rekon(bl, conn, tid, tx_id)
    tx = await conn.fetchrow(SQL_MUTASI_VOID + (" FOR UPDATE OF bt" if kunci else ""), tx_id, tid)
    if not tx:
        bl.galat("MUTASI_TIDAK_DITEMUKAN", 404, "Mutasi tidak ditemukan di usaha ini.")
        return hasil
    je = await conn.fetchrow("SELECT id, journal_number, source_type, source_id, reversed_by_id FROM journal_entries "
                             "WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""), tx["journal_id"], tid) if tx["journal_id"] else None
    hasil["tx"], hasil["je"] = tx, je
    if not tx["asal_sah"] or je is None:
        bl.galat("BUKAN_MUTASI_MANUAL", 400, "Transaksi ini dibuat oleh modul lain. Batalkan dari dokumen asalnya.")
        return hasil
    if tx["status"] == "VOIDED":
        bl.galat("MUTASI_SUDAH_DIBATALKAN", 400, "Mutasi ini sudah dibatalkan.")
        return hasil
    if tx["transaction_type"] == "opening":
        bl.galat("SALDO_AWAL", 400, "Saldo awal tidak bisa di-void. Gunakan Edit Akun untuk mengubah saldo awal.")
        return hasil
    if penyesuaian(tx):
        await _coba_rekon_baris(bl, conn, tid, tx_id)
    if tx["reconciliation_status"] == "RECONCILED" and not any(b["code"] == "BANK_TX_RECONCILED" for b in bl.daftar):  # satu sebab, satu blok
        bl.galat("TEREKONSILIASI", 400, "Mutasi yang sudah direkonsiliasi tidak bisa dibatalkan.")
    await periode_terbuka(conn, tid, tx["transaction_date"], bl)
    hari_ini = await tanggal_dokumen(conn, tid)  # t10-tanggal-bisnis: jurnal pembalik bertanggal hari ini
    await periode_terbuka(conn, tid, hari_ini, bl)
    if je["reversed_by_id"]:
        bl.galat("JURNAL_SUDAH_DIBALIK", 409, "Jurnal mutasi ini sudah dibalik.")
    lines = await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", je["id"])
    if not lines:
        bl.galat("JURNAL_TANPA_BARIS", 500, "Baris jurnal mutasi ini tidak ditemukan.")
        return hasil
    hasil["baris"], hasil["jumlah"] = _balik(lines), sum((_d(x["debit"]) for x in lines), Decimal(0))
    a = await akun(conn, tid, tx["bank_account_id"])
    gerak = -sum((_d(x["debit"]) - _d(x["credit"]) for x in lines if x["account_id"] == tx["bank_coa_id"]), Decimal(0))
    hasil["saldo"] = [_saldo(a, gerak)] if a else []
    return hasil


async def rencana_void_transfer(conn, tid: str, transfer_id, alasan, bl: Blok, kunci: bool = False) -> dict:
    """POST /api/bank-transfers/{id}/void (+/preview). Draf -> dihapus (perilaku lama), tanpa jurnal. Saldo asal/tujuan dibaca lewat
    SQL_TRANSFER_POSTING (bersaring tenant; dulu subkueri jurnal tanpa tenant)."""
    hasil = {"blocks": bl.daftar, "baris": [], "saldo": [], "t": None, "hapus_draf": False}
    await _coba_rekon(bl, conn, tid, transfer_id)
    t = await conn.fetchrow(SQL_TRANSFER_POSTING + (" FOR UPDATE OF bt" if kunci else ""), transfer_id, tid)
    if not t:
        bl.galat("TRANSFER_TIDAK_DITEMUKAN", 404, "Transfer tidak ditemukan di usaha ini.")
        return hasil
    hasil["t"] = t
    if t["status"] == "void":
        bl.galat("TRANSFER_SUDAH_DIBATALKAN", 400, "Transfer ini sudah dibatalkan.")
        return hasil
    if t["status"] == "draft":
        hasil["hapus_draf"], hasil["catatan"] = True, "Draf akan dihapus (belum berjurnal)."
        return hasil
    await periode_terbuka(conn, tid, t["transfer_date"], bl)
    hari_ini = await tanggal_dokumen(conn, tid)  # t10-tanggal-bisnis: jurnal pembalik bertanggal hari ini
    await periode_terbuka(conn, tid, hari_ini, bl)
    lines = await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", t["journal_id"]) if t["journal_id"] else []
    hasil["baris"] = _balik(lines)
    total, jumlah = _d(t["total_amount"]), _d(t["amount"])
    hasil["saldo"] = [_saldo({"id": t["from_bank_id"], "account_name": t["from_name"], "saldo": t["from_balance"]}, total),
                      _saldo({"id": t["to_bank_id"], "account_name": t["to_name"], "saldo": t["to_balance"]}, -jumlah)]
    return hasil


def _rp(x) -> str:
    return str(_d(x).quantize(SEN))


def _rp_text(x) -> str:
    """Teks angka siap tampil = format laporan SATU sumber (tg.angka_laporan, gaya bawaan proyek: '1.250.000', negatif '(5.000)', ',50' hanya bila sen != 0;
    sama dgn laporan K&B & uang_text). Tanpa format kedua (MASTER 12 Des)."""
    from . import teks_galat as tg
    return tg.angka_laporan(_d(x), 2)


def _rp_sisi(x) -> str:
    """Sisi debit/kredit satu baris jurnal: '' bila 0 (sisi kosong), selain itu _rp_text."""
    return "" if _d(x) == 0 else _rp_text(x)


async def keluaran(conn, tid: str, r: dict, payload) -> dict:
    """Bentuk pratinjau: {ok, blocks, jurnal[{account_id, account_name, debit, credit, memo}], saldo[{…, sebelum, sesudah}], payload}
    (+selisih hitung fisik, +catatan void draf)."""
    ids = [b[0] for b in r["baris"] if b[0]]
    nama = {x["id"]: x["account_name"] for x in await conn.fetch(
        "SELECT id, name AS account_name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])", tid, ids)} if ids else {}
    blocks = [{k: v for k, v in b.items() if k != "status"} for b in r["blocks"]]
    tambahan = {"selisih": _rp(r["selisih"])} if "selisih" in r else {}
    if r.get("catatan"):
        tambahan["catatan"] = r["catatan"]
    if "selisih" in r:
        tambahan["selisih_text"] = _rp_text(r["selisih"])
    saldo = [{**s, "sebelum": _rp(s["sebelum"]), "sesudah": _rp(s["sesudah"]), "minus": s["sesudah"] < 0,
              "sebelum_text": _rp_text(s["sebelum"]), "sesudah_text": _rp_text(s["sesudah"])} for s in r["saldo"]]
    # Audit kontrak 12 Des #1: teks siap tampil di server (aditif; medan lama tak berubah) -> FE tak lagi memformat sendiri.
    ringkasan = f"{saldo[0].get('account_name') or ''}: {saldo[0]['sebelum_text']} → {saldo[0]['sesudah_text']}".strip(": ") if saldo else ""
    return {"ok": not blocks, "blocks": blocks, "peringatan": list(r.get("peringatan") or []), **tambahan,
            "jurnal": [{"account_id": str(i) if i else None, "account_name": nama.get(i), "debit": _rp(d), "credit": _rp(k), "memo": m,
                        "debit_text": _rp_sisi(d), "credit_text": _rp_sisi(k)} for i, d, k, m in r["baris"]],
            "total_debit_text": _rp_text(sum((_d(b[1]) for b in r["baris"]), Decimal(0))),
            "total_credit_text": _rp_text(sum((_d(b[2]) for b in r["baris"]), Decimal(0))),
            "saldo": saldo, "ringkasan_text": ringkasan,
            "payload": payload}


async def pratinjau(pool, tid: str, rencana, payload) -> dict:
    """Satu jalur pratinjau untuk keempat rute */preview: transaksi READ ONLY (penentu tak bisa menulis), bentuk keluaran()."""
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            r = await rencana(conn)
            return {"success": True, "data": await keluaran(conn, tid, r, payload)}


# ---------------------------------------------------------------- PENULIS hasil ekstraksi (BF-1c2, 12 Nov 2026): dulu SQL ini INLINE di handler rute
# (routers/bank_accounts.create_manual_transaction dan routers/kasbank_v2.void_transaction) sehingga Bank Feed tak bisa memakainya. Dipindah PERSIS (urutan SQL,
# nomor jurnal, parameter); bukti identik pada DB nyata = harness uji-salinan-bankfeed-1c2 (rute lama vs baru, rekening kembar). Rute memanggil fungsi ini.
async def kunci_tx_manual(conn, ba_id) -> None:
    """Law 13: kunci advisory per rekening, PERTAMA sebelum membaca/menulis apa pun (sama dengan handler lama)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"BANK_TX_MANUAL:{ba_id}")


FLAG_NOMOR_BUKTI = "kasbank_nomor_bukti_v1"   # B8 (flag gelap): nomor bukti BKM/BKK-YYMM-NNNN berurut per bulan TANGGAL DOKUMEN


async def nomor_bukti(conn, tid: str, direction: str, tanggal):
    """B8: flag nyala -> 'BKM-YYMM-NNNN' (masuk) / 'BKK-YYMM-NNNN' (keluar) dari get_next_journal_number (penghitung per tenant+prefiks+bulan,
    UPSERT atomik di DB; bulan = tanggal transaksi). Flag mati -> None (pemanggil memakai MT-acak lama)."""
    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG_NOMOR_BUKTI):
        return None
    if direction == "in":                    # awalan LITERAL (pagar test_nomor_jurnal_satu_ruang); BKM/BKK bukan awalan dokumen mana pun
        return await conn.fetchval("SELECT get_next_journal_number($1, 'BKM', $2)", tid, tanggal)
    return await conn.fetchval("SELECT get_next_journal_number($1, 'BKK', $2)", tid, tanggal)


async def tulis_tx_manual(conn, ctx: dict, ba_id, body, r: dict, lewat_persetujuan: bool = False) -> dict:
    """Tulis Uang Masuk/Keluar dari rencana `r` (KT.rencana_tx_manual pratinjau=False): jurnal DRAFT -> baris dari penentu -> POSTED (Law 20), bank_transaction MANUAL,
    source_id jurnal = id bank_transaction (Law 6). Tanpa pemeriksaan: penentu sudah melemparnya. -> {bank_txn_id, journal_id, journal_number}."""
    amount = r.get("jumlah", body.amount)       # C1: jumlah total dihitung server (Σ baris + pajak); jalur tunggal = body.amount
    if not lewat_persetujuan:                   # C6b PAGAR SATU PINTU: di atas ambang workflow persetujuan hanya posting-sesudah-disetujui yang boleh menulis
        from . import kasbank_persetujuan as KP
        await KP.pagar_langsung(conn, ctx["tenant_id"], amount)
    txn_amount = amount if body.direction == "in" else -amount
    running_balance = int(r["akun"]["saldo"]) + txn_amount
    journal_id = uuid_module.uuid4()
    nomor = await nomor_bukti(conn, ctx["tenant_id"], body.direction, body.transaction_date)
    journal_number = nomor or f"MT-{uuid_module.uuid4().hex[:8].upper()}"
    direction_label = "Uang Masuk" if body.direction == "in" else "Uang Keluar"
    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id,
            status, total_debit, total_credit, created_by
        ) VALUES ($1, $2, $3, $4, $5, 'BANK_TRANSACTION', $6, 'DRAFT', $7, $7, $8)
        """,
        journal_id, ctx["tenant_id"], journal_number, body.transaction_date, f"{direction_label} - {body.description}",
        str(ba_id),  # source_id sementara, diganti id bank_transaction di bawah
        amount, ctx.get("user_id"),
    )
    for n, (akun_id, debit, kredit, memo) in enumerate(r["baris"], 1):    # Law 4: baris jurnal dari penentu (== pratinjau)
        await conn.execute(
            "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
            uuid_module.uuid4(), journal_id, n, akun_id, debit, kredit, memo,
        )
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", journal_id)    # Law 20: memicu rantai hash
    bank_txn_id = uuid_module.uuid4()
    txn_type = "deposit" if body.direction == "in" else "withdrawal"
    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, description, payee_payer,
            origin_type, status, journal_id, created_by, transaction_number
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'MANUAL','POSTED',$10,$11,$12)
        """,
        bank_txn_id, ctx["tenant_id"], ba_id, body.transaction_date, txn_type, txn_amount, running_balance, body.description, body.contact_name,
        journal_id, ctx.get("user_id"), nomor,       # B8: nomor bukti juga di transaction_number (flag mati = NULL seperti dulu)
    )
    await conn.execute("UPDATE journal_entries SET source_id = $1 WHERE id = $2", str(bank_txn_id), journal_id)   # Law 6
    for urut, b in enumerate(r.get("baris_rinci") or [], 1):     # C1: simpan baris akun lawan (jurnal tetap sumber angka; Law 1)
        await conn.execute("INSERT INTO bank_transaction_lines (tenant_id, bank_transaction_id, urut, account_id, amount, memo, tax_code_id, tax_amount) "
                           "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)", ctx["tenant_id"], bank_txn_id, urut, b["account_id"], b["amount"], b["memo"], b["tax_code_id"], b["tax_amount"])
    return {"bank_txn_id": bank_txn_id, "journal_id": journal_id, "journal_number": journal_number}


async def kunci_void_manual(conn, transaction_id) -> None:
    """Law 13: kunci advisory per transaksi, PERTAMA (sama dengan handler void lama)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"BANK_TX_VOID:{transaction_id}")


async def tulis_void_manual(conn, ctx: dict, transaction_id, alasan, r: dict) -> dict:
    """Tulis void mutasi manual dari rencana `r` (KT.rencana_void_manual kunci=True): jurnal PEMBALIK RV-<nomor asli> (DRAFT -> baris tertukar -> POSTED; asli TETAP POSTED +
    reversed_by_id, Law 2), mirror bank_transaction (BankSync Rule 3), baris asli ditandai VOIDED. -> {reversal_journal_id, reversal_number}."""
    tx, orig_je = r["tx"], r["je"]
    hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
    if penyesuaian(tx):
        await pagar_adjustment.jaga(conn, ctx["tenant_id"], hari_ini)  # T27 (flag kasbank_pagar_adjustment_v1): tanggal jurnal pembalik
    reversal_journal_id = uuid_module.uuid4()
    # BUKAN transaction_number: NULL untuk transaksi manual -> "RV-None"; nomor jurnal asli unik + maks satu pembalikan (Law 26) -> unik.
    reversal_number = f"RV-{orig_je['journal_number']}"
    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id, reversal_of_id,
            status, total_debit, total_credit, created_by
        ) VALUES ($1, $2, $3, $9, $4, $10, $5, $6, 'DRAFT', $7, $7, $8)
        """,
        reversal_journal_id, ctx["tenant_id"], reversal_number, f"Void {orig_je['journal_number']} - {alasan}",
        tx["bank_account_id"] if penyesuaian(tx) else transaction_id, tx["journal_id"],
        r["jumlah"], ctx["user_id"], hari_ini, "ADJUSTMENT" if penyesuaian(tx) else "BANK_TRANSACTION",
    )
    for idx, (akun_id, debit, kredit, memo) in enumerate(r["baris"], 1):    # baris pembalik dari penentu (== pratinjau): debit/kredit ditukar
        await conn.execute(
            "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            uuid_module.uuid4(), reversal_journal_id, idx, akun_id, debit, kredit, memo,
        )
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", reversal_journal_id)    # Law 20
    await conn.execute(
        """
        UPDATE journal_entries
        SET reversed_by_id = $2, reversed_at = NOW()
        WHERE id = $1
        """,
        tx["journal_id"], reversal_journal_id,
    )
    mirror_type = "adjustment" if penyesuaian(tx) else "withdrawal" if tx["transaction_type"] == "deposit" else "deposit"
    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, reference_type, reference_id, reference_number,
            description, journal_id, status, origin_type, source_module,
            created_by, posted_by, posted_at
        ) VALUES ($1, $2, $3, $11, $4,
                  $5, 0, 'manual_void', $6, $7, $8, $9,
                  'POSTED', 'SYSTEM', 'manual', $10, $10, NOW())
        """,
        uuid_module.uuid4(), ctx["tenant_id"], tx["bank_account_id"], mirror_type, -(tx["amount"]), transaction_id,
        f"VOID-{orig_je['journal_number']}", f"Void - {alasan}", reversal_journal_id, ctx["user_id"], hari_ini,
    )
    await tandai_baris_void(conn, ctx["tenant_id"], ctx["user_id"], alasan, tx_id=transaction_id)
    return {"reversal_journal_id": reversal_journal_id, "reversal_number": reversal_number}
