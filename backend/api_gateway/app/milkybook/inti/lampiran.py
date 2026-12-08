"""Lampiran pesan Milkybook (paket pembelian, putusan pemilik LANGSUNG 30 Nov 2026; pagar MASTER 30 Nov).

- Tipe dari TANDA TANGAN BYTE (bukan nama/Content-Type klien): PDF, JPEG, PNG, WebP (yang dibaca model & diterima lampiran bill).
- Batas = batas lampiran bill (5 MB) supaya setiap berkas yang diterima bisa dipasang ke faktur; maks 3 berkas per pesan.
- Gudang: MinIO lewat storage_service yang ADA (put/get/delete server-side; TIDAK ada presign ke klien, BUG-478), kunci
  ber-tenant `milkybook-staging/{tenant}/{sesi}/{id}`. Sesudah terpasang ke dokumen, salinan staging dihapus.
- Isi berkas TIDAK pernah dicatat (log/audit/sesi): yang tersimpan di sesi hanya metadata + sha256 + path gudang.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid
from typing import List, Optional, Protocol

MAKS_BERKAS = 3
MAKS_BYTE = 5 * 1024 * 1024  # == batas POST /api/bills/{id}/attachments
_TANDA = (
    (b"%PDF-", "application/pdf"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
)


class GalatLampiran(Exception):
    def __init__(self, status: int, kode: str, pesan: str):
        super().__init__(pesan)
        self.status, self.kode, self.pesan = status, kode, pesan


def jenis_dari_byte(isi: bytes) -> Optional[str]:
    for tanda, jenis in _TANDA:
        if isi.startswith(tanda):
            return jenis
    if len(isi) >= 12 and isi[:4] == b"RIFF" and isi[8:12] == b"WEBP":
        return "image/webp"
    return None


def periksa_berkas(berkas: List[tuple]) -> List[dict]:
    """berkas = [(nama, isi_bytes)] -> [{nama, jenis, ukuran, sha256, isi}] atau GalatLampiran (berkas pertama yang salah)."""
    if not berkas:
        raise GalatLampiran(422, "berkas_kosong", "Lampirkan minimal satu berkas.")
    if len(berkas) > MAKS_BERKAS:
        raise GalatLampiran(422, "berkas_terlalu_banyak", f"Maksimal {MAKS_BERKAS} berkas per pesan.")
    hasil = []
    for nama, isi in berkas:
        nama = (nama or "berkas").replace("/", "_").replace("\\", "_")[-120:]
        if len(isi) > MAKS_BYTE:
            raise GalatLampiran(413, "berkas_terlalu_besar", f"{nama}: ukuran melebihi 5 MB.")
        jenis = jenis_dari_byte(isi)
        if jenis is None:
            raise GalatLampiran(415, "tipe_tak_didukung", f"{nama}: gunakan PDF, JPG, PNG, atau WebP.")
        hasil.append({"nama": nama, "jenis": jenis, "ukuran": len(isi), "sha256": hashlib.sha256(isi).hexdigest(), "isi": isi})
    return hasil


def blok_model(b: dict) -> dict:
    """Blok Messages API untuk satu berkas (hanya untuk giliran berjalan; tak pernah disimpan)."""
    data = base64.standard_b64encode(b["isi"]).decode()
    if b["jenis"] == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}, "title": b["nama"]}
    return {"type": "image", "source": {"type": "base64", "media_type": b["jenis"], "data": data}}


def label_id(m: dict) -> dict:
    """Teks pendamping SEBELUM tiap blok berkas: id lampiran untuk `lampiran_ids` tool tulis (BUG-489). Teks, jadi TETAP di riwayat
    sesudah blok berkas dibuang -> model tetap tahu id tiap dokumen di giliran berikutnya."""
    return {"type": "text", "text": f"[lampiran_id: {m['id']} · {m['nama']}]"}


def penanda(daftar: List[dict]) -> str:
    return "[lampiran sudah dibaca; isinya tidak disimpan: " + ", ".join(f"{d['nama']} ({d['jenis']}, {d['ukuran']} B, lampiran_id {d['id']})" for d in daftar) + "]"


class Gudang(Protocol):
    async def simpan(self, tenant_id: str, sesi_id: str, id_: str, jenis: str, isi: bytes) -> str: ...
    async def ambil(self, path: str) -> bytes: ...
    async def hapus(self, path: str) -> None: ...


class GudangMemori:
    """Tes / dev."""

    def __init__(self):
        self.isi: dict = {}

    async def simpan(self, tenant_id, sesi_id, id_, jenis, isi):
        path = f"milkybook-staging/{tenant_id}/{sesi_id}/{id_}"
        self.isi[path] = isi
        return path

    async def ambil(self, path):
        return self.isi[path]

    async def hapus(self, path):
        self.isi.pop(path, None)


class GudangMinio:
    """Produksi: storage_service yang ADA (boto3 server-side; nol URL ke klien)."""

    async def simpan(self, tenant_id, sesi_id, id_, jenis, isi):
        from ...services.storage_service import get_storage_service
        st = get_storage_service()
        await st.ensure_bucket_exists()
        path = f"milkybook-staging/{tenant_id}/{sesi_id}/{id_}"
        await asyncio.to_thread(st.client.put_object, Bucket=st.config.bucket, Key=path, Body=isi, ContentType=jenis)
        return path

    async def ambil(self, path):
        from ...services.storage_service import get_storage_service
        st = get_storage_service()
        return await asyncio.to_thread(lambda: st.client.get_object(Bucket=st.config.bucket, Key=path)["Body"].read())

    async def hapus(self, path):
        from ...services.storage_service import get_storage_service
        await get_storage_service().delete_file(path)


PRATINJAU_PX = 480
PRATINJAU_MAKS_PIKSEL = 40_000_000   # >40 MP = tanpa pratinjau (pagar bom-dekompresi; dicek dari kepala SEBELUM decode)
PRATINJAU_FORMAT = frozenset({"JPEG", "PNG", "WEBP"})
PRATINJAU_BATAS_DETIK = 5
# kolom nota 'Asli' di Tinjau final (prototipe KUNCI): cukup tajam untuk zoom 150-300% (pemilik 8 Des); ikut umur percakapan
BACA_PX = 1600


class TanpaPratinjau(Exception):
    pass


def thumbnail(isi: bytes, px: int = 0, mutu: int = 80) -> bytes:
    """Gambar -> JPEG <= px (bawaan PRATINJAU_PX=480; BACA_PX untuk kolom nota) sisi terpanjang (orientasi EXIF dihormati). Hanya JPEG/PNG/WebP; dimensi dicek dari kepala sebelum
    decode (bom-dekompresi -> TanpaPratinjau). Isi tak pernah dicatat."""
    import io
    import warnings

    from PIL import Image, ImageOps
    if len(isi) > MAKS_BYTE:
        raise TanpaPratinjau("terlalu besar")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            im = Image.open(io.BytesIO(isi), formats=sorted(PRATINJAU_FORMAT))
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
            raise TanpaPratinjau("bom") from e
        with im:
            if im.format not in PRATINJAU_FORMAT:
                raise TanpaPratinjau("format")
            w, h = im.size
            if w * h > PRATINJAU_MAKS_PIKSEL:
                raise TanpaPratinjau("dimensi")
            px = px or PRATINJAU_PX
            im.draft("RGB", (px * 2, px * 2))
            kecil = ImageOps.exif_transpose(im).convert("RGB")
    kecil.thumbnail((px, px))
    out = io.BytesIO()
    kecil.save(out, "JPEG", quality=mutu, optimize=True)
    return out.getvalue()


async def simpan_ke_sesi(gudang: Gudang, sesi, daftar: List[dict]) -> List[dict]:
    """Simpan berkas ke gudang + catat METADATA di sesi (tanpa isi). -> metadata yang ditambahkan."""
    meta = []
    unggah = uuid.uuid4().hex  # UX-04: satu kiriman = satu batch; pilih_lampiran memakai batch TERBARU
    for b in daftar:
        id_ = uuid.uuid4().hex
        path = await gudang.simpan(sesi.tenant_id, sesi.sesi_id, id_, b["jenis"], b["isi"])
        m = {"id": id_, "nama": b["nama"], "jenis": b["jenis"], "ukuran": b["ukuran"], "sha256": b["sha256"],
             "path": path, "status": "staging", "unggah": unggah}
        # pratinjau riwayat ala Claude web (pemilik LANGSUNG 6 Des): GAMBAR -> thumbnail kecil TERPISAH dari staging (staging dihapus saat
        # terpasang; pratinjau ikut umur percakapan). Gagal = tanpa pratinjau (FE kartu berkas), tak pernah memblok pesan.
        if b["jenis"].startswith("image/"):
            try:
                kecil = await asyncio.wait_for(asyncio.to_thread(thumbnail, b["isi"]), PRATINJAU_BATAS_DETIK)
                m["pratinjau"] = await gudang.simpan(sesi.tenant_id, sesi.sesi_id, id_ + "-pratinjau", "image/jpeg", kecil)
            except Exception:  # noqa: BLE001
                pass
            try:
                besar = await asyncio.wait_for(asyncio.to_thread(thumbnail, b["isi"], BACA_PX, 85), PRATINJAU_BATAS_DETIK)
                m["pratinjau_besar"] = await gudang.simpan(sesi.tenant_id, sesi.sesi_id, id_ + "-baca", "image/jpeg", besar)
            except Exception:  # noqa: BLE001
                pass
        sesi.lampiran.append(m)
        meta.append(m)
    return meta
