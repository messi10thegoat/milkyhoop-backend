# backend/api_gateway/app/services/pdf_service.py
"""
PDF Generation Service - WeasyPrint-based HTML to PDF conversion.
"""

import base64
import io
import logging
import re
from functools import lru_cache
from pathlib import Path
from dataclasses import dataclass
from typing import Optional, Dict, Any
from datetime import datetime, date

from jinja2 import Environment, FileSystemLoader

from . import teks_galat as _tg
from weasyprint import HTML, CSS
from weasyprint.text.fonts import FontConfiguration

logger = logging.getLogger(__name__)

# Template directory (relative to this file)
TEMPLATE_DIR = Path(__file__).parent.parent / "templates" / "pdf"


# ── Pemilihan template faktur ────────────────────────────────────────────
#
# Bawaan milik TENANT (`Tenant.pdf_template`, V237); parameter cetak
# `?template=` MENANG atasnya. Dua-duanya perlu:
#   - bawaan saja -> pengguna yang mengganti gaya tak bisa lagi mencetak ulang
#     faktur lama dengan tampilan aslinya, padahal faktur SUDAH DIKIRIM ke
#     pelanggan;
#   - parameter saja -> tak ada bawaan, dan setiap pemanggil harus tahu, jadi
#     kebijakan milik tenant berpindah ke klien.
TEMPLATE_FAKTUR = {
    "a": "sales_invoice.html",    # tampilan yang sudah berjalan; TIDAK diubah
    "b": "sales_invoice_b.html",  # gaya faktur industri klasik
}



def format_qty(v) -> str:
    """Kuantitas di PDF: tanpa nol ekor, koma desimal, titik ribuan (teks_galat.qty). Kosong -> ''."""
    if v is None or v == "":
        return ""
    return _tg.qty(v)

class TemplateTidakDikenal(ValueError):
    """Nilai template di luar TEMPLATE_FAKTUR. Di tepi HTTP menjadi 422."""


def pilih_template(bawaan_tenant, override=None) -> str:
    """Kembalikan 'a'|'b'. `override` (dari `?template=`) menang atas bawaan.

    Nilai tak dikenal DITOLAK, tidak diam-diam jatuh ke 'a'. Jatuh diam-diam
    berarti pengguna yang salah ketik menerima faktur bergaya LAIN tanpa tanda
    apa pun -- dan faktur adalah dokumen yang dikirim ke pelanggan, jadi
    "diam-diam berbeda" lebih buruk daripada "gagal terang-terangan".

    Nilai KOSONG pada override diperlakukan sebagai TIDAK DIKIRIM (pakai
    bawaan), bukan sebagai nilai tak dikenal: `?template=` tanpa isi adalah
    bentuk yang wajar keluar dari klien yang membangun query string.
    """
    if override is not None and str(override).strip() != "":
        nilai = str(override).strip().lower()
        if nilai not in TEMPLATE_FAKTUR:
            raise TemplateTidakDikenal(
                f"template '{override}' tidak dikenal; pilihan: "
                + ", ".join(sorted(TEMPLATE_FAKTUR))
            )
        return nilai

    bawaan = (bawaan_tenant or "a").strip().lower()
    # Bawaan tenant yang tak dikenal TIDAK dilempar: kolomnya sudah dijaga
    # CHECK di basis data, jadi nilai asing di sini berarti data lama atau
    # basis data yang di-rollback -- dan menolak MENCETAK karena itu merugikan
    # pengguna yang tak melakukan apa pun. Jatuh ke 'a' dan catat.
    if bawaan not in TEMPLATE_FAKTUR:
        logger.warning(
            "[PDF] pdf_template tenant tak dikenal (%r) -> memakai 'a'", bawaan_tenant
        )
        return "a"
    return bawaan


# P3b (putusan pemilik 1 Okt 2026): font Inter untuk SEMUA dokumen SO lewat fonts.css + FontConfiguration.
# Template faktur B (gaya industri, metrik Arial -> Liberation Sans) dan laporan keuangan (DejaVu) TIDAK berubah.
CSS_DOKUMEN = ("fonts.css", "invoice.css", "dokumen.css")   # dokumen.css TERAKHIR = token cetak satu sumber (margin, logo)
# 7 Okt 2026: PDF Penawaran templat BARU (SPEC pemilik) -- gaya sendiri, invoice.css bersama TIDAK dimuat.
CSS_PENAWARAN = ("fonts.css", "penawaran.css", "dokumen.css")
CSS_KWITANSI = CSS_DOKUMEN + ("kwitansi.css",)   # kwitansi.css SESUDAH dokumen.css: @page setengah A4 sendiri menang (dikecualikan)


@lru_cache(maxsize=32)
def logo_rapat(data_uri: Optional[str]) -> Optional[str]:
    """Pangkas pinggiran POLOS logo (warna piksel sudut, juga transparan) -> kotak logo = isi gambar, nama usaha rapat di
    bawahnya (FPB nyata grapgrap 4 Nov 2026: PNG 295x295 dengan isi hanya baris 88-208 -> celah ~45 px). Gagal / tanpa
    pinggiran = data asli; berkas logo tenant tidak diubah. Dipakai _partials/kop_usaha (FPB, PO, ND) + kwitansi.html."""
    if not data_uri or ";base64," not in data_uri:
        return data_uri
    try:
        from PIL import Image, ImageChops
        im = Image.open(io.BytesIO(base64.b64decode(data_uri.split(",", 1)[1]))).convert("RGBA")
        beda = ImageChops.difference(im, Image.new("RGBA", im.size, im.getpixel((0, 0))))
        kotak = beda.convert("L").point(lambda v: 255 if v > 16 else 0).getbbox()   # >16: derau JPEG di latar bukan isi
        if not kotak or kotak == (0, 0) + im.size:
            return data_uri
        b = io.BytesIO()
        im.crop(kotak).save(b, "PNG")
        return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()
    except Exception:
        logger.warning("[PDF] logo tak bisa dipangkas; dipakai apa adanya", exc_info=True)
        return data_uri


@dataclass(frozen=True)
class Render:
    """Satu dokumen yang SUDAH dirender jadi HTML (P3 SO-dokumen, 1 Okt 2026).

    SATU sumber untuk PDF (tulis_pdf) DAN HTML layar (html_layar): keduanya memakai string `html` yang SAMA,
    jadi isi panel = isi PDF. css = nama berkas di TEMPLATE_DIR (urutan dipertahankan); font = pasang
    FontConfiguration (tanpa itu WeasyPrint DIAM-DIAM mengabaikan @font-face)."""
    html: str
    css: tuple
    font: bool = False


class PDFService:
    """Generate PDFs from HTML templates using WeasyPrint."""

    # Indonesian month names
    MONTHS_ID = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "Mei",
        "Jun",
        "Jul",
        "Agu",
        "Sep",
        "Okt",
        "Nov",
        "Des",
    ]

    # Status translations
    STATUS_LABELS = {
        "draft": "DRAFT",
        "posted": "TERBIT",
        "unpaid": "TERBIT",
        "partial": "SEBAGIAN",
        "paid": "LUNAS",
        "overdue": "JATUH TEMPO",
        "void": "BATAL",
    }

    def __init__(self):
        self.jinja_env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            autoescape=True,
        )
        # Register custom filters
        self.jinja_env.filters["currency"] = self.format_currency
        # Filter BARU, bukan perubahan `currency`: template A memakai format
        # tanpa desimal dan tidak boleh ikut berubah. Faktur gaya industri
        # menuntut dua desimal (12.500,00) karena harga satuan bisa pecahan.
        self.jinja_env.filters["currency2"] = self.format_currency2
        # 3h/3f: `rupiah(v, dokumen_bersen)` -- dua desimal HANYA bila dokumennya bersen,
        # selain itu PERSIS `currency` (tata letak dokumen bulat tak berubah).
        self.jinja_env.filters["rupiah"] = (
            lambda v, bersen=False: self.format_currency2(v) if bersen else self.format_currency(v)
        )
        # JUMLAH BARIS (V427): harga satuan berdesimal HANYA bila bukan bilangan bulat (236.538,46), selain itu persis
        # `currency` (236.538). Per nilai, supaya dokumen bulat tak berubah tata letaknya.
        self.jinja_env.filters["harga"] = (
            lambda v: self.format_currency2(v) if self.money_has_cents(v) else self.format_currency(v)
        )
        # 14 Okt 2026: kuantitas SATU format semua PDF ('25' / '2,5' / '1.250'; dulu '25.0000', '2.5', '1e+06',
        # bahkan dibulatkan lewat `currency`) = teks_galat.qty, standar pesan galat.
        self.jinja_env.filters["qty"] = format_qty
        self.jinja_env.filters["date_id"] = self.format_date_indonesian
        self.jinja_env.filters["date_full"] = self.format_date_full
        self.jinja_env.filters["date_short"] = self.format_date_short
        # PDF keluarga (3 Nov 2026): terbilang SATU sumber (utils.terbilang) untuk semua templat
        from ..utils.terbilang import terbilang_rupiah
        self.jinja_env.filters["terbilang"] = terbilang_rupiah
        # PDF seragam 4 Nov 2026: ringkasan angka SATU sumber (Subtotal = SIGMA kolom Total baris) -> _partials/ringkasan.html
        from . import ringkasan_cetak
        self.jinja_env.globals["RC"] = ringkasan_cetak
        self.jinja_env.filters["logo_rapat"] = logo_rapat   # kop pola Accurate (_partials/kop_usaha) + kwitansi

    @classmethod
    def format_date_short(cls, date_value: Any) -> str:
        """Format date to short form (e.g., Mar 2026 or 19 Mar 2026)."""
        if not date_value:
            return "-"
        try:
            from datetime import date, datetime

            if isinstance(date_value, str):
                # Handle YYYY-MM format
                if len(date_value) == 7 and "-" in date_value:
                    parts = date_value.split("-")
                    months = [
                        "Jan",
                        "Feb",
                        "Mar",
                        "Apr",
                        "Mei",
                        "Jun",
                        "Jul",
                        "Agt",
                        "Sep",
                        "Okt",
                        "Nov",
                        "Des",
                    ]
                    return f"{months[int(parts[1])-1]} {parts[0]}"
                date_value = datetime.fromisoformat(date_value.replace("Z", "+00:00"))
            if isinstance(date_value, (date, datetime)):
                months = [
                    "Jan",
                    "Feb",
                    "Mar",
                    "Apr",
                    "Mei",
                    "Jun",
                    "Jul",
                    "Agt",
                    "Sep",
                    "Okt",
                    "Nov",
                    "Des",
                ]
                return (
                    f"{date_value.day} {months[date_value.month-1]} {date_value.year}"
                )
            return str(date_value)
        except Exception:
            return str(date_value) if date_value else "-"

    @staticmethod
    def format_currency(amount: Any) -> str:
        """
        Format amount as IDR currency (e.g., 1.500.000).

        Args:
            amount: Number to format (int, float, Decimal, or None)

        Returns:
            Formatted string with Indonesian thousand separator
        """
        try:
            value = float(amount) if amount else 0
            return f"{value:,.0f}".replace(",", ".")
        except (ValueError, TypeError):
            return "0"

    @staticmethod
    def money_has_cents(*values: Any) -> bool:
        """3h/3f: True bila SALAH SATU nominal punya sen. Dokumen bersen yang dicetak bulat per
        baris menghasilkan baris yang tak menjumlah ke Total (terukur: faktur 12% @11/12)."""
        from decimal import Decimal, InvalidOperation
        for v in values:
            if v is None or isinstance(v, bool):
                continue
            try:
                dv = Decimal(str(v))
            except (InvalidOperation, ValueError):
                continue
            if dv != dv.to_integral_value():
                return True
        return False

    @staticmethod
    def format_currency2(amount: Any) -> str:
        """Format uang gaya faktur industri: 12.500,00 / 19.875.000,00.

        Pemisah ribuan TITIK, desimal KOMA, dua angka desimal SELALU. Nol
        desimal yang dibuang membuat 12.500,50 tercetak 12.501 -- selisih yang
        baru ketahuan saat pelanggan menjumlahkan sendiri.
        """
        try:
            value = float(amount) if amount else 0.0
        except (TypeError, ValueError):
            value = 0.0
        return f"{value:,.2f}".replace(",", "\x00").replace(".", ",").replace("\x00", ".")

    @classmethod
    def format_date_full(cls, date_value: Any) -> str:
        """04 September 2026 -- nama bulan PENUH, tanggal dua digit."""
        if not date_value:
            return ""
        d = date_value
        if isinstance(d, str):
            try:
                d = datetime.fromisoformat(d.replace("Z", "+00:00"))
            except ValueError:
                return str(date_value)
        bulan = [
            "Januari", "Februari", "Maret", "April", "Mei", "Juni",
            "Juli", "Agustus", "September", "Oktober", "November", "Desember",
        ]
        try:
            return f"{d.day:02d} {bulan[d.month - 1]} {d.year}"
        except (AttributeError, IndexError):
            return str(date_value)

    @classmethod
    def format_date_indonesian(cls, date_value: Any) -> str:
        """
        Format date to Indonesian locale (e.g., 19 Jan 2026).

        Args:
            date_value: Date as string, date, or datetime object

        Returns:
            Formatted date string or "-" if None
        """
        if not date_value:
            return "-"

        try:
            if isinstance(date_value, str):
                # Handle ISO format (YYYY-MM-DD or with time)
                date_str = date_value.split("T")[0]
                dt = datetime.strptime(date_str, "%Y-%m-%d")
            elif isinstance(date_value, datetime):
                dt = date_value
            elif isinstance(date_value, date):
                dt = datetime.combine(date_value, datetime.min.time())
            else:
                return str(date_value)

            return f"{dt.day} {cls.MONTHS_ID[dt.month - 1]} {dt.year}"
        except Exception as e:
            logger.warning(f"Failed to format date {date_value}: {e}")
            return str(date_value)

    _STATUS_BATAL = frozenset({"void", "voided", "cancelled"})

    def _tanda_batal(self, doc: Dict[str, Any]):
        """Konteks tanda DIBATALKAN (templates/pdf/_partials/tanda_batal.html) atau None bila dokumen hidup.
        Tanggal = voided_at / cancelled_at dalam WIB (Asia/Jakarta; kolomnya UTC); alasan bila tersimpan."""
        if str(doc.get("status") or "").lower() not in self._STATUS_BATAL:
            return None
        tgl = doc.get("voided_at") or doc.get("cancelled_at")
        if isinstance(tgl, str):
            try:
                tgl = datetime.fromisoformat(tgl.replace("Z", "+00:00"))
            except ValueError:
                pass
        if isinstance(tgl, datetime) and tgl.tzinfo is not None:
            from zoneinfo import ZoneInfo
            tgl = tgl.astimezone(ZoneInfo("Asia/Jakarta"))
        alasan = doc.get("voided_reason") or doc.get("void_reason") or doc.get("cancelled_reason")
        return {
            "tanggal": self.format_date_full(tgl) if tgl else None,
            "alasan": (str(alasan).strip() or None) if alasan else None,
        }

    def _lembar_gaya(self, r: Render, font_config=None) -> list:
        lembar = []
        for nama in r.css:
            path = TEMPLATE_DIR / nama
            if path.exists():
                lembar.append(CSS(filename=str(path), font_config=font_config) if font_config else CSS(filename=str(path)))
        return lembar

    def dokumen(self, r: Render):
        """weasyprint Document (sudah ditata) -- dipakai tulis_pdf, geometri halaman html_layar, dan PDF gabungan."""
        if r.font:
            fc = FontConfiguration()
            return HTML(string=r.html).render(stylesheets=self._lembar_gaya(r, fc), font_config=fc)
        return HTML(string=r.html).render(stylesheets=self._lembar_gaya(r))

    def tulis_pdf(self, r: Render) -> bytes:
        """PDF dari Render -- SATU penulis untuk semua dokumen SO (faktur, penawaran, proforma, SJ, kwitansi).
        Bentuk panggilan SAMA dengan sebelum P3 (HTML(...).write_pdf(stylesheets[, font_config]))."""
        if r.font:
            fc = FontConfiguration()
            return HTML(string=r.html).write_pdf(stylesheets=self._lembar_gaya(r, fc), font_config=fc)
        return HTML(string=r.html).write_pdf(stylesheets=self._lembar_gaya(r))

    # ── HTML layar (panel dokumen P4): string HTML YANG SAMA dengan PDF ──────────────────────────────────────
    FONT_PUBLIK = "/api/public/fonts/"

    _CSS_TEKS: Dict[str, str] = {}

    def _css_teks(self, nama: str) -> str:
        if nama in self._CSS_TEKS:
            return self._CSS_TEKS[nama]
        self._CSS_TEKS[nama] = self._css_teks_baca(nama)
        return self._CSS_TEKS[nama]

    def _css_teks_baca(self, nama: str) -> str:
        teks = (TEMPLATE_DIR / nama).read_text(encoding="utf-8")
        # url("fonts/X.ttf") relatif terhadap berkas CSS (WeasyPrint) -> rute font publik (browser tak membawa JWT
        # untuk unduhan font CSS).
        return re.sub(r'url\("fonts/([^"]+)"\)', lambda m: f'url("{self.FONT_PUBLIK}{m.group(1)}")', teks)

    def kertas(self, r: Render) -> str:
        lebar, tinggi = self.geometri(r)[:2]
        return "A5-landscape" if lebar > tinggi else "A4"

    _GEOMETRI: Dict[str, tuple] = {}

    def geometri(self, r: Render) -> tuple:
        """(lebar, tinggi, margin atas/kanan/bawah/kiri) halaman pertama, px CSS.

        1 Okt 2026 (ukur: GET /documents/*/html 200-430 ms HANYA untuk tata letak WeasyPrint penuh demi geometri):
        geometri ditentukan @page (lembar gaya + <style> di <head>), BUKAN isi -> tata letak <head> dengan <body>
        KOSONG + cache per isi <head> tanpa <title> (judul memuat nomor dokumen) + css + font. Kesetaraan dengan tata
        letak penuh diukur di 25 dokumen nyata (lihat commit)."""
        kepala = r.html.split("<body", 1)[0]
        kunci = "\0".join((re.sub(r"<title>.*?</title>", "", kepala, flags=re.S), *r.css, str(r.font)))
        g = self._GEOMETRI.get(kunci)
        if g is None:
            hal = self.dokumen(Render(kepala + "<body></body></html>", r.css, r.font)).pages[0]
            b = hal._page_box
            g = (hal.width, hal.height, b.margin_top, b.margin_right, b.margin_bottom, b.margin_left)
            if len(self._GEOMETRI) < 256:  # beberapa template x varian <head>; batas keras terhadap kebocoran
                self._GEOMETRI[kunci] = g
        return g

    def html_layar(self, r: Render) -> str:
        """HTML untuk panel (P3e, 02-DATA-DAN-API §Render): `r.html` YANG SAMA dengan PDF + lembar gaya PDF disisipkan
        SESUDAH gaya inline dokumen (urutan yang sama dengan WeasyPrint: stylesheets= menyusul gaya dokumen) + kertas
        selebar/setinggi halaman PDF dengan padding = margin @page -- geometri dibaca dari TATA LETAK WeasyPrint
        (halaman pertama), bukan ditebak per template. "Halaman x dari y" hidup di kotak margin @page -> tak tampil
        di browser (putusan pemilik #9: hanya di PDF)."""
        lebar, tinggi, m_atas, m_kanan, m_bawah, m_kiri = self.geometri(r)
        gaya = "\n".join(self._css_teks(n) for n in r.css if (TEMPLATE_DIR / n).exists())
        layar = (
            "@media screen { html { background: #F1EFEA; } "
            f"body {{ box-sizing: border-box; width: {lebar:.2f}px; min-height: {tinggi:.2f}px; "
            f"margin: 0 auto; padding: {m_atas:.2f}px {m_kanan:.2f}px {m_bawah:.2f}px "
            f"{m_kiri:.2f}px; background: #fff; transform: translateZ(0); }} }}"
        )
        # transform di body = blok penampung untuk position:fixed (tanda DIBATALKAN) -> tetap di atas kertas, bukan layar.
        sisip = f'<style data-sumber="pdf">\n{gaya}\n</style><style data-sumber="layar">{layar}</style>'
        kertas = "A5-landscape" if lebar > tinggi else "A4"
        html = r.html.replace("</head>", sisip + "</head>", 1) if "</head>" in r.html else sisip + r.html
        return html.replace("<html", f'<html data-kertas="{kertas}"', 1)

    def generate_bill_pdf(self, bill: Dict[str, Any]) -> bytes:
        """PDF Faktur Pembelian -- rute lama /api/bills/{id}/pdf. Render SAMA dengan /api/documents/bill (render_bill)."""
        return self.tulis_pdf(self.render_bill(bill))

    def render_bill(self, bill: Dict[str, Any], tampil_ttd: bool = True) -> Render:
        """Faktur Pembelian (P2P cetak, 25 Okt 2026): konteks = cetak_bill.lengkapi_cetak_bill (get_bill_v2 + kop + kontak vendor +
        No. PO + syarat + keadaan_cetak). Gaya keluarga CSS_PENAWARAN; tata letak pola Accurate (4 Nov 2026). tampil_ttd = TTD
        "Bagian Pembelian" (bawaan tampil; setelan tenant = tiket)."""
        status = bill.get("status", "draft")
        html_content = self.jinja_env.get_template("bill_invoice.html").render(
            bill=bill,
            status_label=self.STATUS_LABELS.get(status, str(status).upper()),
            generated_at=datetime.now(),
            batal=self._tanda_batal(bill),
            draf=str(status).lower() == "draft",
            draf_keterangan="Belum diposting",
            tampil_ttd=tampil_ttd,
        )
        return Render(html_content, CSS_PENAWARAN, font=True)

    @staticmethod
    def _label_terms(invoice: Dict[str, Any]) -> str:
        """'7 DAYS' dari due_date - invoice_date. Kosong kalau tak bisa dihitung.

        Sengaja mengembalikan "" dan BUKAN "0 DAYS" saat tanggalnya tak ada:
        "0 DAYS" berarti jatuh tempo hari ini, sebuah klaim; kosong berarti
        belum diketahui.
        """
        def _tgl(v):
            if isinstance(v, str):
                try:
                    return datetime.fromisoformat(v.replace("Z", "+00:00")).date()
                except ValueError:
                    return None
            return v.date() if isinstance(v, datetime) else v

        a = _tgl(invoice.get("invoice_date"))
        b = _tgl(invoice.get("due_date"))
        if not a or not b:
            return ""
        try:
            n = (b - a).days
        except TypeError:
            return ""
        return f"{n} DAYS" if n >= 0 else ""

    def _konteks_faktur(self, invoice: Dict[str, Any]) -> Dict[str, Any]:
        """Konteks render faktur — SATU sumber untuk SEMUA template.

        Diangkat jadi metode tersendiri supaya template A dan B memakai dict
        yang SAMA. Kalau tiap template menyusun konteksnya sendiri, keduanya
        akan menyimpang perlahan dan "faktur yang sama" mencetak angka yang
        berbeda tergantung gaya yang dipilih -- kelas kesalahan yang paling
        sulit dipercaya oleh penerima faktur.
        """
        status = invoice.get("status", "draft")
        # "Terms" acuan = jarak jatuh tempo dalam HARI ("7 DAYS"), diturunkan
        # dari tanggal, bukan medan tersendiri. Ditaruh di konteks bersama
        # supaya kalau template A kelak menampilkannya, angkanya sama persis.
        invoice = dict(invoice)
        invoice.setdefault("terms_label", self._label_terms(invoice))
        # kolom Total tabel = NETO baris (subtotal tersimpan = bruto, sales_doc_calc.line_net); ringkasan: ringkasan_cetak
        from .ringkasan_cetak import _d
        invoice["items"] = [dict(i, neto=_d(i.get("subtotal")) - _d(i.get("discount_amount"))) for i in invoice.get("items") or []]
        return {
            "invoice": invoice,
            "status_label": self.STATUS_LABELS.get(status, status.upper()),
            "generated_at": datetime.now(),
            "batal": self._tanda_batal(invoice),
        }

    def generate_sales_invoice_pdf(
        self, invoice: Dict[str, Any], template: str = "a"
    ) -> bytes:
        """
        Generate PDF for a sales invoice.

        Args:
            invoice: Invoice data dict with items, customer info, and totals.
                     Expected fields: invoice_number, customer_name,
                     invoice_date, due_date, status, items, subtotal, total_amount, etc.

        Returns:
            PDF content as bytes
        """
        return self.tulis_pdf(self.render_sales_invoice(invoice, template))

    def render_sales_invoice(self, invoice: Dict[str, Any], template: str = "a") -> Render:
        berkas = TEMPLATE_FAKTUR.get(template)
        if berkas is None:
            raise TemplateTidakDikenal(f"template '{template}' tidak dikenal")
        tpl = self.jinja_env.get_template(berkas)

        # Konteks SAMA untuk A dan B — lihat _konteks_faktur().
        html_content = tpl.render(**self._konteks_faktur(invoice))

        # FontConfiguration WAJIB, dan diamnya mahal: tanpa objek ini
        # WeasyPrint MENGABAIKAN seluruh aturan @font-face tanpa satu galat
        # pun, lalu memakai font sistem. Terukur: dengan CSS yang sama,
        # tanpa FontConfiguration -> DejaVu-Sans; dengan -> Liberation-Sans.
        # Template B punya lembar gayanya sendiri; A tetap memakai invoice.css.
        return Render(html_content, CSS_DOKUMEN if template == "a" else ("invoice_b.css",), font=True)

    def generate_quote_pdf(self, quote_data, tenant_info):
        """
        Generate PDF for a quote (penawaran harga).

        Args:
            quote_data: Quote data dict with items and totals.
            tenant_info: Tenant info dict with name, address, phone, email, logo_data.

        Returns:
            PDF content as bytes
        """
        return self.tulis_pdf(self.render_quote(quote_data, tenant_info))

    @staticmethod
    def _usaha(tenant_info: dict) -> dict:
        """Kop usaha untuk templat (`company`) SATU pembentuk -- tenant_info = rekap_pesanan.muat_kop."""
        return {"name": tenant_info.get("name"), "address": tenant_info.get("address"), "phone": tenant_info.get("phone"),
                "npwp": tenant_info.get("npwp"), "logo_base64": tenant_info.get("logo_data")}

    def render_quote(self, quote_data, tenant_info) -> Render:
        template = self.jinja_env.get_template("quote.html")

        # Get status label
        status = quote_data.get("status", "draft")
        status_label = self.STATUS_LABELS.get(status, status.upper())

        # Build company context matching template variable name
        company = self._usaha(tenant_info)

        # Render HTML
        from .penawaran_cetak import siapkan
        html_content = template.render(
            quote=quote_data,
            company=company,
            status_label=status_label,
            generated_at=datetime.now(),
            # 6 Okt 2026: stempel DRAF (pola proforma/NK) -- penawaran draf bukan penawaran resmi
            draf=str(status).lower() == "draft",
            draf_keterangan="Belum dikirim — bukan penawaran resmi",
            tampil=siapkan(quote_data, company),  # 7 Okt: format telepon, Up., Kontak, label PPN, alamat pelanggan
        )
        return Render(html_content, CSS_PENAWARAN, font=True)

    def render_purchase_order(self, po_data, tenant_info) -> Render:
        """PDF Pesanan Pembelian (22 Okt 2026): kerangka & gaya penawaran (CSS_PENAWARAN). Konteks = services/po_cetak.muat_pdf_po."""
        template = self.jinja_env.get_template("purchase_order.html")
        company = self._usaha(tenant_info)
        html_content = template.render(
            po=po_data,
            company=company,
            generated_at=datetime.now(),
            draf=str(po_data.get("status") or "").lower() == "draft",
            draf_keterangan="Belum dikirim ke vendor",
            batal=self._tanda_batal(po_data),
        )
        return Render(html_content, CSS_PENAWARAN, font=True)

    # Judul dokumen per tujuan (1 Okt 2026, pemilik: proforma PELUNASAN tercetak "Tagihan Uang Muka").
    PROFORMA_JUDUL = {
        "DP": "Tagihan Uang Muka",
        "TERMIN": "Tagihan Termin",
        "PELUNASAN": "Tagihan Pelunasan",
    }

    PROFORMA_PURPOSE_LABELS = {
        "DP": "Uang Muka (DP)",
        "TERMIN": "Pembayaran Termin",
        "PELUNASAN": "Pelunasan",
    }

    def generate_proforma_pdf(self, proforma_data, tenant_info):
        """
        Generate PDF for a proforma (tagihan uang muka atas Sales Order).

        NON-POSTING document: this is a payment request, NOT a tax invoice.

        Args:
            proforma_data: Proforma dict (nomor, tanggal, SO ref, purpose, amount, rekening).
            tenant_info: Tenant info dict with name, address, phone, email, logo_data.

        Returns:
            PDF content as bytes
        """
        return self.tulis_pdf(self.render_proforma(proforma_data, tenant_info))

    def render_proforma(self, proforma_data, tenant_info) -> Render:
        template = self.jinja_env.get_template("proforma.html")

        purpose = proforma_data.get("purpose") or "DP"
        purpose_label = self.PROFORMA_PURPOSE_LABELS.get(purpose, purpose)

        status = proforma_data.get("status", "draft")
        status_label = self.STATUS_LABELS.get(status, str(status).upper())

        company = self._usaha(tenant_info)

        html_content = template.render(
            proforma=proforma_data,
            company=company,
            purpose_label=purpose_label,
            judul=self.PROFORMA_JUDUL.get(str(purpose).upper(), "Tagihan Uang Muka"),
            status_label=status_label,
            generated_at=datetime.now(),
            batal=self._tanda_batal(proforma_data),
            draf=str(status).lower() == "draft",  # 26 Sep 2026: tanda DRAF (_partials/tanda_draf.html)
        )
        return Render(html_content, CSS_DOKUMEN, font=True)

    def generate_income_statement_pdf(
        self, data: dict, company_name: str, basis: str = "Akrual"
    ) -> bytes:
        """Generate PDF for Income Statement (Laba Rugi) from PSAK engine output."""
        template = self.jinja_env.get_template("laba_rugi.html")

        def _section(section: dict, label: str) -> dict:
            return {
                "label": label,
                "items": [
                    {
                        "accountCode": a["account_code"],
                        "accountName": a["account_name"],
                        "amount": a["balance"],
                    }
                    for a in section.get("akun", [])
                ],
                "total": section.get("total", 0),
            }

        context = {
            "company_name": company_name,
            "period_start": data["period"]["start"],
            "period_end": data["period"]["end"],
            "basis": basis,
            "revenue": _section(data["pendapatan"], "Pendapatan"),
            "cost_of_goods_sold": _section(data["hpp"], "Harga Pokok Penjualan"),
            "gross_profit": data["laba_kotor"],
            "operating_expenses": _section(data["beban_usaha"], "Beban Usaha"),
            "operating_income": data["laba_usaha"],
            "other_income": _section(data["pendapatan_lain"], "Pendapatan Lain"),
            "other_expenses": _section(data["beban_lain"], "Beban Lain"),
            "income_before_tax": data["laba_sebelum_pajak"],
            "tax_expense": data.get("beban_pajak", {}).get("total", 0),
            "net_income": data["laba_bersih"],
            "generated_at": datetime.now(),
        }

        html_content = template.render(**context)
        css_path = TEMPLATE_DIR / "report.css"
        stylesheets = [CSS(filename=str(css_path))] if css_path.exists() else []
        return HTML(string=html_content, base_url=str(TEMPLATE_DIR)).write_pdf(
            stylesheets=stylesheets
        )

    def generate_balance_sheet_pdf(
        self, data: dict, company_name: str, basis: str = "Akrual"
    ) -> bytes:
        """Generate PDF for Balance Sheet (Neraca) from PSAK engine output."""
        template = self.jinja_env.get_template("neraca.html")

        def _accounts(akun_list: list) -> list:
            return [
                {
                    "code": a["account_code"],
                    "name": a["account_name"],
                    "balance": a["balance"],
                }
                for a in akun_list
            ]

        # Build asset categories
        al = data.get("aset_lancar", {})
        current_accounts = []
        for sub_key in ["kas_setara_kas", "piutang_usaha", "persediaan", "lainnya"]:
            sub = al.get(sub_key, {})
            current_accounts.extend(_accounts(sub.get("akun", [])))

        asset_categories = [
            {
                "name": "Aset Lancar",
                "accounts": current_accounts,
                "total": al.get("total", 0),
            }
        ]

        atl = data.get("aset_tidak_lancar", {})
        fa_accounts = _accounts(atl.get("aset_tetap", {}).get("akun", []))
        if fa_accounts or atl.get("total", 0) != 0:
            asset_categories.append(
                {
                    "name": "Aset Tidak Lancar",
                    "accounts": fa_accounts,
                    "total": atl.get("total", 0),
                }
            )

        # Build liability categories (PSAK: Jangka Pendek + Jangka Panjang)
        liab = data.get("liabilitas", {})
        liability_categories = []
        jp = liab.get("jangka_pendek", {})
        jp_accounts = []
        ut = jp.get("utang_usaha", {})
        if ut.get("akun"):
            jp_accounts.extend(_accounts(ut["akun"]))
        jp_lain = jp.get("lainnya", {})
        if jp_lain.get("akun"):
            jp_accounts.extend(_accounts(jp_lain["akun"]))
        if jp_accounts or jp.get("total", 0) != 0:
            liability_categories.append(
                {
                    "name": "Liabilitas Jangka Pendek",
                    "accounts": jp_accounts,
                    "total": jp.get("total", 0),
                }
            )
        jpp = liab.get("jangka_panjang", {})
        jpp_accounts = _accounts(jpp.get("akun", []))
        if jpp_accounts or jpp.get("total", 0) != 0:
            liability_categories.append(
                {
                    "name": "Liabilitas Jangka Panjang",
                    "accounts": jpp_accounts,
                    "total": jpp.get("total", 0),
                }
            )
        if not liability_categories:
            liability_categories.append(
                {"name": "Liabilitas", "accounts": [], "total": 0}
            )

        # Build equity categories
        ek = data.get("ekuitas", {})
        equity_accounts = []
        for sub_key in ["modal_disetor", "saldo_laba", "lainnya"]:
            sub = ek.get(sub_key, {})
            equity_accounts.extend(_accounts(sub.get("akun", [])))
        laba_lalu = ek.get("laba_ditahan_lalu", 0)
        if laba_lalu:
            equity_accounts.append(
                {"code": "", "name": "Laba Ditahan", "balance": laba_lalu}
            )
        laba_periode = ek.get("laba_periode", 0)
        if laba_periode:
            equity_accounts.append(
                {"code": "", "name": "Laba Tahun Berjalan", "balance": laba_periode}
            )
        equity_categories = [
            {
                "name": "Modal & Saldo Laba",
                "accounts": equity_accounts,
                "total": ek.get("total", 0),
            }
        ]

        context = {
            "company_name": company_name,
            "as_of_date": data.get("as_of", ""),
            "basis": basis,
            "assets": {"categories": asset_categories},
            "total_assets": data.get("total_aset", 0),
            "liabilities": {
                "categories": liability_categories,
                "total": liab.get("total", 0),
            },
            "equity": {"categories": equity_categories, "total": ek.get("total", 0)},
            "total_liabilities_and_equity": data.get("total_liabilitas_ekuitas", 0),
            "generated_at": datetime.now(),
        }

        html_content = template.render(**context)
        css_path = TEMPLATE_DIR / "report.css"
        stylesheets = [CSS(filename=str(css_path))] if css_path.exists() else []
        return HTML(string=html_content, base_url=str(TEMPLATE_DIR)).write_pdf(
            stylesheets=stylesheets
        )

    def generate_cash_flow_pdf(
        self, data: dict, company_name: str, basis: str = "Akrual"
    ) -> bytes:
        """Generate PDF for Cash Flow Statement (Arus Kas) from PSAK engine output."""
        template = self.jinja_env.get_template("arus_kas.html")

        context = {
            "company_name": company_name,
            "period_start": data["period"]["start"],
            "period_end": data["period"]["end"],
            "basis": basis,
            "opening_balance": data["kas_awal"],
            "operating": {
                "label": "Aktivitas Operasi",
                "items": data["operasi"]["items"],
                "total": data["operasi"]["total"],
            },
            "investing": {
                "label": "Aktivitas Investasi",
                "items": data["investasi"]["items"],
                "total": data["investasi"]["total"],
            },
            "financing": {
                "label": "Aktivitas Pendanaan",
                "items": data["pendanaan"]["items"],
                "total": data["pendanaan"]["total"],
            },
            "net_cash_change": data["kenaikan_kas_bersih"],
            "closing_balance": data["kas_akhir"],
            "generated_at": datetime.now(),
        }

        html_content = template.render(**context)
        css_path = TEMPLATE_DIR / "report.css"
        stylesheets = [CSS(filename=str(css_path))] if css_path.exists() else []
        return HTML(string=html_content, base_url=str(TEMPLATE_DIR)).write_pdf(
            stylesheets=stylesheets
        )

    def generate_delivery_note_pdf(self, delivery: dict) -> bytes:
        """Generate PDF for a Surat Jalan (Delivery Note)."""
        return self.tulis_pdf(self.render_delivery_note(delivery))

    def render_delivery_note(self, delivery: dict) -> Render:
        """Surat Jalan = dokumen GUDANG arah keluar (PDF gudang 4 Nov 2026, putusan MASTER): templat dokumen_gudang.html SATU untuk
        SJ + GRN (kerangka FPB: kop_usaha, .atas, tabel tanpa harga, 3 TTD garis). Konteks = routers/deliveries.muat_pdf_surat_jalan."""
        d, s = delivery, delivery.get("serah") or {}
        metode = s.get("metode") or {}
        meta = [("No. Surat Jalan", d.get("delivery_number") or "-"), ("Tanggal", self.format_date_indonesian(d.get("delivery_date")))]
        meta += [(label, d[k]) for label, k in (("No. Faktur", "invoice_number"), ("No. Pesanan", "sales_order_number")) if d.get(k)]   # kosong = tak dicetak
        if metode.get("jenis") == "ambil_sendiri":
            meta.append(("Cara serah", "Diambil sendiri" + (f" di {s['warehouse_name']}" if s.get("warehouse_name") else "")))
        elif metode.get("nama"):
            meta.append(("Cara serah", metode["nama"]))
        if s.get("resi"):
            meta.append(("No. Resi", ", ".join(r["nomor"] for r in s["resi"])))
        kirim = s.get("kirim_ke") if metode.get("jenis") != "ambil_sendiri" and s.get("kirim_ke_sumber") != "pelanggan" else None
        items = d.get("items") or []
        g = {"judul": "Surat Jalan", "pihak_label": "Kepada", "kirim_ke": kirim, "meta": meta, "items": items, "catatan": d.get("notes"),
             "pihak": {"nama": d.get("customer_name"), "alamat": d.get("customer_address"), "telepon": d.get("customer_phone")},
             "kolom": {"desk": ["product_name", "description"], "qty": "quantity", "kode": "product_sku", "judul": {"desk": "Nama Barang", "qty": "Kts."},
                       "kolom": [{"judul": "Keterangan", "kunci": "notes"}] if any(i.get("notes") for i in items) else []},
             "ttd": ["Diterima oleh,", "Pengantar,", "Gudang,"]}
        html_content = self.jinja_env.get_template("dokumen_gudang.html").render(
            g=g, kop=d.get("tenant") or {}, generated_at=datetime.now(), batal=self._tanda_batal(d))
        return Render(html_content, CSS_PENAWARAN, font=True)

    def generate_credit_note_pdf(self, credit_note_data: dict, tenant_info: dict) -> bytes:
        return self.tulis_pdf(self.render_credit_note(credit_note_data, tenant_info))

    def render_credit_note(self, credit_note_data: dict, tenant_info: dict) -> Render:
        """Nota Kredit (U5-B) -- konteks dari services/nota_kredit_dokumen.muat_pdf_nota_kredit. Gaya = proforma/faktur
        (CSS_DOKUMEN + font Inter berkas); tanda DIBATALKAN / DRAF memakai partial yang sama."""
        company = self._usaha(tenant_info)
        status = str(credit_note_data.get("status") or "draft").lower()
        html_content = self.jinja_env.get_template("credit_note.html").render(
            credit_note=credit_note_data, company=company, generated_at=datetime.now(),
            batal=self._tanda_batal(credit_note_data), draf=status == "draft",
        )
        return Render(html_content, CSS_DOKUMEN, font=True)

    def render_debit_note(self, debit_note_data: dict, tenant_info: dict) -> Render:
        """Nota Debit (P2P cetak, 25 Okt 2026); konteks = services/cetak_debit_note. PDF keluarga Pembelian (4 Nov 2026): kerangka
        turunan FPB/PO (CSS_PENAWARAN, _partials/kop_usaha dari tenant_info = muat_kop), dulu invoice.css."""
        status = str(debit_note_data.get("status") or "draft").lower()
        html_content = self.jinja_env.get_template("debit_note.html").render(
            debit_note=debit_note_data, kop=tenant_info, generated_at=datetime.now(),
            batal=self._tanda_batal(debit_note_data), draf=status == "draft", draf_keterangan="Belum diposting",
        )
        return Render(html_content, CSS_PENAWARAN, font=True)

    def render_slip_gaji(self, run: dict, slips: list, tenant_info: dict) -> Render:
        """Slip gaji: satu halaman per karyawan; angka = services/slip_gaji.susun_slip. Run belum terbit = stempel DRAF,
        dibatalkan = stempel DIBATALKAN."""
        status = str(run.get("status") or "draft").lower()
        batal = self._tanda_batal(run)
        semua = [v for x in slips for v in (x["gross"], x["total_deductions"], x["net"],
                 *(b["amount"] for k in ("earnings", "deductions", "employer_costs") for b in x[k]))]
        html_content = self.jinja_env.get_template("slip_gaji.html").render(
            run=run, slips=slips, kop=tenant_info, uang=self.money_has_cents(*semua), generated_at=datetime.now(),
            batal=batal, draf=batal is None and status != "posted", draf_keterangan="Penggajian belum diterbitkan",
        )
        return Render(html_content, CSS_PENAWARAN, font=True)

    def render_rekap_pesanan(self, rekap: dict, tenant_info: dict) -> Render:
        """Rekap Pesanan (P3 SO-dokumen) -- konteks dari services/rekap_pesanan.muat_rekap_pesanan."""
        company = self._usaha(tenant_info)
        html_content = self.jinja_env.get_template("rekap_pesanan.html").render(
            rekap=rekap, company=company, generated_at=datetime.now())
        return Render(html_content, CSS_DOKUMEN, font=True)

    def render_lembar_hitung_stok(self, lembar: dict, tenant_info: dict) -> Render:
        """Lembar Penghitungan Stok (BUG-259) -- konteks dari services/lembar_hitung_stok.muat_lembar."""
        company = self._usaha(tenant_info)
        html_content = self.jinja_env.get_template("lembar_hitung_stok.html").render(
            lembar=lembar, company=company, generated_at=datetime.now())
        return Render(html_content, CSS_DOKUMEN, font=True)

    def generate_rekap_pesanan_pdf(self, rekap: dict, tenant_info: dict) -> bytes:
        return self.tulis_pdf(self.render_rekap_pesanan(rekap, tenant_info))

    def generate_receipt_pdf(self, receipt_data, tenant_info):
        """
        Generate PDF for a receipt (Bukti Penerimaan / Kwitansi).

        Args:
            receipt_data: Receipt data dict (receipt_number, receipt_date,
                payer_name, amount, method, bank_name,
                purpose_label, purpose_ref, remaining, notes).
            tenant_info: Tenant info dict with name, address, phone, email, logo_data.

        Returns:
            PDF content as bytes
        """
        return self.tulis_pdf(self.render_receipt(receipt_data, tenant_info))

    def render_receipt(self, receipt_data, tenant_info) -> Render:
        template = self.jinja_env.get_template("kwitansi.html")

        # Build company context matching template variable name
        company = self._usaha(tenant_info)

        # PDF seragam 4 Nov 2026: sen ikut (dulu filter currency membulatkan + terbilang memotong) -> has_cents dari angka pemuat
        uang = self.money_has_cents(*[receipt_data.get(k) for k in ("amount", "remaining", "order_total", "dp_received_total", "order_remaining")])
        html_content = template.render(
            receipt=receipt_data,
            company=company,
            generated_at=datetime.now(),
            batal=self._tanda_batal(receipt_data),
            uang=uang,
        )
        # P3d: SEMUA kwitansi A5 melintang (putusan pemilik 1 Okt 2026) -- kwitansi.css sesudah invoice.css.
        return Render(html_content, CSS_KWITANSI, font=True)

    def render_payment_out(self, payment_data, tenant_info) -> Render:
        """Bukti Pembayaran ke pemasok (P2P cetak, 25 Okt 2026) -- simetri kwitansi penerimaan: templat kwitansi.html
        yang SAMA (A5 melintang) dengan label keluar dari services/cetak_payment_out."""
        return self.render_receipt(payment_data, tenant_info)


    def render_goods_receipt(self, gr_data: dict, tenant_info: dict) -> Render:
        """Penerimaan Barang = dokumen GUDANG arah masuk: templat dokumen_gudang.html SAMA dengan Surat Jalan (4 Nov 2026; goods_receipt.html
        lama dihapus). Konteks = services/cetak_goods_receipt. Kolom Diretur / Ditolak (qty · alasan, V477) hanya bila ada barisnya."""
        d = gr_data
        items = [{**i, "ditolak": " · ".join(x for x in (f"{format_qty(i['quantity_rejected'])} {i.get('unit') or ''}".strip(),
                                                          i.get("reject_reason")) if x) if i.get("quantity_rejected") else ""}
                 for i in d.get("items") or []]
        meta = [("No. Penerimaan", d.get("receipt_number") or "-"), ("Tanggal", self.format_date_indonesian(d.get("receipt_date")))]
        meta += [(label, d[k]) for label, k in (("No. Pesanan", "po_number"), ("No. SJ Vendor", "vendor_delivery_note"),
                                                ("No. Referensi", "po_ref_no"), ("Gudang", "warehouse_name")) if d.get(k)]
        kolom = [{"judul": "Diretur", "kunci": "quantity_returned", "qty": True}] if any(i.get("quantity_returned") for i in items) else []
        kolom += [{"judul": "Ditolak", "kunci": "ditolak"}] if any(i["ditolak"] for i in items) else []
        g = {"judul": "Penerimaan Barang", "pihak_label": "Vendor", "kirim_ke": None, "meta": meta, "items": items, "catatan": d.get("notes"),
             "pihak": {"nama": d.get("vendor_name"), "alamat": d.get("vendor_alamat"), "telepon": d.get("vendor_telepon")},
             "kolom": {"desk": ["description"], "qty": "quantity", "kode": "item_code", "judul": {"desk": "Nama Barang", "qty": "Diterima"},
                       "kolom": kolom},
             "ttd": ["Diserahkan oleh,", "Diterima oleh,", "Diperiksa oleh,"]}
        html_content = self.jinja_env.get_template("dokumen_gudang.html").render(
            g=g, kop=tenant_info, generated_at=datetime.now(), batal=self._tanda_batal(d))
        return Render(html_content, CSS_PENAWARAN, font=True)


# Singleton instance
_pdf_service: Optional[PDFService] = None


def get_pdf_service() -> PDFService:
    """Get or create PDF service singleton."""
    global _pdf_service
    if _pdf_service is None:
        _pdf_service = PDFService()
    return _pdf_service
