"""
Generator wydruku PDF dla faktur w oparciu o ReportLab.
"""

from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from src.core.invoice import Invoice


def _register_fonts() -> str:
    """Rejestruje font z polskimi znakami (DejaVuSans), jeśli jest dostępny w systemie."""
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("DejaVuSans", path))
                bold_path = path.replace("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")
                if Path(bold_path).exists() and "DejaVuSans-Bold" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("DejaVuSans-Bold", bold_path))
                return "DejaVuSans"
            except Exception:
                pass
    return "Helvetica"


def build_invoice_pdf(invoice: Invoice) -> bytes:
    """Generuje profesjonalny wydruk PDF faktury i zwraca bajty."""
    font_name = _register_fonts()
    font_bold = (
        f"{font_name}-Bold"
        if font_name == "DejaVuSans" and "DejaVuSans-Bold" in pdfmetrics.getRegisteredFontNames()
        else ("Helvetica-Bold" if font_name == "Helvetica" else font_name)
    )

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm
    )
    styles = getSampleStyleSheet()
    normal = ParagraphStyle("TaxNormal", parent=styles["Normal"], fontName=font_name, fontSize=9, leading=12)
    bold = ParagraphStyle("TaxBold", parent=styles["Normal"], fontName=font_bold, fontSize=9, leading=12)
    title_style = ParagraphStyle("TaxTitle", parent=styles["Heading1"], fontName=font_bold, fontSize=15, spaceAfter=4)

    elements = []

    # Nagłówek
    rodzaj_label = "FAKTURA KORYGUJĄCA" if (invoice.rodzaj_faktury or "").upper() == "KOR" else "FAKTURA VAT"
    elements.append(Paragraph(f"{rodzaj_label} nr {invoice.numer}", title_style))
    meta_lines = [
        f"Data wystawienia: <b>{invoice.data_wystawienia}</b>",
        f"Data sprzedaży: <b>{invoice.data_sprzedazy or invoice.data_wystawienia}</b>",
    ]
    if invoice.miejsce_wystawienia:
        meta_lines.append(f"Miejsce wystawienia: <b>{invoice.miejsce_wystawienia}</b>")
    if invoice.ksef_numer_referencyjny:
        meta_lines.append(f"Numer KSeF: <b>{invoice.ksef_numer_referencyjny}</b>")
    elements.append(Paragraph(" &nbsp;|&nbsp; ".join(meta_lines), normal))
    elements.append(Spacer(1, 6 * mm))

    # Sprzedawca i Nabywca
    sprz_txt = f"<b>Sprzedawca:</b><br/>{invoice.sprzedawca.nazwa}<br/>NIP: {invoice.sprzedawca.nip}<br/>{invoice.sprzedawca.adres or ''}"
    nab_txt = (
        f"<b>Nabywca:</b><br/>{invoice.nabywca.nazwa}<br/>NIP: {invoice.nabywca.nip}<br/>{invoice.nabywca.adres or ''}"
    )
    parties_table = Table([[Paragraph(sprz_txt, normal), Paragraph(nab_txt, normal)]], colWidths=[90 * mm, 90 * mm])
    parties_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOX", (0, 0), (0, 0), 0.5, colors.lightgrey),
                ("BOX", (1, 0), (1, 0), 0.5, colors.lightgrey),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(parties_table)
    elements.append(Spacer(1, 6 * mm))

    # Pozycje
    rows = [
        [
            Paragraph("<b>Lp.</b>", bold),
            Paragraph("<b>Nazwa towaru / usługi</b>", bold),
            Paragraph("<b>Ilość</b>", bold),
            Paragraph("<b>J.m.</b>", bold),
            Paragraph("<b>Cena netto</b>", bold),
            Paragraph("<b>VAT</b>", bold),
            Paragraph("<b>Netto</b>", bold),
            Paragraph("<b>Brutto</b>", bold),
        ]
    ]
    for idx, item in enumerate(invoice.pozycje, start=1):
        rows.append(
            [
                str(idx),
                Paragraph(item.opis, normal),
                str(item.ilosc),
                item.jednostka,
                f"{item.cena_jednostkowa_netto:.2f}",
                f"{item.stawka_vat}%",
                f"{item.wartosc_netto:.2f}",
                f"{item.wartosc_brutto:.2f}",
            ]
        )

    items_table = Table(rows, colWidths=[10 * mm, 66 * mm, 14 * mm, 14 * mm, 22 * mm, 14 * mm, 20 * mm, 20 * mm])
    items_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f1f5f9")),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("FONTNAME", (0, 0), (-1, -1), font_name),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("PADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    elements.append(items_table)
    elements.append(Spacer(1, 6 * mm))

    # Podsumowanie
    waluta = invoice.waluta or "PLN"
    sum_txt = (
        f"<b>Razem netto:</b> {invoice.suma_netto:.2f} {waluta} &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"<b>Razem VAT:</b> {invoice.suma_vat:.2f} {waluta} &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"<b>Do zapłaty (brutto): {invoice.suma_brutto:.2f} {waluta}</b>"
    )
    elements.append(Paragraph(sum_txt, normal))
    elements.append(Spacer(1, 4 * mm))

    # Płatność
    pay_parts = []
    if invoice.forma_platnosci:
        pay_parts.append(f"Forma płatności: <b>{invoice.forma_platnosci}</b>")
    if invoice.termin_platnosci:
        pay_parts.append(f"Termin płatności: <b>{invoice.termin_platnosci}</b>")
    if invoice.rachunek_bankowy:
        pay_parts.append(f"Nr konta: <b>{invoice.rachunek_bankowy}</b>")
    pay_parts.append(f"Status płatności: <b>{'Opłacona' if invoice.payment_status == 'paid' else 'Nieopłacona'}</b>")
    elements.append(Paragraph("<br/>".join(pay_parts), normal))

    if invoice.uwagi:
        elements.append(Spacer(1, 4 * mm))
        elements.append(Paragraph(f"<b>Uwagi:</b> {invoice.uwagi}", normal))

    doc.build(elements)
    return buffer.getvalue()
