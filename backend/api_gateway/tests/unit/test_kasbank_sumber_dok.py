"""dokumen_sumber di daftar mutasi: reference_id gaji/refund -> dokumen induk."""
import asyncio
import uuid

from app.schemas.bank_accounts import BankTransactionListItem
from app.services import kasbank_sumber_dok as K

REF = [uuid.uuid4() for _ in range(4)]


class Kon:
    def __init__(self):
        self.q = []

    async def fetch(self, sql, tid, ids):
        self.q.append((sql, tid, ids))
        assert "x.tenant_id = $1" in sql and "d.tenant_id = x.tenant_id" in sql
        return [{"ref": i, "id": uuid.UUID(int=7), "nomor": "N-1"} for i in ids if i != REF[3]]


def test_tiga_jenis_satu_kueri_per_jenis_dan_baris_lain_dilewati():
    rows = [{"id": "a", "reference_type": "payroll_payment", "reference_id": REF[0]},
            {"id": "b", "reference_type": "CREDIT_NOTE_REFUND", "reference_id": REF[1]},
            {"id": "c", "reference_type": "vendor_credit_refund", "reference_id": REF[2]},
            {"id": "d", "reference_type": "vendor_credit_refund", "reference_id": REF[3]},      # dokumen tak ditemukan
            {"id": "e", "reference_type": "expense", "reference_id": REF[0]},
            {"id": "f", "reference_type": None, "reference_id": None}]
    c = Kon()
    h = asyncio.run(K.hitung(c, "t", rows))
    assert {k: v["tipe"] for k, v in h.items()} == {"a": "payroll_run", "b": "credit_note", "c": "vendor_credit"}
    assert h["a"] == {"tipe": "payroll_run", "id": str(uuid.UUID(int=7)), "nomor": "N-1"} and len(c.q) == 3


def test_skema_tak_membuang_medan():
    assert "dokumen_sumber" in BankTransactionListItem.model_fields
