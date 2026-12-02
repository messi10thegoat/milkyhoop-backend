"""G14 aturan bank (usulan kategorisasi mutasi bank; tak pernah memposting sendiri)."""
from typing import Any, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SyaratAturan(BaseModel):
    medan: Literal["keterangan", "nominal"]
    op: Literal["mengandung", "sama_dengan", "diawali", "diakhiri", "lebih_dari", "kurang_dari", "antara"]
    nilai: Any


class TindakanAturan(BaseModel):
    jenis: Literal["uang_masuk", "uang_keluar", "pribadi"]
    akun_id: Optional[UUID] = None
    catatan: Optional[str] = Field(None, max_length=500)


class AturanBuat(BaseModel):
    nama: str = Field(..., min_length=1, max_length=120)
    arah: Optional[Literal["masuk", "keluar"]] = None
    syarat: List[SyaratAturan]
    logika: Literal["semua", "salah_satu"] = "semua"
    tindakan: TindakanAturan
    prioritas: int = Field(100, ge=1, le=9999)
    semua_rekening: bool = False


class AturanUbah(BaseModel):
    nama: Optional[str] = Field(None, min_length=1, max_length=120)
    arah: Optional[Literal["masuk", "keluar"]] = None
    ubah_arah: bool = False
    syarat: Optional[List[SyaratAturan]] = None
    logika: Optional[Literal["semua", "salah_satu"]] = None
    tindakan: Optional[TindakanAturan] = None
    prioritas: Optional[int] = Field(None, ge=1, le=9999)
    aktif: Optional[bool] = None


class UjiAturan(BaseModel):
    mutasi_id: UUID


class AturanItem(BaseModel):
    id: str
    bank_account_id: Optional[str] = None
    nama: str
    arah: Optional[str] = None
    syarat: List[dict]
    logika: str
    tindakan: dict
    prioritas: int
    aktif: bool
    ringkas_text: Optional[str] = None


class DaftarAturanResponse(BaseModel):
    success: bool = True
    items: List[AturanItem]
    total: int


class AturanResponse(BaseModel):
    success: bool = True
    data: AturanItem


class UjiAturanResponse(BaseModel):
    success: bool = True
    cocok: Optional[AturanItem] = None
    usulan: Optional[dict] = None
