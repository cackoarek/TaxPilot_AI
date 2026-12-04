"""
Deterministyczny generator plików XML zgodnych ze schemą KSeF FA(2)
na podstawie obiektu Invoice.
"""

from datetime import datetime, timezone
from decimal import Decimal
from xml.etree.ElementTree import Element, SubElement, tostring
from xml.dom import minidom

from src.core.invoice import Invoice


FA2_NAMESPACE = "http://crd.gov.pl/wzor/2023/06/29/12648/"


def _add_text(parent: Element, tag: str, value: str) -> Element:
    el = SubElement(parent, tag)
    el.text = value
    return el


def build_fa2_xml(invoice: Invoice) -> str:
    """Generuje sformatowany dokument XML zgodny ze schemą KSeF FA(2)."""
    root = Element("Faktura", xmlns=FA2_NAMESPACE)

    # 1. Naglowek
    naglowek = SubElement(root, "Naglowek")
    kod = SubElement(naglowek, "KodFormularza", kodSystemowy="FA (2)", wersjaSchemy="1-0E")
    kod.text = "FA"
    _add_text(naglowek, "WariantFormularza", "2")
    _add_text(naglowek, "DataWytworzeniaFa", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    _add_text(naglowek, "SystemInfo", "TaxPilot AI")

    # 2. Podmiot1 (Sprzedawca)
    podmiot1 = SubElement(root, "Podmiot1")
    dane1 = SubElement(podmiot1, "DaneIdentyfikacyjne")
    _add_text(dane1, "NIP", invoice.sprzedawca.nip)
    _add_text(dane1, "Nazwa", invoice.sprzedawca.nazwa)
    if invoice.sprzedawca.adres:
        adres1 = SubElement(podmiot1, "Adres")
        _add_text(adres1, "KodKraju", invoice.sprzedawca.kraj or "PL")
        _add_text(adres1, "AdresL1", invoice.sprzedawca.adres)

    # 3. Podmiot2 (Nabywca)
    podmiot2 = SubElement(root, "Podmiot2")
    dane2 = SubElement(podmiot2, "DaneIdentyfikacyjne")
    _add_text(dane2, "NIP", invoice.nabywca.nip)
    _add_text(dane2, "Nazwa", invoice.nabywca.nazwa)
    if invoice.nabywca.adres:
        adres2 = SubElement(podmiot2, "Adres")
        _add_text(adres2, "KodKraju", invoice.nabywca.kraj or "PL")
        _add_text(adres2, "AdresL1", invoice.nabywca.adres)

    # 4. Fa
    fa = SubElement(root, "Fa")
    _add_text(fa, "KodWaluty", invoice.waluta or "PLN")
    _add_text(fa, "P_1", invoice.data_wystawienia)
    if invoice.miejsce_wystawienia:
        _add_text(fa, "P_1M", invoice.miejsce_wystawienia)
    _add_text(fa, "P_2", invoice.numer)
    if invoice.data_sprzedazy:
        _add_text(fa, "P_6", invoice.data_sprzedazy)

    # Sumy wg stawek VAT
    netto_23 = invoice.stawki_netto.get("23", Decimal("0.00"))
    vat_23 = invoice.stawki_vat.get("23", Decimal("0.00"))
    if netto_23 != Decimal("0.00") or vat_23 != Decimal("0.00"):
        _add_text(fa, "P_13_1", f"{netto_23:.2f}")
        _add_text(fa, "P_14_1", f"{vat_23:.2f}")

    netto_8 = invoice.stawki_netto.get("8", Decimal("0.00"))
    vat_8 = invoice.stawki_vat.get("8", Decimal("0.00"))
    if netto_8 != Decimal("0.00") or vat_8 != Decimal("0.00"):
        _add_text(fa, "P_13_2", f"{netto_8:.2f}")
        _add_text(fa, "P_14_2", f"{vat_8:.2f}")

    netto_5 = invoice.stawki_netto.get("5", Decimal("0.00"))
    vat_5 = invoice.stawki_vat.get("5", Decimal("0.00"))
    if netto_5 != Decimal("0.00") or vat_5 != Decimal("0.00"):
        _add_text(fa, "P_13_3", f"{netto_5:.2f}")
        _add_text(fa, "P_14_3", f"{vat_5:.2f}")

    netto_0 = invoice.stawki_netto.get("0", Decimal("0.00"))
    if netto_0 != Decimal("0.00"):
        _add_text(fa, "P_13_6", f"{netto_0:.2f}")

    netto_zw = invoice.stawki_netto.get("zw", Decimal("0.00"))
    if netto_zw != Decimal("0.00"):
        _add_text(fa, "P_13_7", f"{netto_zw:.2f}")

    _add_text(fa, "P_15", f"{invoice.suma_brutto:.2f}")
    _add_text(fa, "RodzajFaktury", invoice.rodzaj_faktury or "VAT")

    # Pozycje (FaWiersz)
    for idx, item in enumerate(invoice.pozycje, start=1):
        wiersz = SubElement(fa, "FaWiersz")
        _add_text(wiersz, "NrWierszaFa", str(idx))
        _add_text(wiersz, "P_7", item.opis)
        _add_text(wiersz, "P_8A", item.jednostka or "szt")
        _add_text(wiersz, "P_8B", str(item.ilosc))
        _add_text(wiersz, "P_9A", f"{item.cena_jednostkowa_netto:.2f}")
        _add_text(wiersz, "P_11", f"{item.wartosc_netto:.2f}")
        _add_text(wiersz, "P_12", str(item.stawka_vat))

    # Platnosc
    if invoice.termin_platnosci or invoice.rachunek_bankowy or invoice.forma_platnosci:
        platnosc = SubElement(fa, "Platnosc")
        if invoice.termin_platnosci:
            tp = SubElement(platnosc, "TerminPlatnosci")
            _add_text(tp, "Termin", invoice.termin_platnosci)
        if invoice.rachunek_bankowy:
            rb = SubElement(platnosc, "RachunekBankowy")
            _add_text(rb, "NrRB", invoice.rachunek_bankowy.replace(" ", ""))

    raw_bytes = tostring(root, encoding="utf-8")
    parsed = minidom.parseString(raw_bytes)
    return parsed.toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
