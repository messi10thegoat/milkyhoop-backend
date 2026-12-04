"""4 Des 2026 (putusan MASTER, GO A1): POST /sessions/{id}/categorize + aksi agen categorize_statement + _auto_categorize + varian kartu kategorisasi DIHAPUS
(selalu 500 sejak ditulis, 72 jam nol pemakaian, menulis jurnal rekonsiliasi di luar rancangan). Baris koran tanpa tagihan/faktur cocok: TIDAK ada aksi tulis; LLM
menjelaskan 'catat manual lewat Kas & Bank' + tawarkan Lewati. Kategorisasi saat rekon kembali sebagai fitur baru berflag dgn GO uang."""
import inspect
import os
import pathlib
import re

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
KATA = ("categorize_statement", "category_suggestion", "_auto_categorize", "CategorizeRequest", "/categorize", "recon_categorize", "CATEGORIZE_STATEMENT")


def test_rute_dan_simbol_categorize_hilang_dari_router_rekon():
    from app.routers import bank_reconciliation as BR
    rute = {(m, r.path) for r in BR.router.routes for m in getattr(r, "methods", ())}
    assert ("POST", "/sessions/{session_id}/categorize") not in rute
    assert not hasattr(BR, "categorize_statement_line") and not hasattr(BR, "CategorizeRequest")
    for sisa in ("/sessions/{session_id}/complete", "/sessions/{session_id}/match", "/sessions/{session_id}/auto-match", "/sessions/{session_id}/import"):
        assert ("POST", sisa) in rute                                       # rute tetangga utuh
    assert BR.PENANDA_REKON_LAMA_PAGAR == "rekon-lama-pagar-w20261110"      # konstanta di antara endpoint & blok_selesai tak ikut terhapus


def test_tidak_ada_sisa_referensi_di_kode_selain_komentar():
    sisa = []
    for f in APP.rglob("*.py"):
        for n, baris in enumerate(f.read_text().splitlines(), 1):
            if any(k in baris for k in KATA) and not baris.lstrip().startswith("#"):
                sisa.append(f"{f.relative_to(APP)}:{n}: {baris.strip()[:80]}")
    assert sisa == [], sisa


def test_peta_izin_dan_inventaris_tak_menunjuk_categorize():
    assert "categorize" not in (APP / "middleware" / "permission_middleware.py").read_text()
    assert "categorize" not in (APP.parent / "tests" / "unit" / "inventaris_rute_tulis.txt").read_text()


def test_instruksi_baris_tak_cocok_tanpa_aksi_tulis_dan_arahkan_catat_manual():
    from app.services.unified_agent.workflow_engine import _build_propose_instruction as bi
    kw = dict(statement_line={"id": "L1", "date": "2026-12-04", "description": "BIAYA ADM", "amount": 6500}, bank_account_id="b", bank_account_name="BCA", session_id="s")
    t = bi(bill_suggestion=None, invoice_suggestion=None, **kw)
    assert "JANGAN panggil propose_direct_action" in t and "Kas & Bank" in t and "Lewati" in t and "categorize" not in t.lower()
    # tagihan/faktur cocok tetap diusulkan seperti dulu
    b = bi(bill_suggestion={"vendor_id": "v", "bill_id": "b1", "vendor_name": "PT A", "bill_number": "B-1", "bill_amount": 6500, "amount_due": 6500, "confidence": "HIGH"}, invoice_suggestion=None, **kw)
    assert "action_key='create_bill_payment'" in b
    i = bi(bill_suggestion=None, invoice_suggestion={"allocation_type": "single", "customer_id": "c", "customer_name": "C", "invoice_id": "i1", "invoice_number": "F-1", "amount_due": 6500, "confidence": "HIGH"}, **kw)
    assert "action_key='create_receive_payment'" in i


def test_kartu_review_tanpa_parameter_kategori():
    from app.services.unified_agent import tool_executor as TE
    assert "category_suggestion" not in inspect.signature(TE._build_review_card).parameters
    assert "category_suggestion" not in inspect.signature(TE._build_journal_preview).parameters
    line = {"description": "x", "date": "2026-12-04", "amount": 6500, "is_credit": False}
    k = TE._build_review_card(line, {"bill_number": "B-1", "vendor_name": "A", "amount_due": 6500, "confidence": "HIGH"}, None, "BCA", 1, 3)
    assert k["confirm_label"] == "Ok, cocokkan" and k["cancel_label"] == "Lewati" and k["match"]["type"] == "bill"
    assert k["journal_lines"][0]["account"] == "Hutang Usaha"
    k0 = TE._build_review_card(line, None, None, "BCA", 1, 3)
    assert k0["match"] is None and k0["journal_lines"] == [] and "kategorisasi" not in k0["title_label"] and k0["confirm_label"] == "Ok"
