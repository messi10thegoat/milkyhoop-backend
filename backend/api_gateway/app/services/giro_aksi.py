"""B1b GIRO: CAIRKAN dan TOLAK giro penerimaan B1a (putusan pemilik LANGSUNG 2 Des "GO B1", GO MASTER 3 Des; ikut Accurate).

Hanya lembar giro B1a (cheques.reference_type='payment_receipt', tertaut receive_payments bermetode giro). Lembar lama tetap
terkunci 409 di jalur cheques.py lama.
- CAIRKAN (pending -> cleared): Dr Bank (rekening pilihan) / Cr Giro Diterima (akun Dr penerimaan asal), source CHEQUE_DEPOSIT,
  + bank_transactions setoran (BankSync Rule 1), satu transaksi, kunci CHEQUE_CAIR:{id}.
- TOLAK (pending -> bounced): MEMBATALKAN penerimaan asal lewat penulis void yang ADA (receive_payments._tulis_void_pembayaran:
  jurnal pembalik semua baris, faktur terbuka lagi lewat compute_ar_outstanding) -- tak ada jalur K/D Piutang baru. Kunci
  RECEIVE_PAYMENT_VOID:{rp} (kunci yang sama dengan /void).
- B1d-a: giro MASUK yang sudah CAIR boleh DITOLAK: pembalik cair (Dr Giro Diterima / Cr Bank + mutasi keluar) lalu void
  penerimaan asal, satu transaksi. Void penerimaan langsung tetap diblok (GIRO_SUDAH_CAIR).
Penentu (rencana_*) dipakai penulis DAN pratinjau (kunci=False, transaksi READ ONLY, nol tulisan).
"""

from __future__ import annotations

from decimal import Decimal

from . import teks_galat as tg
from .galat_berkode import GalatBerkode


def _blok(kode: str, status: int, pesan: str) -> dict:
    return {"code": kode, "status": status, "detail": pesan}


async def _lembar(conn, tid: str, cheque_id, kunci: bool):
    c = await conn.fetchrow(
        "SELECT * FROM cheques WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""), cheque_id, tid)
    if not c:
        raise GalatBerkode(404, "GIRO_TIDAK_ADA", "Giro tidak ditemukan.")
    return c


async def _penerimaan_asal(conn, tid: str, c) -> dict | None:
    if c["cheque_type"] != "received" or c["reference_type"] != "payment_receipt" or not c["reference_id"]:
        return None
    return await conn.fetchrow(
        """SELECT id, payment_number, status, payment_method, bank_account_id, journal_id, customer_name
           FROM receive_payments WHERE id = $1 AND tenant_id = $2""", c["reference_id"], tid)


async def _pembayaran_keluar_asal(conn, tid: str, c) -> dict | None:
    """B1c: giro KELUAR -> pembayaran pemasok asal (bill_payments_v2) dengan bentuk sama seperti penerimaan asal."""
    if c["cheque_type"] != "issued" or c["reference_type"] != "bill_payment" or not c["reference_id"]:
        return None
    return await conn.fetchrow(
        """SELECT id, payment_number, status, payment_method, journal_id, vendor_name FROM bill_payments_v2
           WHERE id = $1 AND tenant_id = $2""", c["reference_id"], tid)


async def rencana_cair(conn, ctx: dict, cheque_id, bank_account_id, tanggal, kunci: bool = True) -> dict:
    tid = ctx["tenant_id"]
    c = await _lembar(conn, tid, cheque_id, kunci)
    keluar = c["cheque_type"] == "issued"
    if keluar:  # B1c: Dr Giro Diberikan (akun peran yang SAMA dengan saat diberikan) / Cr Bank
        from .giro_akun import akun_giro_ada
        rp = await _pembayaran_keluar_asal(conn, tid, c)
        akun_giro = await akun_giro_ada(conn, tid, "CHEQUE_PAYABLE") if rp else None
    else:
        rp = await _penerimaan_asal(conn, tid, c)
        akun_giro = rp["bank_account_id"] if rp else None
    blocks = []
    if rp is None or rp["payment_method"] != "giro":
        blocks.append(_blok("GIRO_JALUR_LAMA", 409, "Giro ini tercatat lewat jalur lama dan belum bisa dicairkan di sini."))
    elif c["status"] != "pending":
        blocks.append(_blok("GIRO_STATUS_TIDAK_SAH", 409, f"Giro berstatus {c['status']}; hanya giro belum cair yang bisa dicairkan."))
    elif rp["status"] != "posted" or not rp["journal_id"]:
        blocks.append(_blok("GIRO_PENERIMAAN_TIDAK_AKTIF", 409,
                            f"{'Pembayaran' if keluar else 'Penerimaan'} {rp['payment_number']} sudah tidak aktif."))
    elif keluar and not akun_giro:
        blocks.append(_blok("GIRO_AKUN_BELUM_DIATUR", 409, "Akun Giro Diberikan belum diatur di Daftar Akun."))
    awal = c["issued_date"] if keluar else c["received_date"]
    if awal and tanggal < awal:
        blocks.append(_blok("GIRO_TANGGAL_SEBELUM_TERIMA", 422,
                            f"Tanggal cair tidak boleh sebelum tanggal giro {'diberikan' if keluar else 'diterima'}."))
    bank = await conn.fetchrow(
        """SELECT ba.id, ba.account_name, ba.coa_id, ca.account_type FROM bank_accounts ba
           JOIN chart_of_accounts ca ON ca.id = ba.coa_id AND ca.tenant_id = ba.tenant_id
           WHERE ba.id = $1 AND ba.tenant_id = $2 AND ba.is_active""", bank_account_id, tid)
    if not bank or str(bank["account_type"] or "").upper() != "ASSET":
        blocks.append(_blok("GIRO_REKENING_TIDAK_SAH", 422, "Rekening tujuan pencairan tidak ditemukan atau tidak aktif."))
    nominal, akun_bank = Decimal(str(c["amount"])), bank["coa_id"] if bank else None
    if keluar and akun_bank and akun_giro and not blocks:  # K1 kas-negatif: penentu SAMA dengan jalur kas keluar lain
        from .bayar_keluar_rencana import Blok
        from .kasbank_tulis import tolak_kas_minus_baris
        bl = Blok(True)
        await tolak_kas_minus_baris(conn, tid, [(akun_bank, 0, nominal)], bl, kunci=kunci)
        blocks += [_blok(b["code"], b["status"], b["message"]) for b in bl.daftar]
    return {"cheque": c, "penerimaan": rp, "bank": bank, "tanggal": tanggal, "blocks": blocks, "keluar": keluar,
            "baris": (baris_cair_keluar(nominal, akun_bank, akun_giro, c["cheque_number"]) if keluar
                      else baris_cair(nominal, akun_bank, akun_giro, c["cheque_number"]))}


def peringatan_cair(c, tanggal) -> list:
    """MURNI (paritas: Accurate tak punya alur cair; pola SAP = peringatan, bukan blok). cheque_date = jatuh tempo giro."""
    if c["cheque_date"] and tanggal < c["cheque_date"]:
        return [{"code": "GIRO_CAIR_SEBELUM_JATUH_TEMPO",
                 "message": f"Tanggal cair {tg.tanggal_pendek(tanggal)} sebelum jatuh tempo giro {tg.tanggal_pendek(c['cheque_date'])}; "
                            "bank biasanya menolak giro sebelum jatuh tempo."}]
    return []


def baris_cair(nominal: Decimal, akun_bank, akun_giro, nomor: str) -> list:
    """MURNI: Dr Bank / Cr Giro Diterima sebesar nominal giro (dipakai penulis & pratinjau)."""
    return [{"account_id": akun_bank, "debit": nominal, "credit": 0, "memo": f"Pencairan giro {nomor}"},
            {"account_id": akun_giro, "debit": 0, "credit": nominal, "memo": f"Pencairan giro {nomor}"}]


def baris_cair_keluar(nominal: Decimal, akun_bank, akun_giro, nomor: str) -> list:
    """MURNI (B1c): Dr Giro Diberikan / Cr Bank sebesar nominal giro keluar."""
    return [{"account_id": akun_giro, "debit": nominal, "credit": 0, "memo": f"Pencairan giro keluar {nomor}"},
            {"account_id": akun_bank, "debit": 0, "credit": nominal, "memo": f"Pencairan giro keluar {nomor}"}]


def jenis_cair(keluar: bool) -> dict:
    """MURNI: source jurnal + arah mutasi bank. Masuk = setoran (+); keluar = payment_made (−), BankSync Rule 1."""
    return ({"source": "CHEQUE_ISSUED", "bt_type": "payment_made", "tanda": -1} if keluar
            else {"source": "CHEQUE_DEPOSIT", "bt_type": "deposit", "tanda": 1})


async def tulis_cair(conn, ctx: dict, r: dict, buat_jurnal, buat_mutasi_bank) -> dict:
    c, bank = r["cheque"], r["bank"]
    j = jenis_cair(r.get("keluar", False))
    jid = await buat_jurnal(conn, ctx["tenant_id"], r["tanggal"], f"Pencairan giro {c['cheque_number']} - {c['party_name'] or ''}",
                            j["source"], c["id"], r["baris"], ctx["user_id"])
    await buat_mutasi_bank(conn, tenant_id=ctx["tenant_id"], bank_account_id=bank["id"], journal_id=jid,
                           transaction_date=r["tanggal"], transaction_type=j["bt_type"], amount=j["tanda"] * c["amount"],
                           reference_type=j["source"], reference_id=c["id"], reference_number=c["cheque_number"],
                           description=f"Pencairan giro {c['cheque_number']}", payee_payer=c["party_name"],
                           created_by=ctx["user_id"])
    await conn.execute(
        """UPDATE cheques SET status = 'cleared', bank_account_id = $2, deposited_date = $3, cleared_date = $3,
                  deposit_journal_id = $4, clear_journal_id = $4, updated_at = NOW() WHERE id = $1""",
        c["id"], bank["id"], r["tanggal"], jid)
    return {"id": str(c["id"]), "status": "cleared", "journal_id": str(jid), "bank_account": bank["account_name"]}


async def rencana_tolak(conn, ctx: dict, cheque_id, alasan: str, kunci: bool = True) -> dict:
    tid = ctx["tenant_id"]
    c = await _lembar(conn, tid, cheque_id, kunci)
    if c["cheque_type"] == "issued":
        return await _rencana_tolak_keluar(conn, tid, c, alasan, kunci)
    rp = await _penerimaan_asal(conn, tid, c)
    blocks = []
    if not (alasan or "").strip():
        blocks.append(_blok("GIRO_ALASAN_WAJIB", 422, "Alasan penolakan giro wajib diisi."))
    if rp is None or rp["payment_method"] != "giro":
        blocks.append(_blok("GIRO_JALUR_LAMA", 409, "Giro ini tercatat lewat jalur lama dan belum bisa ditolak di sini."))
    elif c["status"] not in ("pending", "cleared"):
        blocks.append(_blok("GIRO_STATUS_TIDAK_SAH", 409, f"Giro berstatus {c['status']}; hanya giro belum cair atau sudah cair yang bisa ditolak."))
    balik_cair = None
    if not blocks and c["status"] == "cleared":  # B1d-a: giro cair ditolak bank -> kembalikan pencairan dulu (Dr Giro / Cr Bank)
        balik_cair = await rencana_balik_cair(conn, tid, c, rp, kunci)
        blocks += balik_cair.pop("blocks")
    return {"cheque": c, "penerimaan": rp, "alasan": (alasan or "").strip(), "blocks": blocks, "balik_cair": balik_cair}


async def rencana_balik_cair(conn, tid: str, c, rp, kunci: bool) -> dict:
    """B1d-a (GO B1 pemilik "Tolak = balik ke piutang"; ikut Accurate/QBO: giro mental sesudah disetor = mutasi bank keluar).
    Jurnal BARU bertanggal penolakan (bukan reversal Law 26 atas jurnal cair): rekening koran menampilkan setoran lalu
    pengembalian, persis bank. Dr Giro Diterima / Cr Bank sebesar nominal giro, rekening = rekening pencairan."""
    blocks = []
    bank = await conn.fetchrow(
        """SELECT ba.id, ba.account_name, ba.coa_id FROM bank_accounts ba WHERE ba.id = $1 AND ba.tenant_id = $2""",
        c["bank_account_id"], tid) if c["bank_account_id"] else None
    if not bank or not c["clear_journal_id"]:
        blocks.append(_blok("GIRO_CAIR_TIDAK_LENGKAP", 409, "Data pencairan giro tidak lengkap; giro tidak bisa ditolak di sini."))
        return {"blocks": blocks}
    rekon = await conn.fetchval(
        "SELECT 1 FROM bank_transactions WHERE tenant_id = $1 AND journal_id = $2 AND COALESCE(is_reconciled, false) LIMIT 1",
        tid, c["clear_journal_id"])
    if rekon:
        blocks.append(_blok("GIRO_CAIR_TEREKONSILIASI", 409,
                            "Pencairan giro ini sudah direkonsiliasi. Batalkan rekonsiliasinya dulu sebelum menolak giro."))
    nominal = Decimal(str(c["amount"]))
    baris = baris_balik_cair(nominal, bank["coa_id"], rp["bank_account_id"], c["cheque_number"])
    if not blocks:  # K1 kas-negatif: penentu SAMA dengan jalur kas keluar lain (rekening kas tak boleh minus)
        from .bayar_keluar_rencana import Blok
        from .kasbank_tulis import tolak_kas_minus_baris
        bl = Blok(True)
        await tolak_kas_minus_baris(conn, tid, [(bank["coa_id"], 0, nominal)], bl, kunci=kunci)
        blocks += [_blok(b["code"], b["status"], b["message"]) for b in bl.daftar]
    return {"blocks": blocks, "bank": bank, "baris": baris, "nominal": nominal}


async def _rencana_tolak_keluar(conn, tid: str, c, alasan: str, kunci: bool) -> dict:
    """B1d-b (GO B1 pemilik; ikut Accurate/QBO): giro KELUAR yang sudah CAIR ditolak bank = bank kembali (Dr Bank / Cr Giro
    Diberikan, jurnal BARU bertanggal penolakan + mutasi bank masuk) lalu void pembayaran pemasok asal (tagihan terbuka lagi).
    Giro keluar belum cair: tetap lewat batalkan pembayaran asal (B1c)."""
    bp = await _pembayaran_keluar_asal(conn, tid, c)
    blocks = []
    if not (alasan or "").strip():
        blocks.append(_blok("GIRO_ALASAN_WAJIB", 422, "Alasan penolakan giro wajib diisi."))
    if bp is None or bp["payment_method"] != "giro":
        blocks.append(_blok("GIRO_JALUR_LAMA", 409, "Giro ini tercatat lewat jalur lama dan belum bisa ditolak di sini."))
    elif c["status"] == "pending":
        blocks.append(_blok("GIRO_KELUAR_BELUM_CAIR", 409, "Untuk menolak giro keluar yang belum cair, batalkan pembayaran asalnya."))
    elif c["status"] != "cleared":
        blocks.append(_blok("GIRO_STATUS_TIDAK_SAH", 409, f"Giro berstatus {c['status']}; hanya giro sudah cair yang bisa ditolak di sini."))
    balik_cair = None
    if not blocks:
        balik_cair = await rencana_balik_cair_keluar(conn, tid, c)
        blocks += balik_cair.pop("blocks")
    return {"cheque": c, "penerimaan": None, "pembayaran_keluar": bp, "keluar": True, "alasan": (alasan or "").strip(),
            "blocks": blocks, "balik_cair": balik_cair}


async def rencana_balik_cair_keluar(conn, tid: str, c) -> dict:
    """B1d-b: Dr Bank (rekening pencairan) / Cr Giro Diberikan (akun peran CHEQUE_PAYABLE, sama dengan saat cair). Bank masuk ->
    tanpa cek kas-minus. Pencairan yang sudah direkonsiliasi diblok (pola B1d-a)."""
    from .giro_akun import akun_giro_ada
    blocks = []
    bank = await conn.fetchrow(
        "SELECT ba.id, ba.account_name, ba.coa_id FROM bank_accounts ba WHERE ba.id = $1 AND ba.tenant_id = $2",
        c["bank_account_id"], tid) if c["bank_account_id"] else None
    akun_giro = await akun_giro_ada(conn, tid, "CHEQUE_PAYABLE")
    if not bank or not c["clear_journal_id"]:
        blocks.append(_blok("GIRO_CAIR_TIDAK_LENGKAP", 409, "Data pencairan giro tidak lengkap; giro tidak bisa ditolak di sini."))
        return {"blocks": blocks}
    if not akun_giro:
        blocks.append(_blok("GIRO_AKUN_BELUM_DIATUR", 409, "Akun Giro Diberikan belum diatur di Daftar Akun."))
        return {"blocks": blocks}
    if await conn.fetchval(
            "SELECT 1 FROM bank_transactions WHERE tenant_id = $1 AND journal_id = $2 AND COALESCE(is_reconciled, false) LIMIT 1",
            tid, c["clear_journal_id"]):
        blocks.append(_blok("GIRO_CAIR_TEREKONSILIASI", 409,
                            "Pencairan giro ini sudah direkonsiliasi. Batalkan rekonsiliasinya dulu sebelum menolak giro."))
    nominal = Decimal(str(c["amount"]))
    return {"blocks": blocks, "bank": bank, "nominal": nominal, "keluar": True,
            "baris": baris_balik_cair_keluar(nominal, bank["coa_id"], akun_giro, c["cheque_number"])}


def baris_balik_cair_keluar(nominal: Decimal, akun_bank, akun_giro, nomor: str) -> list:
    """MURNI (B1d-b): Dr Bank / Cr Giro Diberikan -- kebalikan persis baris_cair_keluar."""
    return [{"account_id": akun_bank, "debit": nominal, "credit": 0, "memo": f"Giro keluar {nomor} ditolak bank"},
            {"account_id": akun_giro, "debit": 0, "credit": nominal, "memo": f"Giro keluar {nomor} ditolak bank"}]


def baris_balik_cair(nominal: Decimal, akun_bank, akun_giro, nomor: str) -> list:
    """MURNI (B1d-a): Dr Giro Diterima / Cr Bank -- kebalikan persis baris_cair, sebesar nominal giro."""
    return [{"account_id": akun_giro, "debit": nominal, "credit": 0, "memo": f"Giro {nomor} ditolak bank"},
            {"account_id": akun_bank, "debit": 0, "credit": nominal, "memo": f"Giro {nomor} ditolak bank"}]


async def tulis_balik_cair(conn, ctx: dict, c, bc: dict, tanggal, buat_jurnal, buat_mutasi_bank):
    """Penulis pembalik pencairan (transaksi pemanggil): jurnal CHEQUE_BOUNCE_REVERSAL + mutasi bank keluar (BankSync R1)."""
    jid = await buat_jurnal(conn, ctx["tenant_id"], tanggal, f"Giro {c['cheque_number']} ditolak bank - {c['party_name'] or ''}",
                            "CHEQUE_BOUNCE_REVERSAL", c["id"], bc["baris"], ctx["user_id"])
    await buat_mutasi_bank(conn, tenant_id=ctx["tenant_id"], bank_account_id=bc["bank"]["id"], journal_id=jid,
                           transaction_date=tanggal, transaction_type="deposit" if bc.get("keluar") else "payment_made",
                           amount=bc["nominal"] if bc.get("keluar") else -bc["nominal"],
                           reference_type="CHEQUE_BOUNCE_REVERSAL", reference_id=c["id"], reference_number=c["cheque_number"],
                           description=f"Giro {c['cheque_number']} ditolak bank", payee_payer=c["party_name"],
                           created_by=ctx["user_id"])
    return jid


async def tandai_tolak(conn, c, alasan: str, tanggal, jurnal_pembalik, jurnal_balik_cair=None, user_id=None) -> None:
    await conn.execute(
        """UPDATE cheques SET status = 'bounced', bounced_date = $2, bounce_reason = $3, bounce_journal_id = $4,
                  updated_at = NOW() WHERE id = $1""", c["id"], tanggal, alasan, jurnal_pembalik)
    if jurnal_balik_cair:  # B1d-a: riwayat cleared -> bounced menunjuk jurnal pengembalian bank
        await conn.execute(
            """INSERT INTO cheque_status_history (cheque_id, old_status, new_status, changed_by, notes, journal_id)
               VALUES ($1, 'cleared', 'bounced', $2, $3, $4)""", c["id"], user_id, f"Ditolak bank sesudah cair: {alasan}",
            jurnal_balik_cair)


async def blok_void_penerimaan_giro(conn, tid: str, payment_id) -> dict | None:
    """Dipakai penentu void penerimaan: giro tertaut yang sudah cair -> blok (Giro Diterima tak boleh minus).
    Satu-satunya jalan membatalkan penerimaan bergiro cair = TOLAK giro (pembalik cair ditulis lebih dulu)."""
    st = await conn.fetchval(
        """SELECT status FROM cheques WHERE tenant_id = $1 AND reference_type = 'payment_receipt' AND reference_id = $2
           AND cheque_type = 'received'""", tid, payment_id)
    if st == "cleared":
        return _blok("GIRO_SUDAH_CAIR", 409, "Penerimaan ini dibayar dengan giro yang sudah dicairkan; tidak bisa dibatalkan.")
    return None


async def batalkan_lembar_bila_void(conn, tid: str, payment_id) -> None:
    """Penulis void penerimaan: lembar giro pending ikut 'cancelled' (tolak menimpanya jadi 'bounced' sesudahnya)."""
    await conn.execute(
        """UPDATE cheques SET status = 'cancelled', updated_at = NOW() WHERE tenant_id = $1 AND reference_type = 'payment_receipt'
           AND reference_id = $2 AND cheque_type = 'received' AND status = 'pending'""", tid, payment_id)


def aksi_tersedia(c, metode_penerimaan, flag_nyala: bool) -> dict:
    """MURNI, bentuk baku AksiTersediaPeta (schemas/aksi_tersedia): {} untuk lembar lama / flag mati / bukan giro penerimaan;
    lembar B1a -> {"cairkan": .., "tolak": ..} dengan alasan server bila tak tersedia."""
    from ..schemas.aksi_tersedia import aksi
    keluar = c["cheque_type"] == "issued" and c["reference_type"] == "bill_payment"
    masuk = c["cheque_type"] == "received" and c["reference_type"] == "payment_receipt"
    if not flag_nyala or not (keluar or masuk) or metode_penerimaan != "giro":
        return {}
    st = c["status"]
    if keluar:  # B1c: tolak giro keluar belum cair = batalkan pembayaran asal; B1d-b: sudah cair boleh ditolak (bank kembali)
        if st == "pending":
            return {"cairkan": aksi(True, None), "tolak": aksi(False, "Untuk menolak giro keluar, batalkan pembayaran asalnya.")}
        if st == "cleared":
            return {"cairkan": aksi(False, "Giro sudah dicairkan."), "tolak": aksi(True, None)}
    if st == "pending":
        return {"cairkan": aksi(True, None), "tolak": aksi(True, None)}
    if st == "cleared" and masuk:  # B1d-a: giro masuk yang sudah cair boleh ditolak (bank mengembalikan)
        return {"cairkan": aksi(False, "Giro sudah dicairkan."), "tolak": aksi(True, None)}
    sudah = {"cleared": "Giro sudah dicairkan.", "bounced": "Giro sudah ditolak.",
             "cancelled": ("Pembayaran" if keluar else "Penerimaan") + " giro sudah dibatalkan."}
    alasan = sudah.get(st, f"Giro berstatus {st}.")
    return {"cairkan": aksi(False, alasan), "tolak": aksi(False, alasan)}


async def info_penerimaan(conn, tid: str, c) -> dict | None:
    """Penerimaan asal lembar B1a + nomor faktur teralokasi (baca saja)."""
    if c["reference_type"] != "payment_receipt" or not c["reference_id"]:
        return None
    rp = await conn.fetchrow("SELECT id, payment_number, status, payment_method FROM receive_payments WHERE id = $1 AND tenant_id = $2",
                             c["reference_id"], tid)
    if not rp:
        return None
    fk = await conn.fetch("""SELECT invoice_id, invoice_number FROM receive_payment_allocations
                             WHERE payment_id = $1 AND tenant_id = $2 ORDER BY created_at""", rp["id"], tid)
    return {"id": str(rp["id"]), "payment_number": rp["payment_number"], "status": rp["status"],
            "payment_method": rp["payment_method"],
            "invoices": [{"invoice_id": str(f["invoice_id"]), "invoice_number": f["invoice_number"]} for f in fk]}


async def info_pembayaran_keluar(conn, tid: str, c) -> dict | None:
    """B1c: pembayaran pemasok asal lembar giro keluar + nomor faktur pembelian teralokasi (baca saja)."""
    rp = await _pembayaran_keluar_asal(conn, tid, c)
    if not rp:
        return None
    fk = await conn.fetch("""SELECT a.bill_id, b.invoice_number FROM bill_payment_allocations a
                             JOIN bills b ON b.id = a.bill_id AND b.tenant_id = $2
                             WHERE a.payment_id = $1 ORDER BY a.created_at""", rp["id"], tid)
    return {"id": str(rp["id"]), "payment_number": rp["payment_number"], "status": rp["status"],
            "payment_method": rp["payment_method"],
            "bills": [{"bill_id": str(f["bill_id"]), "bill_number": f["invoice_number"]} for f in fk]}
