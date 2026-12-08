"""Rute percakapan Milkybook (kontrak rancangan §11.10 + kontrak T3 #7/#9/#10). Didaftarkan lewat app/milkybook/pasang.py.

- Pengguna, tenant, dan izin dari token (request.state.user, diisi middleware autentikasi); badan tak pernah memuat tenant.
  SEMUA rute sesi memeriksa sesi milik tenant x pengguna itu (pengguna lain / tenant lain = 404).
- Flag tenant `milkybook_v1` mati = 404.
- Penyimpanan sesi bersama (Redis; gateway 2 worker), kunci per sesi.
- #10: Accept: text/event-stream -> SSE (langkah/kartu/galat mengalir; teks utuh sesudah penjaga; ": ping" tiap 15 dtk;
  X-Accel-Buffering: no; byte pertama SEGERA, Cloudflare memutus ~100 dtk tanpa byte). Tanpa header -> JSON lama.
  Giliran berjalan di tugas latar: klien putus = giliran tetap selesai, dipulihkan lewat GET /sesi/{id}.
- Kotak masuk: pesan saat sesi sibuk -> 202 antre (maks aliran.MAKS_ANTRE), dibaca inti sebelum panggilan model berikutnya;
  Setuju/Tolak atomik (antre diproses SESUDAHNYA sebagai giliran baru). Setuju/Tolak berbarengan tetap 409.
  Tak ada pesan terlantar: tugas yang selesai memeriksa antre lagi SESUDAH melepas kunci; penambah antre mencoba
  mengambil kunci SESUDAH menambah (salah satunya pasti memproses).
- Berhenti (tombol stop): POST /sesi/{id}/berhenti memasang bendera; inti berhenti di titik aman (aliran.py) dan menutup
  giliran dengan `dihentikan` + selesai{dihentikan:true}. Antre yang belum dibaca DIKEMBALIKAN ke FE (tidak diproses).
  Tulis Setuju yang sedang berjalan TIDAK dipotong. Bendera dihapus di awal + akhir tiap giliran.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Callable, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from . import aliran
from . import lampiran as LAMP
from .audit import BarisAudit
from .pelaksana import PelaksanaASGI
from .penyimpanan import AntreanPenuh, SesiSibuk

logger = logging.getLogger(__name__)

FLAG = "milkybook_v1"
BATAS_GILIRAN_BERKAS = 60  # detik; giliran baca dokumen DIBATALKAN (bukan hanya respons diputus) sesudah ini
BATAS_GILIRAN_BERKAS_LANGGANAN = 150  # mode langganan Mac (putusan MASTER 1 Des): maks 150 dtk + progres jujur per langkah
MAKS_TAMPILAN = 400  # peristiwa tampilan per sesi (sesi hidup 6 jam); lebih = yang tertua dibuang
_TUGAS: set = set()  # rujukan tugas latar (tanpa ini asyncio boleh membuangnya)


class PesanMasuk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    teks: str = Field(min_length=1, max_length=8000)
    id_pesan: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9-]{8,64}$")  # uuid dari FE (idempoten)


class UbahSesi(BaseModel):
    model_config = ConfigDict(extra="forbid")
    judul: Optional[str] = Field(None, max_length=80)
    diarsip: Optional[bool] = None


class UbahKartu(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict  # payload kartu LENGKAP sesudah diedit FE (#8)


_REGISTRI_RUTE = None


def _registri_rute():
    """Registri paket untuk keputusan rute (flag/berkas) TANPA membuat Putaran (tanpa kunci model). Dibuat sekali."""
    global _REGISTRI_RUTE
    if _REGISTRI_RUTE is None:
        from ..paket import semua
        from .registri import Registri
        _REGISTRI_RUTE = Registri(semua())
    return _REGISTRI_RUTE


def izin_berfitur(izin, fitur: set, registri=None):
    """Generik per paket (plug-in): rute tulis paket yang flag-nya absen ditolak; fungsi izin MEMBAWA `.fitur` supaya registri
    menyaring tool DAN pengetahuan paket per tenant (pengetahuan paket mati tak masuk prompt)."""
    reg = registri or _registri_rute()
    mati = reg.rute_mati(fitur)

    async def izin_saring(jalur, metode):
        hasil = await izin(jalur, metode)
        return {j: (v and (metode, j) not in mati) for j, v in hasil.items()}
    izin_saring.fitur = frozenset(fitur)
    return izin_saring


def buat_router(putaran_fn: Callable, penyimpanan, *, app_fn: Callable, izin_fn_untuk: Callable,
                flag_fn: Callable, hari_ini_fn: Callable, fitur_fn: Optional[Callable] = None,
                gudang_fn: Optional[Callable] = None, antrean_fn: Optional[Callable] = None,
                token_pekerja_fn: Optional[Callable] = None, koneksi_fn: Optional[Callable] = None) -> APIRouter:
    """putaran_fn() -> Putaran (dibuat malas: kunci API & model dari env saat permintaan pertama);
    app_fn() -> app FastAPI; izin_fn_untuk(user) -> IzinFn; flag_fn(tenant_id) -> awaitable bool;
    hari_ini_fn(tenant_id) -> awaitable date (tanggal bisnis tenant)."""
    r = APIRouter()

    async def _fitur(tenant_id: str) -> set:
        return set(await fitur_fn(tenant_id)) if fitur_fn else set()

    _izin_berfitur = izin_berfitur

    async def _pengguna(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user or not user.get("tenant_id") or not user.get("user_id"):
            raise HTTPException(401, "Tidak terautentikasi")
        if not await flag_fn(user["tenant_id"]):
            raise HTTPException(404, "Tidak ditemukan")
        request.state.mb_fitur = await _fitur(user["tenant_id"])
        return user

    def _alat(request: Request, user: dict):
        """Pelaksana + izin yang tetap sah sesudah permintaan selesai (tugas latar). Izin disaring flag fitur paket."""
        auth = request.headers.get("Authorization", "")
        return lambda: PelaksanaASGI(app_fn(), auth), _izin_berfitur(izin_fn_untuk(user), getattr(request.state, "mb_fitur", set()))

    async def _sesi(user, sesi_id):
        s = await penyimpanan.ambil(user["tenant_id"], user["user_id"], sesi_id)
        if s is None:
            raise HTTPException(404, "Sesi tidak ditemukan")
        return s

    def _mau_aliran(request: Request) -> bool:
        return "text/event-stream" in request.headers.get("accept", "")

    # ------------------------------------------------------------------ giliran (JSON atau SSE)
    async def _lanjut_antre(s, a, pegangan, alat):
        """Pesan antre yang belum terbaca -> giliran baru (sesudah Setuju/Tolak, atau datang sesudah panggilan model terakhir)."""
        buat_pelaksana, izin = alat
        while not await a.diminta_berhenti():
            pesan = await penyimpanan.antre_ambil_semua(s.tenant_id, s.user_id, s.sesi_id)
            if not pesan:
                return
            await pegangan.perpanjang()
            a.pancar({"jenis": "antre_dibaca", "id_pesan": [m["id_pesan"] for m in pesan]})
            for m in pesan:
                a.pancar({"jenis": "pengguna", "id_pesan": m["id_pesan"], "teks": m["teks"], "dari_antrean": True})
                s.diproses_id.append(m["id_pesan"])
                a.antre_dibaca.append(aliran.sidik_pesan(m["teks"]))
            a.boleh_sisip = True
            for e in await putaran_fn().giliran(s, "\n\n".join(m["teks"] for m in pesan), buat_pelaksana(), izin):
                a.pancar(e)

    async def _kerjakan(s, cm, pegangan, a, kerja, masuk, alat, sse: bool):
        """Bug non-SDK: SSE -> galat kode internal (stream tak putus diam); JSON -> TETAP 500 (putusan #9). Keduanya:
        Traceback di log + audit baris model "galat:internal:<jenis>"."""
        token = aliran.pasang(a)
        bug: Optional[BaseException] = None
        try:
            try:
                if masuk:
                    s.tampilan.append(masuk)
                    if masuk.get("id_pesan"):
                        s.diproses_id.append(masuk["id_pesan"])
                for e in await kerja(s):
                    a.pancar(e)  # yang belum dipancarkan (jalur sederhana: galat kartu, tolak)
                await _lanjut_antre(s, a, pegangan, alat)
            except Exception as e:
                logger.exception("milkybook: giliran gagal")
                await _audit_bug(s, e)
                if sse:
                    a.pancar({"jenis": "galat", "kode": "internal", "pesan": "Terjadi kesalahan. Coba lagi."})
                    if a.selesai is None:  # giliran berakhir jelas (FE tak perlu menebak)
                        a.pancar({"jenis": "selesai", "galat": True})
                else:
                    bug = e
            finally:
                s.tampilan.extend(a.semua)
                del s.tampilan[:-MAKS_TAMPILAN]
                try:
                    await penyimpanan.simpan(s)  # simpan juga bila galat di tengah: riwayat append-only tetap utuh
                finally:
                    try:
                        await penyimpanan.berhenti_hapus(s.tenant_id, s.user_id, s.sesi_id)  # bendera basi tak bertahan
                    finally:
                        await cm.__aexit__(None, None, None)
            # Balapan: pesan yang masuk antre sesudah pemeriksaan terakhir tapi sebelum kunci lepas.
            if await penyimpanan.antre_daftar(s.tenant_id, s.user_id, s.sesi_id):
                await _proses_antre_berkunci(s.tenant_id, s.user_id, s.sesi_id, a, alat)
        finally:
            aliran.lepas(token)
            a.tutup()
        if bug is not None:
            raise bug  # JSON: tugas gagal -> handler 500 (kunci sudah lepas, sesi tersimpan)

    async def _audit_bug(s, e):
        try:
            await putaran_fn().audit.tulis(BarisAudit(s.tenant_id, s.user_id, s.sesi_id, "model",
                                                      hasil=f"galat:internal:{type(e).__name__}"[:500]))
        except Exception:
            logger.exception("milkybook: audit galat gagal")

    async def _proses_antre_berkunci(tenant_id, user_id, sesi_id, a, alat):
        try:
            cm = penyimpanan.kunci(tenant_id, user_id, sesi_id)
            pegangan = await cm.__aenter__()
        except SesiSibuk:
            return  # giliran lain sedang berjalan: ia yang membaca antre
        try:
            s = await penyimpanan.ambil(tenant_id, user_id, sesi_id)
            if s is None:
                return
            await penyimpanan.berhenti_hapus(tenant_id, user_id, sesi_id)  # giliran baru: stop sebelumnya tak berlaku
            a.dihentikan = False
            n = len(a.semua)
            try:
                await _lanjut_antre(s, a, pegangan, alat)
            except Exception as e:
                logger.exception("milkybook: giliran antre gagal")
                await _audit_bug(s, e)
                a.pancar({"jenis": "galat", "kode": "internal", "pesan": "Terjadi kesalahan. Coba lagi."})
            finally:
                s.tampilan.extend(a.semua[n:])
                del s.tampilan[:-MAKS_TAMPILAN]
                await penyimpanan.simpan(s)
        finally:
            await cm.__aexit__(None, None, None)

    def _latar(coro):
        t = asyncio.create_task(coro)
        _TUGAS.add(t)
        t.add_done_callback(_TUGAS.discard)
        return t

    async def _sse(a: aliran.Aliran):
        yield ": mulai\n\n"  # byte pertama segera (Cloudflare 524 bila origin diam ~100 dtk)
        while True:
            try:
                e = await asyncio.wait_for(a.antrian.get(), aliran.DETIK_DETAK)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if e is None:
                return
            yield f"event: {e['jenis']}\ndata: {json.dumps(e, ensure_ascii=False, default=str)}\n\n"

    def _respons_aliran(a):
        return StreamingResponse(_sse(a), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def _jalankan(request, user, sesi_id, kerja, masuk: dict, *, boleh_sisip: bool):
        """Kunci (SesiSibuk -> pemanggil), lalu giliran di tugas latar. SSE: aliran; JSON: tunggu tugas (shield)."""
        cm = penyimpanan.kunci(user["tenant_id"], user["user_id"], sesi_id)
        pegangan = await cm.__aenter__()
        try:
            s = await _sesi(user, sesi_id)
        except BaseException:
            await cm.__aexit__(None, None, None)
            raise
        tenant_id, user_id = user["tenant_id"], user["user_id"]
        await penyimpanan.berhenti_hapus(tenant_id, user_id, sesi_id)  # stop untuk giliran sebelumnya tak berlaku
        a = aliran.Aliran(ambil_antre=lambda: penyimpanan.antre_ambil_semua(tenant_id, user_id, sesi_id), boleh_sisip=boleh_sisip,
                          cek_henti=lambda: penyimpanan.berhenti_diminta(tenant_id, user_id, sesi_id))
        sse = _mau_aliran(request)
        tugas = _latar(_kerjakan(s, cm, pegangan, a, kerja, masuk, _alat(request, user), sse))
        if sse:
            return _respons_aliran(a)
        await asyncio.shield(tugas)  # klien putus: tugas tetap selesai
        return {"peristiwa": a.semua + ([a.selesai] if a.selesai else [])}

    def _duplikat(request):
        if _mau_aliran(request):
            a = aliran.Aliran()
            a.pancar({"jenis": "selesai", "duplikat": True})
            a.tutup()
            return _respons_aliran(a)
        return {"duplikat": True, "peristiwa": []}

    # ------------------------------------------------------------------ rute
    @r.post("/sesi")
    async def sesi_baru(request: Request):
        user = await _pengguna(request)
        hari_ini = await hari_ini_fn(user["tenant_id"])
        s = await penyimpanan.buat(user["tenant_id"], user["user_id"], konteks=f"Hari ini {hari_ini.isoformat()}.",
                                   hari_ini=hari_ini)
        return {"sesi_id": s.sesi_id}

    @r.get("/sesi")
    async def daftar_sesi(request: Request, arsip: bool = False):
        """Daftar percakapan pengguna ini (terbaru dulu, maks 50; hanya sesi yang belum kedaluwarsa)."""
        user = await _pengguna(request)
        return {"sesi": await penyimpanan.daftar(user["tenant_id"], user["user_id"], arsip=arsip)}

    @r.patch("/sesi/{sesi_id}")
    async def ubah_sesi(sesi_id: str, body: UbahSesi, request: Request):
        """Ganti nama / arsipkan (arsip = tersembunyi dari daftar; sesi tetap bisa dibuka & dilanjutkan)."""
        user = await _pengguna(request)
        await _sesi(user, sesi_id)
        judul = " ".join(body.judul.split()) if body.judul is not None else None
        if judul == "" or (judul is None and body.diarsip is None):
            return JSONResponse({"kode": "masukan_tidak_sah", "detail": [{"path": "judul", "pesan": "Judul wajib diisi."}]},
                                status_code=422)
        return await penyimpanan.ubah_meta(user["tenant_id"], user["user_id"], sesi_id, judul=judul, diarsip=body.diarsip)

    @r.get("/sesi/{sesi_id}")
    async def pulihkan(sesi_id: str, request: Request):
        """#7: tampilan percakapan untuk dimuat ulang FE (tanpa kunci giliran; baca saja). 404 = sesi kedaluwarsa/tenant lain."""
        user = await _pengguna(request)
        s = await _sesi(user, sesi_id)
        k = s.kartu_menunggu()
        t, u = user["tenant_id"], user["user_id"]
        return {"sesi_id": s.sesi_id, "peristiwa": s.tampilan, "kartu_menunggu": k.kartu_id if k else None,
                "sedang_bekerja": await penyimpanan.sibuk(t, u, sesi_id), "antre": await penyimpanan.antre_daftar(t, u, sesi_id),
                "konteks": putaran_fn().meter(s)}

    @r.get("/sesi/{sesi_id}/lampiran/{lampiran_id}/pratinjau")
    async def pratinjau_lampiran(sesi_id: str, lampiran_id: str, request: Request, ukuran: str = "kecil"):
        """Thumbnail gambar lampiran untuk riwayat (ala Claude web). Ruang = sesi pengguna ini (tenant x pengguna); selain itu 404.
        Server-side (nol URL gudang ke klien, BUG-478)."""
        user = await _pengguna(request)
        s = await _sesi(user, sesi_id)
        kunci = "pratinjau_besar" if ukuran == "besar" else "pratinjau"   # besar = kolom nota Asli (Tinjau final); tak ada -> kecil
        x = next((a for a in s.lampiran if a.get("id") == lampiran_id and (a.get(kunci) or a.get("pratinjau"))), None)
        if x is None:
            raise HTTPException(404, "Tidak ditemukan")
        try:
            isi = await gudang_fn().ambil(x.get(kunci) or x["pratinjau"])
        except Exception:  # noqa: BLE001
            raise HTTPException(404, "Tidak ditemukan")
        return Response(content=isi, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})

    @r.post("/sesi/{sesi_id}/pesan")
    async def pesan(sesi_id: str, body: PesanMasuk, request: Request):
        user = await _pengguna(request)
        t, u = user["tenant_id"], user["user_id"]
        s = await _sesi(user, sesi_id)
        idp = body.id_pesan
        if idp:
            st = await penyimpanan.antre_status(t, u, sesi_id, idp)
            if idp in s.diproses_id or st == "dibaca":
                return _duplikat(request)
            if st == "antre":
                posisi = next(x["posisi"] for x in await penyimpanan.antre_daftar(t, u, sesi_id) if x["id_pesan"] == idp)
                return JSONResponse({"antre": True, "posisi": posisi, "id_pesan": idp}, status_code=202)
        masuk = {"jenis": "pengguna", "teks": body.teks, **({"id_pesan": idp} if idp else {})}
        buat_pelaksana, izin = _alat(request, user)
        try:
            return await _jalankan(request, user, sesi_id,
                                   lambda s: putaran_fn().giliran(s, body.teks, buat_pelaksana(), izin), masuk, boleh_sisip=True)
        except SesiSibuk:
            pass
        # Sesi sibuk: masuk kotak masuk (dibaca giliran yang sedang berjalan).
        if len(body.teks) > aliran.MAKS_TEKS_ANTRE:
            raise HTTPException(422, {"kode": "pesan_terlalu_panjang",
                                      "detail": f"Pesan saat Milkybook bekerja maksimal {aliran.MAKS_TEKS_ANTRE} karakter."})
        idp = idp or uuid.uuid4().hex
        try:
            posisi = await penyimpanan.antre_tambah(t, u, sesi_id, idp, body.teks)
        except AntreanPenuh:
            return JSONResponse({"detail": "Antrean pesan penuh. Tunggu Milkybook selesai.", "kode": "antrean_penuh"},
                                status_code=429)
        _latar(_proses_antre_latar(t, u, sesi_id, _alat(request, user)))
        return JSONResponse({"antre": True, "posisi": posisi, "id_pesan": idp}, status_code=202)

    async def _proses_antre_latar(tenant_id, user_id, sesi_id, alat):
        """Penambah antre mencoba kunci SESUDAH menambah: giliran sudah selesai -> proses sendiri (tanpa pendengar;
        hasil masuk tampilan, FE melihatnya lewat GET /sesi)."""
        a = aliran.Aliran(ambil_antre=lambda: penyimpanan.antre_ambil_semua(tenant_id, user_id, sesi_id),
                          cek_henti=lambda: penyimpanan.berhenti_diminta(tenant_id, user_id, sesi_id))
        token = aliran.pasang(a)
        try:
            await _proses_antre_berkunci(tenant_id, user_id, sesi_id, a, alat)
        finally:
            aliran.lepas(token)

    # ------------------------------------------------------------------ rute MESIN pekerja Mac (mode langganan)
    def _cek_mesin(request: Request):
        """X-Pekerja-Token banding WAKTU-KONSTAN (hmac.compare_digest). Token tak terpasang = rute mati (404). Token tak pernah dicatat."""
        import hmac
        token = (token_pekerja_fn() if token_pekerja_fn else "") or ""
        if not token or antrean_fn is None:
            raise HTTPException(404, "Tidak ditemukan")
        diberi = request.headers.get("X-Pekerja-Token", "")
        if not hmac.compare_digest(diberi.encode(), token.encode()):
            raise HTTPException(401, "Token pekerja tidak sah")
        return antrean_fn()

    @r.post("/pekerja/detak")
    async def pekerja_detak(request: Request):
        antrean = _cek_mesin(request)
        try:
            b = await request.json()
        except Exception:  # noqa: BLE001
            b = {}
        info = {"cli_ok": bool(b.get("cli_ok")), "cli": str(b.get("cli", ""))[:60], "versi": str(b.get("versi", ""))[:30]}
        await antrean.detak(info)
        return {"ok": True}

    @r.post("/pekerja/ambil")
    async def pekerja_ambil(request: Request):
        antrean = _cek_mesin(request)
        t = await antrean.ambil(25)
        return {"tugas": t}

    @r.post("/pekerja/ack/{id_tugas}")
    async def pekerja_ack(id_tugas: str, request: Request):
        """BUG-506: pekerja sudah menerima tugas (sewa dilepas; idempoten)."""
        antrean = _cek_mesin(request)
        if not __import__("re").fullmatch(r"[0-9a-f]{32}", id_tugas):
            raise HTTPException(422, "id tugas tidak sah")
        await antrean.ack(id_tugas)
        return {"ok": True}

    @r.post("/pekerja/hasil/{id_tugas}")
    async def pekerja_hasil(id_tugas: str, request: Request):
        antrean = _cek_mesin(request)
        if not __import__("re").fullmatch(r"[0-9a-f]{32}", id_tugas):
            raise HTTPException(422, "id tugas tidak sah")
        mentah = await request.body()
        if len(mentah) > 1_000_000:
            raise HTTPException(413, "hasil terlalu besar")
        try:
            b = json.loads(mentah or b"{}")
        except ValueError:
            raise HTTPException(422, "hasil bukan JSON")
        await antrean.kirim_hasil(id_tugas, {"keluaran": b.get("keluaran"), "galat": (str(b["galat"])[:200] if b.get("galat") else None)})
        return {"ok": True}

    @r.get("/kesehatan-model")
    async def kesehatan_model(request: Request):
        """PROBE-MODEL sebelum GO rilis yang menyentuh MilkyBook (MASTER 1 Des; usulan WORKSPACE #69). Admin (izin = PATCH /api/settings,
        tenant_settings U). Satu cek otentikasi termurah ke penyedia model; nol isi pengguna; kunci tak pernah di respons/log."""
        await _pengguna(request)
        from .konfigurasi import pemanggil_dari_env
        penulis, _, _ = pemanggil_dari_env(antrean_fn=antrean_fn)
        status = await penulis.cek_otentikasi()
        if status != "ok":
            logger.warning("[MILKYBOOK] PROBE-MODEL %s", status)
        return {"status": status}

    @r.get("/manifest")
    async def manifest(request: Request):
        """Manifest paket untuk FE (R2/R3): aksi unggah paket AKTIF yang rute tulisnya diizinkan peran ini. FE tak menyebut modul."""
        user = await _pengguna(request)
        fitur = request.state.mb_fitur
        _, izin = _alat(request, user)
        hasil = []
        for p in _registri_rute().aktif(fitur):
            tb = p.terima_berkas
            if not tb:
                continue
            metode, jalur = tb["rute_izin"]
            boleh = (await izin([jalur], metode)).get(jalur, False)
            if boleh:
                hasil.append({"modul": p.modul, "aksi_unggah": {"id": tb["aksi"]["id"], "judul": tb["aksi"]["judul"],
                                                                 "teks_bawaan": tb["teks_bawaan"]}})
        return {"paket": hasil}

    @r.post("/sesi/{sesi_id}/pesan-dokumen")
    async def pesan_dokumen(sesi_id: str, request: Request, teks: str = Form(""), id_pesan: Optional[str] = Form(None),
                            berkas: list[UploadFile] = File(...)):
        """Pesan + lampiran untuk paket AKTIF yang `terima_berkas` (plug-in; kini paket pembelian). Tak ada paket aktif = 404
        fitur_mati. Sesi sibuk = 409 (tak antre: berkas tak disimpan). Tipe dari tanda tangan byte; isi berkas hanya untuk giliran ini."""
        user = await _pengguna(request)
        penerima = _registri_rute().penerima_berkas(request.state.mb_fitur)
        if penerima is None or gudang_fn is None:
            raise HTTPException(404, {"kode": "fitur_mati", "detail": "Tidak ditemukan"})
        if id_pesan is not None and not __import__("re").fullmatch(r"[A-Za-z0-9-]{8,64}", id_pesan):
            raise HTTPException(422, {"kode": "masukan_tidak_sah", "detail": "id_pesan tidak sah."})
        teks = (teks or "").strip()[:8000] or penerima.terima_berkas["teks_bawaan"]
        mentah = []
        for f in berkas[: LAMP.MAKS_BERKAS + 1]:
            mentah.append((f.filename, await f.read(LAMP.MAKS_BYTE + 1)))
        try:
            daftar = LAMP.periksa_berkas(mentah if len(berkas) <= LAMP.MAKS_BERKAS else mentah + [("x", b"")])
        except LAMP.GalatLampiran as g:
            raise HTTPException(g.status, {"kode": g.kode, "detail": g.pesan})
        s0 = await _sesi(user, sesi_id)
        if id_pesan and id_pesan in s0.diproses_id:
            return _duplikat(request)
        gudang = gudang_fn()
        putaran_fn().gudang = gudang
        nama = [d["nama"] for d in daftar]
        masuk = {"jenis": "pengguna", "teks": teks, "berkas": nama, **({"id_pesan": id_pesan} if id_pesan else {})}
        buat_pelaksana, izin = _alat(request, user)

        async def kerja(s):
            meta = await LAMP.simpan_ke_sesi(gudang, s, daftar)
            masuk["lampiran"] = [{"id": m["id"], "nama": m["nama"], "jenis": m["jenis"], "pratinjau": bool(m.get("pratinjau"))}
                                 for m in meta]  # riwayat: FE meminta thumbnail lewat GET .../lampiran/{id}/pratinjau
            blok = [x for d, m in zip(daftar, meta) for x in (LAMP.label_id(m), LAMP.blok_model(d))]
            pen = LAMP.penanda(meta)
            try:
                return await asyncio.wait_for(
                    putaran_fn().giliran(s, teks, buat_pelaksana(), izin, blok_berkas=blok, penanda_berkas=pen),
                    BATAS_GILIRAN_BERKAS_LANGGANAN if getattr(putaran_fn().pemanggil, "jarak_jauh", False) else BATAS_GILIRAN_BERKAS)
            except asyncio.TimeoutError:
                from .putaran import buang_blok_berkas
                buang_blok_berkas(s, pen)  # jaga-jaga: giliran dibatalkan sebelum finally-nya jalan
                return [{"jenis": "galat", "kode": "batas_waktu",
                         "pesan": "Membaca dokumen melewati 60 detik dan dihentikan; tidak ada yang tersimpan. Coba lagi atau kirim berkas yang lebih kecil."},
                        {"jenis": "selesai", "galat": True}]
            finally:
                for d in daftar:
                    d["isi"] = b""  # lepas rujukan isi berkas dari memori secepatnya
        try:
            return await _jalankan(request, user, sesi_id, kerja, masuk, boleh_sisip=False)
        except SesiSibuk:
            raise HTTPException(409, {"kode": "sesi_sibuk", "detail": "Milkybook sedang memproses percakapan ini. Tunggu lalu kirim ulang."})

    # ------------------------------------------------------------------ MB-U7 antrean dokumen latar (flag gelap milkybook_antrean_v1)
    MAKS_ANTREAN = 10

    async def _pengguna_antrean(request: Request) -> dict:
        from ...services import milkybook_antrean as MA
        user = await _pengguna(request)
        if MA.FLAG not in request.state.mb_fitur or koneksi_fn is None or gudang_fn is None:
            raise HTTPException(404, {"kode": "fitur_mati", "detail": "Tidak ditemukan"})
        return user

    def _pelari(request: Request, user: dict):
        from . import antrean_latar as AL
        alat = _alat(request, user)  # token permintaan ini, hanya di memori (putusan MASTER A)
        batas = BATAS_GILIRAN_BERKAS_LANGGANAN if getattr(putaran_fn().pemanggil, "jarak_jauh", False) else BATAS_GILIRAN_BERKAS

        async def jalankan(job):
            putaran_fn().gudang = gudang_fn()
            return await AL.jalankan_satu(job, koneksi_fn=koneksi_fn, penyimpanan=penyimpanan, gudang=gudang_fn(),
                                          putaran=putaran_fn(), alat=alat, batas_detik=batas)
        return lambda: AL.lanjutkan(user["tenant_id"], user["user_id"], koneksi_fn=koneksi_fn, jalankan=jalankan)

    @r.post("/antrean")
    async def antrean_unggah(request: Request, berkas: list[UploadFile] = File(...)):
        """Unggah banyak nota sekaligus: tiap berkas = satu pekerjaan = satu sesi anak; diproses di latar. 202 + daftar pekerjaan.
        Berkas sama (isi) oleh pengguna yang sama = pekerjaan lama (idempoten)."""
        from ...services import milkybook_antrean as MA
        user = await _pengguna_antrean(request)
        if _registri_rute().penerima_berkas(request.state.mb_fitur) is None:
            raise HTTPException(404, {"kode": "fitur_mati", "detail": "Tidak ditemukan"})
        if len(berkas) > MAKS_ANTREAN:
            raise HTTPException(422, {"kode": "berkas_terlalu_banyak", "detail": f"Maksimal {MAKS_ANTREAN} dokumen sekali unggah."})
        daftar = []
        for f in berkas:
            try:
                daftar.extend(LAMP.periksa_berkas([(f.filename, await f.read(LAMP.MAKS_BYTE + 1))]))
            except LAMP.GalatLampiran as g:
                raise HTTPException(g.status, {"kode": g.kode, "detail": g.pesan})
        t, u = user["tenant_id"], user["user_id"]
        hari_ini = await hari_ini_fn(t)
        gudang = gudang_fn()
        hasil = []
        for d in daftar:
            kunci = MA.kunci_idempoten(u, d["isi"])
            async with koneksi_fn() as c:
                lama = await c.fetchrow("SELECT 1 FROM milkybook_antrean WHERE tenant_id=$1 AND kunci_idempoten=$2", t, kunci)
            if lama:
                async with koneksi_fn() as c:
                    job, _ = await MA.tambah(c, t, u, "", {}, kunci)
                hasil.append(MA.tampil(job))
                continue
            s = await penyimpanan.buat(t, u, konteks=f"Hari ini {hari_ini.isoformat()}.", hari_ini=hari_ini)
            meta = (await LAMP.simpan_ke_sesi(gudang, s, [d]))[0]
            d["isi"] = b""
            await penyimpanan.simpan(s)
            await penyimpanan.ubah_meta(t, u, s.sesi_id, judul=f"Nota {d['nama']}"[:80])
            async with koneksi_fn() as c:
                job, _ = await MA.tambah(c, t, u, s.sesi_id, {k: meta[k] for k in ("id", "nama", "jenis", "ukuran", "path")}, kunci)
            hasil.append(MA.tampil(job))
        _latar(_pelari(request, user)())
        return JSONResponse({"pekerjaan": hasil}, status_code=202)

    @r.get("/antrean")
    async def antrean_daftar(request: Request):
        """Daftar pekerjaan pengguna (belum ditinjau) + jumlah siap (lencana "Tinjau (N)"). Poll ringan ini juga MELANJUTKAN
        pekerjaan 'antre'/'menunggu' dgn token pengguna yang sedang aktif (putusan MASTER C)."""
        from ...services import milkybook_antrean as MA
        user = await _pengguna_antrean(request)
        t, u = user["tenant_id"], user["user_id"]
        async with koneksi_fn() as c:
            jobs = await MA.daftar(c, t, u)
        for j in jobs:  # kartu sudah diputus (Setuju/Tolak/basi tanpa pengganti) -> keluar dari Tinjau
            if j["status"] != "siap":
                continue
            s = await penyimpanan.ambil(t, u, j["sesi_id"])
            nunggu = [k for k, v in (s.kartu if s else {}).items() if getattr(v.status, "value", v.status) == "menunggu"]
            async with koneksi_fn() as c:
                if not nunggu:
                    await MA.ditinjau(c, t, j["kartu_id"]); j["status"] = "ditinjau"
                elif j["kartu_id"] not in nunggu:  # kartu diubah -> kartu pengganti
                    await c.execute("UPDATE milkybook_antrean SET kartu_id=$3 WHERE tenant_id=$1 AND id=$2::uuid", t, j["id"], nunggu[-1])
                    j["kartu_id"] = nunggu[-1]
        jobs = [j for j in jobs if j["status"] != "ditinjau"]
        if any(j["status"] in ("antre", "menunggu") for j in jobs):
            _latar(_pelari(request, user)())
        return {"pekerjaan": [MA.tampil(j) for j in jobs], "siap": sum(1 for j in jobs if j["status"] == "siap")}

    @r.post("/sesi/{sesi_id}/berhenti")
    async def berhenti(sesi_id: str, request: Request):
        """Tombol stop / Esc saat bekerja. Tidak sibuk = 200 berhenti:false (idempoten, bukan galat).
        Antre yang belum dibaca dikembalikan {id_pesan, teks} untuk ditaruh lagi di kotak ketik."""
        user = await _pengguna(request)
        await _sesi(user, sesi_id)
        t, u = user["tenant_id"], user["user_id"]
        if not await penyimpanan.sibuk(t, u, sesi_id):
            return {"berhenti": False, "kode": "tidak_bekerja", "antre_dikembalikan": []}
        await penyimpanan.berhenti_minta(t, u, sesi_id)
        kembali = await penyimpanan.antre_tarik_semua(t, u, sesi_id)
        return {"berhenti": True, "antre_dikembalikan": [{"id_pesan": m["id_pesan"], "teks": m["teks"]} for m in kembali]}

    @r.delete("/sesi/{sesi_id}/antre/{id_pesan}")
    async def batal_antre(sesi_id: str, id_pesan: str, request: Request):
        """Esc di FE: batalkan pesan antre yang BELUM dibaca model."""
        user = await _pengguna(request)
        await _sesi(user, sesi_id)
        hasil = await penyimpanan.antre_batal(user["tenant_id"], user["user_id"], sesi_id, id_pesan)
        if hasil == "dibatalkan":
            return {"dibatalkan": True, "id_pesan": id_pesan}
        if hasil == "sudah_dibaca":
            return JSONResponse({"detail": "Pesan sudah dibaca Milkybook.", "kode": "antre_sudah_dibaca"}, status_code=409)
        raise HTTPException(404, "Pesan antre tidak ditemukan")

    async def _sesi_kartu(user, kartu_id):
        sid = await penyimpanan.sesi_untuk_kartu(user["tenant_id"], user["user_id"], kartu_id)
        if not sid:
            raise HTTPException(404, "Kartu tidak ditemukan")
        return sid

    async def _aksi_kartu(request, user, sid, kerja, masuk):
        try:
            return await _jalankan(request, user, sid, kerja, masuk, boleh_sisip=False)  # Setuju/Tolak atomik
        except SesiSibuk:
            raise HTTPException(409, "Percakapan ini sedang diproses. Tunggu sebentar.")

    @r.post("/kartu/{kartu_id}/setuju")
    async def setuju(kartu_id: str, request: Request):
        user = await _pengguna(request)
        sid = await _sesi_kartu(user, kartu_id)
        buat_pelaksana, izin = _alat(request, user)
        return await _aksi_kartu(request, user, sid, lambda s: putaran_fn().setujui(s, kartu_id, buat_pelaksana(), izin),
                                 {"jenis": "aksi_pengguna", "aksi": "setuju", "kartu_id": kartu_id})

    @r.post("/kartu/{kartu_id}/ubah")
    async def ubah(kartu_id: str, body: UbahKartu, request: Request):
        """#8 ubah isian langsung di kartu: pratinjau ulang, kartu lama BASI, kartu BARU (menggantikan). Nol model.
        X-Idempotency-Key: ulang = peristiwa respons pertama."""
        user = await _pengguna(request)
        sid = await _sesi_kartu(user, kartu_id)
        s = await _sesi(user, sid)
        kunci = request.headers.get("X-Idempotency-Key") or None
        if kunci and kunci in s.ubah_idem:
            return {"peristiwa": s.ubah_idem[kunci], "replay": True}
        cek = putaran_fn().periksa_ubah(s, kartu_id, body.payload)
        if cek:
            return JSONResponse({"kode": cek[1], "detail": cek[2]}, status_code=cek[0])
        buat_pelaksana, izin = _alat(request, user)
        return await _aksi_kartu(request, user, sid,
                                 lambda s: putaran_fn().ubah_kartu(s, kartu_id, body.payload, buat_pelaksana(), izin, kunci),
                                 {"jenis": "aksi_pengguna", "aksi": "ubah", "kartu_id": kartu_id})

    @r.post("/kartu/{kartu_id}/urungkan")
    async def urungkan(kartu_id: str, request: Request):
        """v5 langkah 5: hapus draf hasil kartu dalam batas waktu (paket memeriksa DRAF di server). Galat -> status_http peristiwa."""
        user = await _pengguna(request)
        sid = await _sesi_kartu(user, kartu_id)
        buat_pelaksana, _izin = _alat(request, user)
        return await _aksi_kartu(request, user, sid, lambda s: putaran_fn().urungkan(s, kartu_id, buat_pelaksana()),
                                 {"jenis": "aksi_pengguna", "aksi": "urungkan", "kartu_id": kartu_id})

    @r.post("/kartu/{kartu_id}/tolak")
    async def tolak(kartu_id: str, request: Request):
        user = await _pengguna(request)
        sid = await _sesi_kartu(user, kartu_id)
        return await _aksi_kartu(request, user, sid, lambda s: putaran_fn().tolak(s, kartu_id),
                                 {"jenis": "aksi_pengguna", "aksi": "tolak", "kartu_id": kartu_id})

    return r
