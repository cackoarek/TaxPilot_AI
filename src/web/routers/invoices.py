"""
src/web/routers/invoices.py
Kontroler Magazynu Dokumentów: przeglądanie faktur KSeF/Non-KSeF, upload Drag&Drop,
auto-routing oraz wywołanie synchronizacji z KSeF 2.0.
"""

import html
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from src.core.company import CompanyProfile
from src.core.invoice import Invoice, InvoiceItem, InvoiceParty, InvoiceType
from src.core.io import atomic_write_bytes
from src.level_1_ingestion.invoice_storage import InvoiceStorage
from src.level_1_ingestion.ksef_client import KSeFClient
from src.level_1_ingestion.non_ksef_extractor import NonKSeFExtractor
from src.logging_config import get_logger
from src.web.config import TEMPLATES_DIR
from src.web.dependencies import get_global_context

logger = get_logger("taxpilot.invoices")
router = APIRouter(prefix="/faktury", tags=["Magazyn Faktur & KSeF"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

ALLOWED_EXTENSIONS = {".pdf", ".json", ".txt", ".md", ".jpg", ".jpeg", ".png"}

# Limity uploadu (ochrona przed DoS pamięciowym i wyczerpaniem dysku)
MAX_SINGLE_FILE_SIZE = 15 * 1024 * 1024  # 15 MB
MAX_TOTAL_UPLOAD_SIZE = 50 * 1024 * 1024  # 50 MB
CHUNK_SIZE = 64 * 1024  # 64 KB bufor odczytu strumieniowego


def _format_file_errors(tag: str, items: List[Tuple[str, str]]) -> str:
    """Formatuje listę błędnych plików w HTML z bezpiecznym escapowaniem."""
    return ", ".join(
        f"<{tag}>{html.escape(fn, quote=True)}</{tag}> ({html.escape(msg, quote=True)})" for fn, msg in items
    )


def sanitize_filename(raw_filename: str) -> str:
    """
    Sanityzuje nazwę pliku, usuwając sekwencje path traversal oraz niebezpieczne znaki.
    Normalizuje nazwę do znaków bezpiecznych [a-zA-Z0-9._-].
    """
    normalized = raw_filename.strip().replace("\\", "/").split("/")[-1]
    stem = Path(normalized).stem
    ext = Path(normalized).suffix.lower()
    clean_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", stem)
    clean_stem = re.sub(r"_+", "_", clean_stem).strip("._-")
    if not clean_stem:
        clean_stem = "dokument"
    return f"{clean_stem}{ext}"


def validate_file_content(content: bytes, ext: str) -> Tuple[bool, str]:
    """
    Weryfikuje rzeczywistą zawartość pliku na podstawie nagłówków (Magic Bytes).
    Chroni przed wstrzyknięciem plików wykonywalnych ze zmienionym rozszerzeniem.
    """
    if not content:
        return False, "Plik jest pusty (0 bajtów)"

    ext_clean = ext.lower().strip()

    if ext_clean == ".pdf":
        if not (content.startswith(b"%PDF-") or b"%PDF-" in content[:1024]):
            return False, "Brak poprawnej sygnatury PDF (%PDF-)"
        # Głęboka inspekcja PDF: blokowanie złośliwych dyrektyw uruchomieniowych (SEC-5)
        lower_content = content.lower()
        for dangerous_tag in (b"/javascript", b"/js", b"/launch", b"/embeddedfiles"):
            if dangerous_tag in lower_content:
                return (
                    False,
                    f"Odrzucono plik PDF: wykryto niebezpieczną zawartość aktywną ({dangerous_tag.decode('ascii')})",
                )
        return True, ""

    if ext_clean == ".png":
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            return False, "Brak poprawnej sygnatury obrazu PNG"
        return True, ""

    if ext_clean in (".jpg", ".jpeg"):
        if not content.startswith(b"\xff\xd8\xff"):
            return False, "Brak poprawnej sygnatury obrazu JPEG"
        return True, ""

    if ext_clean == ".json":
        try:
            parsed = json.loads(content.decode("utf-8"))
            if not isinstance(parsed, (dict, list)):
                return False, "JSON musi zawierać obiekt lub listę"
            return True, ""
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.debug("Niepoprawny plik JSON podczas uploadu: %s", e)
            return False, "Niepoprawny format pliku JSON"

    if ext_clean in (".txt", ".md"):
        if b"\x00" in content:
            return False, "Wykryto zawartość binarną w pliku tekstowym"
        # Ochrona przed wstrzykiwaniem niebezpiecznego HTML / skryptów w plikach tekstowych (SEC-5)
        lower_content = content.lower()
        for forbidden in (b"<script", b"<iframe", b"<object", b"<embed"):
            if forbidden in lower_content:
                return False, "Odrzucono plik tekstowy: wykryto niedozwolone znaczniki kodu wykonywalnego HTML/JS"
        try:
            content.decode("utf-8")
            return True, ""
        except UnicodeDecodeError:
            try:
                content.decode("cp1250")
                return True, ""
            except Exception:
                return False, "Brak poprawnego kodowania tekstowego UTF-8 / CP1250"

    return False, f"Nieobsługiwany format zawartości {ext}"


def get_month_invoices_summary(
    profile: CompanyProfile, rok: str, miesiac: str, typ_filter: Optional[str] = None
) -> Dict[str, Any]:
    """Zbiera wszystkie faktury, statystyki i relokacje dla wybranego miesiąca."""
    typ_enum = None
    if typ_filter == "sprzedaz":
        typ_enum = InvoiceType.SPRZEDAZ
    elif typ_filter == "koszty":
        typ_enum = InvoiceType.KOSZT

    all_invoices = InvoiceStorage.list_invoices(profile, rok, miesiac, typ=typ_enum)

    # Dołącz faktury w stanie 'draft' (nie podlegają księgowaniu, ale są widoczne w Magazynie Faktur)
    types_to_check = [typ_enum] if typ_enum else [InvoiceType.SPRZEDAZ, InvoiceType.KOSZT]
    for check_type in types_to_check:
        ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=check_type)
        if ext_dir.exists():
            for json_file in sorted(ext_dir.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if data.get("stan") == "draft":
                        inv = Invoice.from_dict(data)
                        inv.typ = check_type
                        inv.zrodlo = "NON_KSEF"
                        if not getattr(inv, "plik_zrodlowy", None):
                            inv.plik_zrodlowy = str(json_file)
                        all_invoices.append(inv)
                except Exception:
                    continue

    sprzedaz_invoices = [i for i in all_invoices if i.typ == InvoiceType.SPRZEDAZ]
    koszty_invoices = [i for i in all_invoices if i.typ == InvoiceType.KOSZT]

    suma_sprzedaz_netto = sum((i.suma_netto for i in sprzedaz_invoices), Decimal("0.00"))
    suma_sprzedaz_vat = sum((i.suma_vat for i in sprzedaz_invoices), Decimal("0.00"))
    suma_koszty_netto = sum((i.suma_netto for i in koszty_invoices), Decimal("0.00"))
    suma_koszty_vat = sum((i.suma_vat for i in koszty_invoices), Decimal("0.00"))

    ksef_count = sum(1 for i in all_invoices if i.zrodlo == "KSEF" or i.ksef_numer_referencyjny)
    non_ksef_count = len(all_invoices) - ksef_count

    # Sprawdzenie znaczników relokacji Auto-Routing (*.PRZENIESIONO.txt)
    relokacje = []
    for check_type in [InvoiceType.SPRZEDAZ, InvoiceType.KOSZT]:
        raw_dir = InvoiceStorage.get_non_ksef_raw_dir(profile, rok, miesiac, typ=check_type)
        if raw_dir.exists():
            for marker in raw_dir.glob("*.PRZENIESIONO.txt"):
                try:
                    relokacje.append(
                        {
                            "plik": marker.name.replace(".PRZENIESIONO.txt", ""),
                            "katalog": check_type.value,
                            "tresc": marker.read_text(encoding="utf-8"),
                        }
                    )
                except Exception:
                    pass

    return {
        "invoices": all_invoices,
        "sprzedaz": sprzedaz_invoices,
        "koszty": koszty_invoices,
        "suma_sprzedaz_netto": suma_sprzedaz_netto,
        "suma_sprzedaz_vat": suma_sprzedaz_vat,
        "suma_koszty_netto": suma_koszty_netto,
        "suma_koszty_vat": suma_koszty_vat,
        "ksef_count": ksef_count,
        "non_ksef_count": non_ksef_count,
        "relokacje": relokacje,
    }


def _generate_next_invoice_number(
    profile: CompanyProfile,
    rok: str,
    miesiac: str,
    typ: InvoiceType,
    is_draft: bool = False,
) -> str:
    """Generuje kolejny unikalny numer faktury (DRAFT-YYYY-MM-NNN lub FV/YYYY/MM/NNN) na podstawie istniejących dokumentów."""
    miesiac_str = str(miesiac).zfill(2)
    max_seq = 0
    pattern = (
        re.compile(rf"^DRAFT-{re.escape(rok)}-{re.escape(miesiac_str)}-(\d+)$")
        if is_draft
        else re.compile(rf"^FV/{re.escape(rok)}/{re.escape(miesiac_str)}/(\d+)$")
    )

    dirs_to_scan = [InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac_str, typ=typ)]
    if not is_draft:
        dirs_to_scan.append(
            InvoiceStorage.get_ksef_sprzedaz_dir(profile, rok, miesiac_str)
            if typ == InvoiceType.SPRZEDAZ
            else InvoiceStorage.get_ksef_koszty_dir(profile, rok, miesiac_str)
        )

    for folder in dirs_to_scan:
        if not folder.exists():
            continue
        for json_file in folder.glob("*.json"):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                num = str(data.get("numer", "")).strip()
                m = pattern.match(num)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
            except Exception:
                continue

    next_seq = max_seq + 1
    if is_draft:
        return f"DRAFT-{rok}-{miesiac_str}-{next_seq:03d}"
    return f"FV/{rok}/{miesiac_str}/{next_seq:03d}"


def _load_contractors(profile: Optional[CompanyProfile]) -> List[Dict[str, str]]:
    """Wczytuje listę zapisanych kontrahentów z pliku firmy/{NIP}/kontrahenci.json."""
    if not profile:
        return []
    path = profile.katalog_firmy / "kontrahenci.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_contractor(profile: CompanyProfile, party: InvoiceParty) -> None:
    """Dodaje lub aktualizuje kontrahenta w słowniku firmy/{NIP}/kontrahenci.json."""
    if not party.nip or not party.nazwa or party.nip == profile.nip:
        return
    path = profile.katalog_firmy / "kontrahenci.json"
    contractors = _load_contractors(profile)
    updated = False
    for c in contractors:
        if c.get("nip") == party.nip:
            c["nazwa"] = party.nazwa
            if party.adres:
                c["adres"] = party.adres
            c["kraj"] = party.kraj or "PL"
            updated = True
            break
    if not updated:
        contractors.append(
            {
                "nip": party.nip,
                "nazwa": party.nazwa,
                "adres": party.adres or "",
                "kraj": party.kraj or "PL",
            }
        )
    contractors.sort(key=lambda x: x.get("nazwa", "").lower())
    atomic_write_bytes(path, json.dumps(contractors, indent=2, ensure_ascii=False).encode("utf-8"))


@router.get("/pdf")
async def download_invoice_pdf(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
):
    """Generuje i zwraca wydruk PDF dla wybranej faktury."""
    from src.level_1_ingestion.invoice_pdf_builder import build_invoice_pdf

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
    ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)
    target_invoice: Optional[Invoice] = None

    for folder in (
        ext_dir,
        InvoiceStorage.get_ksef_sprzedaz_dir(profile, rok, miesiac)
        if typ_enum == InvoiceType.SPRZEDAZ
        else InvoiceStorage.get_ksef_koszty_dir(profile, rok, miesiac),
    ):
        if not folder.exists():
            continue
        for json_file in sorted(folder.glob("*.json")):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if str(data.get("numer", "")).strip() == numer.strip():
                    target_invoice = Invoice.from_dict(data)
                    break
            except Exception:
                continue
        if target_invoice:
            break

    if not target_invoice:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono faktury {numer}.")

    pdf_bytes = build_invoice_pdf(target_invoice)
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", numer.strip()) or "faktura"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.pdf"'},
    )


@router.post("/oplac", response_class=HTMLResponse)
async def toggle_invoice_payment(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
    tab: str = Query("all"),
):
    """Przełącza status płatności faktury (unpaid <-> paid) i zapisuje wpis w audit_log."""
    from datetime import date, datetime

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
    ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)

    if ext_dir.exists():
        for json_file in ext_dir.glob("*.json"):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if str(data.get("numer", "")).strip() == numer.strip():
                    current = data.get("payment_status", "unpaid")
                    new_status = "paid" if current != "paid" else "unpaid"
                    data["payment_status"] = new_status
                    data["payment_date"] = date.today().isoformat() if new_status == "paid" else None
                    log = list(data.get("audit_log", []))
                    log.append(
                        {
                            "timestamp": datetime.now().isoformat(timespec="seconds"),
                            "action": f"payment_{new_status}",
                            "detail": "Oznaczono jako opłaconą"
                            if new_status == "paid"
                            else "Cofnięto status opłacenia",
                        }
                    )
                    data["audit_log"] = log
                    json_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    break
            except Exception:
                continue

    typ_filter = None if tab == "all" else tab
    summary = get_month_invoices_summary(profile, rok, miesiac, typ_filter=typ_filter)
    return templates.TemplateResponse(
        request,
        "partials/invoices_table.html",
        {**ctx, "summary": summary, "tab": tab},
    )


@router.post("/wyslij-ksef", response_class=HTMLResponse)
async def send_invoice_to_ksef(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
    tab: str = Query("all"),
):
    """Wysyła fakturę ready do KSeF 2.0 (lub informuje o braku konfiguracji tokena KSeF)."""
    from datetime import datetime

    from src.level_1_ingestion.ksef_xml_builder import build_fa2_xml

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    alert_html = ""
    if not profile.ksef or not profile.ksef.token:
        alert_html = (
            '<div class="p-3 bg-amber-50 border border-amber-200 text-amber-900 rounded-lg text-xs font-medium">'
            'Brak skonfigurowanego tokena KSeF w <a href="/ustawienia" class="underline font-bold">Ustawieniach</a>. '
            "Możesz pobrać wygenerowany plik <strong>XML FA(2)</strong> przyciskiem obok."
            "</div>"
        )
    else:
        typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
        ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)
        if ext_dir.exists():
            for json_file in ext_dir.glob("*.json"):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if str(data.get("numer", "")).strip() == numer.strip():
                        if data.get("stan") == "draft":
                            alert_html = (
                                '<div class="p-3 bg-red-50 border border-red-200 text-red-800 rounded-lg text-xs font-medium">'
                                f"Faktura <strong>{numer}</strong> ma stan Draft — najpierw oznacz ją jako Gotową (Ready)."
                                "</div>"
                            )
                            break
                        inv = Invoice.from_dict(data)
                        xml_content = build_fa2_xml(inv)
                        try:
                            ksef_client = KSeFClient(profile)
                            ksef_res = ksef_client.send_invoice_xml(xml_content)
                            data["ksef_status"] = "send"
                            data["ksef_numer_referencyjny"] = ksef_res.get("ksef_number") or ksef_res.get(
                                "invoice_reference"
                            )
                            data["ksef_session_reference"] = ksef_res.get("session_reference")
                            log = list(data.get("audit_log", []))
                            log.append(
                                {
                                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                                    "action": "ksef_send",
                                    "detail": f"Wysłano XML FA(2) do KSeF ({profile.ksef.srodowisko}), sesja: {ksef_res.get('session_reference')}",
                                }
                            )
                            data["audit_log"] = log
                            json_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                            alert_html = (
                                '<div class="p-3 bg-emerald-50 border border-emerald-200 text-emerald-900 rounded-lg text-xs font-medium">'
                                f"Faktura <strong>{numer}</strong> została wysłana do KSeF ({profile.ksef.srodowisko}). "
                                f"Sesja: <code>{ksef_res.get('session_reference')}</code> "
                                f'<a href="/faktury/upo?session_ref={ksef_res.get("session_reference")}" class="underline font-bold ml-2">Pobierz UPO</a>'
                                "</div>"
                            )
                        except Exception as ksef_err:
                            alert_html = (
                                '<div class="p-3 bg-red-50 border border-red-200 text-red-800 rounded-lg text-xs font-medium">'
                                f"Błąd wysyłki faktury <strong>{numer}</strong> do KSeF: {ksef_err}"
                                "</div>"
                            )
                        break
                except Exception:
                    continue

    typ_filter = None if tab == "all" else tab
    summary = get_month_invoices_summary(profile, rok, miesiac, typ_filter=typ_filter)
    return templates.TemplateResponse(
        request,
        "partials/invoices_table.html",
        {**ctx, "summary": summary, "tab": tab, "upload_alert": alert_html or None},
    )


@router.get("/upo")
async def download_ksef_upo(
    request: Request,
    session_ref: str = Query(...),
):
    """Pobiera UPO (Urzędowe Poświadczenie Odbioru) dla wysłanej sesji KSeF."""
    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    try:
        ksef_client = KSeFClient(profile)
        upo_xml = ksef_client.fetch_session_upo(session_ref)
        safe_ref = re.sub(r"[^a-zA-Z0-9._-]", "_", session_ref)
        return Response(
            content=upo_xml,
            media_type="application/xml",
            headers={"Content-Disposition": f'attachment; filename="UPO_{safe_ref}.xml"'},
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać UPO z KSeF: {e}")


@router.get("/xml")
async def download_invoice_ksef_xml(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
):
    """Generuje i zwraca plik XML zgodny ze schemą KSeF FA(2) dla wybranej faktury."""
    from src.level_1_ingestion.ksef_xml_builder import build_fa2_xml

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
    ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)
    target_invoice: Optional[Invoice] = None

    if ext_dir.exists():
        for json_file in sorted(ext_dir.glob("*.json")):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if str(data.get("numer", "")).strip() == numer.strip():
                    target_invoice = Invoice.from_dict(data)
                    break
            except Exception:
                continue

    if not target_invoice:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono faktury {numer}.")

    xml_content = build_fa2_xml(target_invoice)
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", numer.strip()) or "faktura"
    return Response(
        content=xml_content,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}_FA2.xml"'},
    )


@router.get("/kontrahent-mf")
async def fetch_contractor_from_mf(nip: str = Query(...)):
    """Pobiera dane kontrahenta z Białej Listy MF po numerze NIP."""
    from src.level_1_ingestion.company_fetcher import CompanyFetcher

    clean_nip = re.sub(r"[^0-9]", "", nip or "")
    if len(clean_nip) != 10:
        raise HTTPException(status_code=400, detail="NIP musi składać się z 10 cyfr.")

    data = CompanyFetcher.fetch_company_info(clean_nip)
    if not data or not data.get("nazwa"):
        raise HTTPException(status_code=404, detail=f"Nie znaleziono podmiotu o NIP {clean_nip} w rejestrze MF.")

    return JSONResponse(
        {
            "nip": clean_nip,
            "nazwa": data.get("nazwa", ""),
            "adres": data.get("adres", ""),
            "status_vat": data.get("status_vat", ""),
        }
    )


@router.get("/nowa", response_class=HTMLResponse)
async def new_invoice_editor(request: Request):
    """Widok edytora nowej faktury zgodnej z KSeF 2.0."""
    ctx = get_global_context(request)
    return templates.TemplateResponse(
        request,
        "pages/invoice_editor.html",
        {**ctx, "edit_invoice": None, "contractors": _load_contractors(ctx.get("profile"))},
    )


@router.get("/edytuj", response_class=HTMLResponse)
async def edit_draft_invoice(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
):
    """Widok edytora dla istniejącej faktury roboczej (draft)."""
    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    edit_data = None
    if profile:
        typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
        ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)
        if ext_dir.exists():
            for json_file in sorted(ext_dir.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if str(data.get("numer", "")).strip() == numer.strip():
                        edit_data = data
                        break
                except Exception:
                    continue

    return templates.TemplateResponse(
        request,
        "pages/invoice_editor.html",
        {**ctx, "edit_invoice": edit_data, "contractors": _load_contractors(profile)},
    )


@router.post("/nowa")
async def create_new_invoice(request: Request):
    """Zapisuje nową fakturę z edytora KSeF 2.0 (stan: draft/ready, ksef_status: not-send/send)."""
    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Niepoprawny format danych JSON.")

    stan = payload.get("stan", "draft")
    if stan not in ("draft", "ready"):
        stan = "draft"

    numer = (payload.get("numer") or "").strip()
    data_wystawienia = (payload.get("data_wystawienia") or "").strip()
    if not data_wystawienia:
        from datetime import date

        data_wystawienia = date.today().isoformat()

    typ_str = payload.get("typ", "sprzedaz")
    typ = InvoiceType.SPRZEDAZ if typ_str == "sprzedaz" else InvoiceType.KOSZT

    parts = data_wystawienia.split("-")
    calc_rok = parts[0] if len(parts) >= 2 and parts[0].isdigit() else ctx["rok"]
    calc_miesiac = parts[1].zfill(2) if len(parts) >= 2 and parts[1].isdigit() else ctx["miesiac"]

    if not numer:
        numer = _generate_next_invoice_number(profile, calc_rok, calc_miesiac, typ, is_draft=(stan == "draft"))

    ksef_status = payload.get("ksef_status", "not-send")
    if ksef_status not in ("not-send", "send"):
        ksef_status = "not-send"

    sprz_data = payload.get("sprzedawca") or {}
    nab_data = payload.get("nabywca") or {}
    if stan == "ready" and (
        not sprz_data.get("nip") or not sprz_data.get("nazwa") or not nab_data.get("nip") or not nab_data.get("nazwa")
    ):
        raise HTTPException(status_code=400, detail="Dane sprzedawcy i nabywcy (NIP oraz nazwa) są wymagane.")

    sprzedawca = InvoiceParty(
        nip=str(sprz_data.get("nip", "")),
        nazwa=str(sprz_data.get("nazwa", "")).strip(),
        kraj=str(sprz_data.get("kraj", "PL")).strip().upper() or "PL",
        adres=(sprz_data.get("adres") or None),
    )
    nabywca = InvoiceParty(
        nip=str(nab_data.get("nip", "")),
        nazwa=str(nab_data.get("nazwa", "")).strip(),
        kraj=str(nab_data.get("kraj", "PL")).strip().upper() or "PL",
        adres=(nab_data.get("adres") or None),
    )

    raw_items = payload.get("pozycje") or []
    if not raw_items:
        raise HTTPException(status_code=400, detail="Faktura musi zawierać co najmniej jedną pozycję.")

    pozycje: List[InvoiceItem] = []
    suma_netto = Decimal("0.00")
    suma_vat = Decimal("0.00")
    suma_brutto = Decimal("0.00")
    stawki_netto: Dict[str, Decimal] = {}
    stawki_vat: Dict[str, Decimal] = {}

    for raw_item in raw_items:
        ilosc = Decimal(str(raw_item.get("ilosc", 1)))
        cena = Decimal(str(raw_item.get("cena_jednostkowa_netto", 0)))
        stawka_vat = str(raw_item.get("stawka_vat", "23")).strip()
        netto = (ilosc * cena).quantize(Decimal("0.01"))
        if stawka_vat in ("23", "8", "5", "0"):
            vat = (netto * Decimal(stawka_vat) / Decimal("100")).quantize(Decimal("0.01"))
        else:
            vat = Decimal("0.00")
        brutto = netto + vat

        pozycje.append(
            InvoiceItem(
                opis=str(raw_item.get("opis", "")).strip() or "Usługa / towar",
                ilosc=ilosc,
                jednostka=str(raw_item.get("jednostka", "szt")).strip() or "szt",
                cena_jednostkowa_netto=cena,
                wartosc_netto=netto,
                stawka_vat=stawka_vat,
                kwota_vat=vat,
                wartosc_brutto=brutto,
            )
        )
        suma_netto += netto
        suma_vat += vat
        suma_brutto += brutto
        stawki_netto[stawka_vat] = stawki_netto.get(stawka_vat, Decimal("0.00")) + netto
        stawki_vat[stawka_vat] = stawki_vat.get(stawka_vat, Decimal("0.00")) + vat

    # Okres zapisu na podstawie daty wystawienia (YYYY-MM-DD) lub kontekstu
    parts = data_wystawienia.split("-")
    rok = parts[0] if len(parts) >= 2 and parts[0].isdigit() else ctx["rok"]
    miesiac = parts[1].zfill(2) if len(parts) >= 2 and parts[1].isdigit() else ctx["miesiac"]

    invoice = Invoice(
        numer=numer,
        data_wystawienia=data_wystawienia,
        data_sprzedazy=(payload.get("data_sprzedazy") or data_wystawienia),
        sprzedawca=sprzedawca,
        nabywca=nabywca,
        typ=typ,
        suma_netto=suma_netto,
        suma_vat=suma_vat,
        suma_brutto=suma_brutto,
        waluta=str(payload.get("waluta", "PLN")).strip().upper() or "PLN",
        pozycje=pozycje,
        stawki_netto=stawki_netto,
        stawki_vat=stawki_vat,
        zrodlo="NON_KSEF",
        rodzaj_faktury=str(payload.get("rodzaj_faktury", "VAT")).strip().upper() or "VAT",
        przyczyna_korekty=payload.get("przyczyna_korekty") or None,
        nr_faktury_korygowanej=payload.get("nr_faktury_korygowanej") or None,
        data_faktury_korygowanej=payload.get("data_faktury_korygowanej") or None,
        rachunek_bankowy=payload.get("rachunek_bankowy") or None,
        stan=stan,
        ksef_status=ksef_status,
        miejsce_wystawienia=payload.get("miejsce_wystawienia") or None,
        forma_platnosci=payload.get("forma_platnosci") or None,
        termin_platnosci=payload.get("termin_platnosci") or None,
        uwagi=payload.get("uwagi") or None,
    )

    saved_path = InvoiceStorage.save_non_ksef_invoice(profile, invoice, typ=typ, target_rok=rok, target_miesiac=miesiac)
    _save_contractor(profile, nabywca if typ == InvoiceType.SPRZEDAZ else sprzedawca)

    original_numer = (payload.get("original_numer") or "").strip()
    if original_numer and original_numer != numer:
        ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ)
        if ext_dir.exists():
            for json_file in ext_dir.glob("*.json"):
                if json_file == saved_path:
                    continue
                try:
                    old_data = json.loads(json_file.read_text(encoding="utf-8"))
                    if str(old_data.get("numer", "")).strip() == original_numer:
                        json_file.unlink(missing_ok=True)
                        break
                except Exception:
                    continue

    logger.info(f"Zapisano nową fakturę {numer} (stan={stan}, ksef_status={ksef_status}) -> {saved_path}")

    return JSONResponse(
        {
            "status": "ok",
            "message": f"Zapisano fakturę {numer} (stan: {stan}, KSeF: {ksef_status}).",
            "path": str(saved_path),
        }
    )


@router.get("/koryguj", response_class=HTMLResponse)
async def correct_invoice_to_editor(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
):
    """Tworzy fakturę korygującą (KOR) na podstawie wybranej faktury i otwiera ją w edytorze."""
    from datetime import date

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    corr_data = None
    if profile:
        typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
        search_dirs = [
            InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum),
            InvoiceStorage.get_ksef_sprzedaz_dir(profile, rok, miesiac)
            if typ_enum == InvoiceType.SPRZEDAZ
            else InvoiceStorage.get_ksef_koszty_dir(profile, rok, miesiac),
        ]
        for folder in search_dirs:
            if not folder.exists():
                continue
            for json_file in sorted(folder.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if str(data.get("numer", "")).strip() == numer.strip():
                        today = date.today().isoformat()
                        data["nr_faktury_korygowanej"] = data.get("numer")
                        data["data_faktury_korygowanej"] = data.get("data_wystawienia")
                        data["przyczyna_korekty"] = ""
                        data["rodzaj_faktury"] = "KOR"
                        data["numer"] = ""
                        data["data_wystawienia"] = today
                        data["data_sprzedazy"] = today
                        data["stan"] = "draft"
                        data["ksef_status"] = "not-send"
                        data["ksef_numer_referencyjny"] = None
                        data["_is_copy"] = True
                        corr_data = data
                        break
                except Exception:
                    continue
            if corr_data:
                break

    return templates.TemplateResponse(
        request,
        "pages/invoice_editor.html",
        {**ctx, "edit_invoice": corr_data, "contractors": _load_contractors(profile)},
    )


@router.get("/kopiuj", response_class=HTMLResponse)
async def copy_invoice_to_editor(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
):
    """Kopiuje istniejącą fakturę do edytora jako nową fakturę roboczą (Wystaw podobną)."""
    from datetime import date

    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    copy_data = None
    if profile:
        typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
        search_dirs = [
            InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum),
            InvoiceStorage.get_ksef_sprzedaz_dir(profile, rok, miesiac)
            if typ_enum == InvoiceType.SPRZEDAZ
            else InvoiceStorage.get_ksef_koszty_dir(profile, rok, miesiac),
        ]
        for folder in search_dirs:
            if not folder.exists():
                continue
            for json_file in sorted(folder.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if str(data.get("numer", "")).strip() == numer.strip():
                        today = date.today().isoformat()
                        data["numer"] = ""
                        data["data_wystawienia"] = today
                        data["data_sprzedazy"] = today
                        data["stan"] = "draft"
                        data["ksef_status"] = "not-send"
                        data["ksef_numer_referencyjny"] = None
                        data["_is_copy"] = True
                        copy_data = data
                        break
                except Exception:
                    continue
            if copy_data:
                break

    return templates.TemplateResponse(
        request,
        "pages/invoice_editor.html",
        {**ctx, "edit_invoice": copy_data, "contractors": _load_contractors(profile)},
    )


@router.post("/zmien-stan", response_class=HTMLResponse)
async def change_invoice_state(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
    stan: str = Query("ready"),
    tab: str = Query("all"),
):
    """Zmienia stan faktury (np. draft -> ready) z walidacją wymaganych pól."""
    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
    ext_dir = InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum)
    alert_html = ""

    if ext_dir.exists():
        for json_file in ext_dir.glob("*.json"):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if str(data.get("numer", "")).strip() == numer.strip():
                    if stan == "ready":
                        sprz = data.get("sprzedawca") or {}
                        nab = data.get("nabywca") or {}
                        if not sprz.get("nip") or not sprz.get("nazwa") or not nab.get("nip") or not nab.get("nazwa"):
                            alert_html = (
                                '<div class="p-3 bg-red-50 border border-red-200 text-red-800 rounded-lg text-xs font-medium">'
                                f"Nie można oznaczyć faktury <strong>{numer}</strong> jako Ready — uzupełnij NIP i nazwę sprzedawcy oraz nabywcy w edytorze."
                                "</div>"
                            )
                            break
                    data["stan"] = stan
                    json_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    break
            except Exception:
                continue

    typ_filter = None if tab == "all" else tab
    summary = get_month_invoices_summary(profile, rok, miesiac, typ_filter=typ_filter)

    return templates.TemplateResponse(
        request,
        "partials/invoices_table.html",
        {**ctx, "summary": summary, "tab": tab, "upload_alert": alert_html or None},
    )


@router.post("/usun", response_class=HTMLResponse)
async def delete_invoice(
    request: Request,
    numer: str = Query(...),
    typ: str = Query("sprzedaz"),
    tab: str = Query("all"),
):
    """Usuwa fakturę z magazynu wybranego okresu i odświeża tabelę faktur."""
    ctx = get_global_context(request)
    profile: Optional[CompanyProfile] = ctx.get("profile")
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak aktywnego profilu firmy.")

    typ_enum = InvoiceType.SPRZEDAZ if typ == "sprzedaz" else InvoiceType.KOSZT
    deleted = 0

    for folder in (
        InvoiceStorage.get_non_ksef_extracted_dir(profile, rok, miesiac, typ=typ_enum),
        InvoiceStorage.get_ksef_sprzedaz_dir(profile, rok, miesiac)
        if typ_enum == InvoiceType.SPRZEDAZ
        else InvoiceStorage.get_ksef_koszty_dir(profile, rok, miesiac),
    ):
        if not folder.exists():
            continue
        for json_file in folder.glob("*.json"):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if data.get("numer") == numer:
                    if (
                        data.get("zrodlo") == "KSEF"
                        or data.get("ksef_status") == "send"
                        or data.get("ksef_numer_referencyjny")
                    ):
                        continue
                    json_file.unlink(missing_ok=True)
                    xml_pair = json_file.with_suffix(".xml")
                    if xml_pair.exists():
                        xml_pair.unlink(missing_ok=True)
                    deleted += 1
            except Exception:
                continue

    logger.info(f"Usunięto fakturę {numer} ({typ}) dla {rok}-{miesiac}: {deleted} plików.")
    typ_filter = None if tab == "all" else tab
    summary = get_month_invoices_summary(profile, rok, miesiac, typ_filter=typ_filter)

    return templates.TemplateResponse(
        request,
        "partials/invoices_table.html",
        {**ctx, "summary": summary, "tab": tab},
    )


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def invoices_dashboard(
    request: Request,
    tab: str = Query("all", pattern="^(all|sprzedaz|koszty)$"),
):
    """Główny widok Magazynu Faktur."""
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    summary = None
    last_sync = None
    sync_history = []
    if profile:
        summary = get_month_invoices_summary(profile, rok, miesiac, typ_filter=tab if tab != "all" else None)
        last_sync = KSeFClient.get_last_sync(profile, rok, miesiac)
        sync_history = KSeFClient.load_sync_history(profile)

    ctx["summary"] = summary
    ctx["last_sync"] = last_sync
    ctx["sync_history"] = sync_history
    ctx["tab"] = tab
    ctx["active_tab"] = "invoices"

    return templates.TemplateResponse(request=request, name="pages/invoices.html", context=ctx)


@router.get("/table", response_class=HTMLResponse)
async def invoices_table_partial(
    request: Request,
    tab: Optional[str] = Query("all"),
):
    """Zwraca odświeżony fragment tabeli dokumentów (dla HTMX events np. invoices-refresh)."""
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    tab_clean = tab if tab in ("all", "sprzedaz", "koszty") else "all"
    summary = None
    last_sync = None
    sync_history = []
    if profile:
        summary = get_month_invoices_summary(
            profile, rok, miesiac, typ_filter=tab_clean if tab_clean != "all" else None
        )
        last_sync = KSeFClient.get_last_sync(profile, rok, miesiac)
        sync_history = KSeFClient.load_sync_history(profile)

    render_ctx = {
        "request": request,
        "summary": summary,
        "tab": tab_clean,
        "profile": profile,
        "rok": rok,
        "miesiac": miesiac,
        "last_sync": last_sync,
        "sync_history": sync_history,
        "upload_alert": None,
    }
    return templates.TemplateResponse(request=request, name="partials/invoices_table.html", context=render_ctx)


@router.post("/upload", response_class=HTMLResponse)
async def upload_invoice_file(
    request: Request,
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    kategoria: str = Form("koszt"),  # "koszt" lub "sprzedaz"
):
    """
    Obsługa uploadu dokumentów spoza KSeF (wielo-plikowy Drag & Drop lub formularz).
    Zapisuje pliki w non-ksef-raw, uruchamia dwuetapową ekstrakcję z auto-routingiem
    i zwraca zaktualizowany fragment tabeli z raportem.
    """
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak profilu firmy")

    # Zbierz wszystkie przekazane pliki (zarówno z 'files' jak i wstecznie z 'file')
    all_files: List[UploadFile] = []
    if files:
        for f in files:
            if f and f.filename and f.filename.strip():
                all_files.append(f)
    if file and file.filename and file.filename.strip() and file not in all_files:
        all_files.append(file)

    if not all_files:
        alert_html = """
        <div class="p-3 bg-amber-50 text-amber-800 text-xs font-semibold rounded-lg border border-amber-200 flex items-center space-x-2 mb-4">
            <span>⚠️</span>
            <span>Nie wybrano żadnego pliku do wgrania. Wybierz lub przeciągnij pliki PDF, JSON, JPG lub PNG.</span>
        </div>
        """
        summary = get_month_invoices_summary(profile, rok, miesiac)
        from src.level_1_ingestion.extraction_service import ExtractionService

        unprocessed = ExtractionService.get_unprocessed_invoices(profile, rok, miesiac)
        ext_status = ExtractionService.get_task_status(profile, rok, miesiac)
        return templates.TemplateResponse(
            request=request,
            name="partials/invoices_table.html",
            context={
                "request": request,
                "summary": summary,
                "tab": "all",
                "profile": profile,
                "rok": rok,
                "miesiac": miesiac,
                "upload_alert": alert_html,
                "unprocessed_invoices": unprocessed,
                "unprocessed_count": len(unprocessed),
                "extraction_status": ext_status,
                "banner_swap_oob": True,
            },
        )

    target_type = InvoiceType.SPRZEDAZ if kategoria.lower() == "sprzedaz" else InvoiceType.KOSZT
    raw_dir = InvoiceStorage.get_non_ksef_raw_dir(profile, rok, miesiac, typ=target_type)

    saved_files: List[str] = []
    rejected_files: List[tuple] = []
    relocated_files: List[str] = []
    size_exceeded_files: List[tuple] = []
    total_upload_size = 0

    for f in all_files:
        raw_name = f.filename or "nieznany_plik"
        ext = Path(raw_name).suffix.lower()

        if ext not in ALLOWED_EXTENSIONS:
            rejected_files.append((raw_name, f"Niedozwolony format {ext}"))
            continue

        clean_filename = sanitize_filename(raw_name)

        # Bezpieczny odczyt strumieniowy z twardym limitem pamięciowym
        chunks: List[bytes] = []
        file_size = 0
        size_err_msg: Optional[str] = None
        while True:
            chunk = await f.read(CHUNK_SIZE)
            if not chunk:
                break
            file_size += len(chunk)
            if file_size > MAX_SINGLE_FILE_SIZE:
                size_err_msg = "Plik przekracza dopuszczalny limit 15 MB"
                break
            if total_upload_size + file_size > MAX_TOTAL_UPLOAD_SIZE:
                size_err_msg = "Łączny rozmiar paczki plików przekracza dopuszczalny limit 50 MB"
                break
            chunks.append(chunk)

        if size_err_msg:
            size_exceeded_files.append((raw_name, size_err_msg))
            continue

        content_bytes = b"".join(chunks)
        total_upload_size += file_size

        # Weryfikacja Magic Bytes (rzeczywistej zawartości)
        is_valid, error_msg = validate_file_content(content_bytes, ext)
        if not is_valid:
            rejected_files.append((raw_name, error_msg))
            continue

        dest_path = raw_dir / clean_filename
        atomic_write_bytes(dest_path, content_bytes, mode=0o600)
        saved_files.append(clean_filename)

    # Uruchomienie ekstrakcji dla zapisanych plików
    if saved_files:
        try:
            NonKSeFExtractor.extract_all(profile, rok, miesiac, force=True)
        except Exception as e:
            logger.error("Błąd podczas ekstrakcji Non-KSeF: %s", e)

        for filename in saved_files:
            marker_path = raw_dir / f"{filename}.PRZENIESIONO.txt"
            if marker_path.exists():
                relocated_files.append(filename)

    # Budowanie komunikatu
    alert_parts = []
    if saved_files:
        count = len(saved_files)
        msg_title = f"Przetworzono dokument pomyślnie (wgrano {count} {'plik' if count == 1 else 'pliki' if count < 5 else 'plików'})"
        files_html = ", ".join([f"<strong>{html.escape(fn, quote=True)}</strong>" for fn in saved_files])
        reloc_msg = ""
        if relocated_files:
            reloc_safe = ", ".join(html.escape(fn, quote=True) for fn in relocated_files)
            reloc_msg = f"<div class='mt-1 text-blue-800'>📁 <strong>Auto-Routing:</strong> Zrelokowano do właściwej kategorii: {reloc_safe}.</div>"

        alert_parts.append(f"""
        <div class="p-4 bg-emerald-50 text-emerald-900 border border-emerald-300 rounded-xl text-xs space-y-1 shadow-xs fade-in mb-4">
            <div class="flex items-center space-x-2 font-bold">
                <span>✅</span>
                <span>{msg_title}</span>
            </div>
            <div>Przetworzone pliki: {files_html}</div>
            {reloc_msg}
        </div>
        """)

    if size_exceeded_files:
        size_html = _format_file_errors("strong", size_exceeded_files)
        alert_parts.append(f"""
        <div class="p-4 bg-red-50 text-red-900 border border-red-300 rounded-xl text-xs space-y-1 shadow-xs fade-in mb-4">
            <div class="flex items-center space-x-2 font-bold">
                <span>⛔</span>
                <span>Przekroczono limit rozmiaru plików – pominięto:</span>
            </div>
            <div>{size_html}. Limit: 15 MB na plik, 50 MB łącznie na paczkę.</div>
        </div>
        """)

    if rejected_files:
        rej_html = _format_file_errors("strong", rejected_files)
        alert_parts.append(f"""
        <div class="p-4 bg-amber-50 text-amber-900 border border-amber-300 rounded-xl text-xs space-y-1 shadow-xs fade-in mb-4">
            <div class="flex items-center space-x-2 font-bold">
                <span>⚠️</span>
                <span>Niedozwolony format lub błędna sygnatura pliku – pominięto:</span>
            </div>
            <div>{rej_html}. Dozwolone formaty: PDF, JSON, TXT, JPG, PNG.</div>
        </div>
        """)

    # Jeśli wystąpiło przekroczenie limitu rozmiaru i nie zapisano żadnego pliku -> HTTP 413
    if not saved_files and size_exceeded_files:
        size_err = _format_file_errors("code", size_exceeded_files)
        return HTMLResponse(
            content=f"""
            <div class="p-3 bg-red-50 text-red-800 text-xs font-semibold rounded-lg border border-red-200 flex items-center space-x-2">
                <span>⛔</span>
                <span>Przekroczono dopuszczalny limit rozmiaru: {size_err}. Maksymalny rozmiar pliku to 15 MB (łączny limit: 50 MB).</span>
            </div>
            """,
            status_code=413,
        )

    # Jeśli nie zapisano żadnego pliku z powodu niedozwolonych rozszerzeń lub błędnych sygnatur -> HTTP 400
    if not saved_files and rejected_files:
        rej_details = _format_file_errors("code", rejected_files)
        return HTMLResponse(
            content=f"""
            <div class="p-3 bg-red-50 text-red-800 text-xs font-semibold rounded-lg border border-red-200 flex items-center space-x-2">
                <span>⛔</span>
                <span>Niedozwolony format pliku lub niepoprawna sygnatura: {rej_details}. Dozwolone formaty: PDF, JSON, TXT, JPG, PNG.</span>
            </div>
            """,
            status_code=400,
        )

    alert_html = "".join(alert_parts)
    summary = get_month_invoices_summary(profile, rok, miesiac)

    from src.level_1_ingestion.extraction_service import ExtractionService

    unprocessed = ExtractionService.get_unprocessed_invoices(profile, rok, miesiac)
    ext_status = ExtractionService.get_task_status(profile, rok, miesiac)

    render_ctx = {
        "request": request,
        "summary": summary,
        "tab": "all",
        "profile": profile,
        "rok": rok,
        "miesiac": miesiac,
        "upload_alert": alert_html,
        "unprocessed_invoices": unprocessed,
        "unprocessed_count": len(unprocessed),
        "extraction_status": ext_status,
        "banner_swap_oob": True,
    }
    return templates.TemplateResponse(request=request, name="partials/invoices_table.html", context=render_ctx)


@router.post("/ksef-sync", response_class=HTMLResponse)
async def sync_ksef_invoices(request: Request):
    """Wywołuje synchronizację z KSeF 2.0 dla wybranego miesiąca."""
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak profilu firmy")

    client = KSeFClient(profile)

    if not client.is_auth_configured():
        auth_type = (profile.ksef.auth_type or "token").lower()
        if auth_type == "certyfikat":
            tytul = "Brak skonfigurowanych certyfikatów KSeF"
            msg = "Aby pobierać faktury za pomocą certyfikatu KSeF, wgraj pliki <code>auth.crt</code> i <code>auth.key</code> w module Ustawienia."
        else:
            tytul = "Brak skonfigurowanego tokenu lub certyfikatu KSeF"
            msg = "Aby pobierać faktury bezpośrednio z KSeF, uzupełnij token autoryzacyjny lub wgraj certyfikaty w module Ustawienia."

        return HTMLResponse(
            content=f"""
            <div class="p-4 bg-amber-50 text-amber-900 border border-amber-300 rounded-xl text-xs space-y-2 shadow-xs fade-in mb-4">
                <div class="flex items-center space-x-2 font-bold">
                    <span>⚠️</span>
                    <span>{tytul}</span>
                </div>
                <p>{msg}</p>
            </div>
            """
        )

    try:
        res = client.sync_month_invoices(rok, miesiac)
        liczba_s = res.get("liczba_sprzedazy", 0)
        liczba_k = res.get("liczba_kosztow", 0)
        alert_html = f"""
        <div class="p-4 bg-emerald-50 text-emerald-900 border border-emerald-300 rounded-xl text-xs space-y-1 shadow-xs fade-in mb-4">
            <div class="flex items-center space-x-2 font-bold">
                <span>🏛️</span>
                <span>Synchronizacja KSeF 2.0 zakończona sukcesem</span>
            </div>
            <p>Zsynchronizowano za okres {rok}-{miesiac}: <strong>{liczba_s}</strong> faktur sprzedaży oraz <strong>{liczba_k}</strong> faktur kosztowych.</p>
        </div>
        """
    except Exception as e:
        logger.error("Błąd synchronizacji KSeF dla %s (%s-%s): %s", profile.nip, rok, miesiac, e)
        KSeFClient.record_sync_attempt(
            profile=profile,
            rok=rok,
            miesiac=miesiac,
            status="BLAD",
            srodowisko=profile.ksef.srodowisko,
            komunikat=str(e),
        )
        safe_env = html.escape(str(profile.ksef.srodowisko), quote=True)
        alert_html = f"""
        <div class="p-4 bg-rose-50 text-rose-900 border border-rose-300 rounded-xl text-xs space-y-1 shadow-xs fade-in mb-4">
            <div class="flex items-center space-x-2 font-bold">
                <span>❌</span>
                <span>Błąd połączenia z Krajowym Systemem e-Faktur</span>
            </div>
            <p class="text-[11px] text-rose-700">Upewnij się, że masz połączenie z Internetem i token środowiska KSeF ({safe_env}) jest ważny (szczegóły zapisano w logach serwera).</p>
        </div>
        """

    summary = get_month_invoices_summary(profile, rok, miesiac)
    last_sync = KSeFClient.get_last_sync(profile, rok, miesiac)
    sync_history = KSeFClient.load_sync_history(profile)

    render_ctx = {
        "request": request,
        "summary": summary,
        "tab": "all",
        "profile": profile,
        "rok": rok,
        "miesiac": miesiac,
        "upload_alert": alert_html,
        "last_sync": last_sync,
        "sync_history": sync_history,
        "is_ksef_sync_response": True,
    }
    return templates.TemplateResponse(request=request, name="partials/invoices_table.html", context=render_ctx)


@router.get("/download")
async def download_invoice_file(
    request: Request,
    sciezka: str = Query(...),
):
    """
    Bezpieczne pobieranie pliku dokumentu faktury.
    Chroni przed atakami Path Traversal poprzez walidację katalogu firmy.
    """
    ctx = get_global_context(request)
    profile = ctx["profile"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak profilu firmy")

    if not sciezka or "\x00" in sciezka:
        raise HTTPException(status_code=400, detail="Nieprawidłowa ścieżka pliku.")

    # Bezpieczne rozwiązanie ścieżki z jawną walidacją prefiksu katalogu (ochrona Path Traversal / CodeQL)
    company_root = os.path.realpath(str(profile.katalog_firmy))
    target_real = os.path.realpath(sciezka)

    if not target_real.startswith(company_root + os.sep):
        raise HTTPException(
            status_code=403, detail="Dostęp zabroniony: Próba nieautoryzowanego odczytu spoza katalogu firmy."
        )

    target_path = Path(target_real)
    if not target_path.exists() or not target_path.is_file():
        raise HTTPException(status_code=404, detail="Plik faktury nie został odnaleziony na dysku.")

    return FileResponse(
        path=target_real,
        filename=target_path.name,
        media_type="application/octet-stream",
    )


@router.post("/extract-ai", response_class=HTMLResponse)
async def trigger_ai_extraction(request: Request):
    """
    Uruchamia asynchroniczne wyciąganie danych z nieodczytanych faktur w tle.
    Proces wykonuje się niezależnie od nawigacji użytkownika.
    """
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if not profile:
        raise HTTPException(status_code=400, detail="Brak profilu firmy")

    from src.level_1_ingestion.extraction_service import ExtractionService

    ExtractionService.start_ai_extraction(profile, rok, miesiac)

    # Odśwież stan kontekstu
    ctx["extraction_status"] = ExtractionService.get_task_status(profile, rok, miesiac)
    ctx["unprocessed_invoices"] = ExtractionService.get_unprocessed_invoices(profile, rok, miesiac)
    ctx["unprocessed_count"] = len(ctx["unprocessed_invoices"])

    return templates.TemplateResponse(
        request=request,
        name="partials/unprocessed_invoices_banner.html",
        context=ctx,
    )


@router.get("/extract-status", response_class=HTMLResponse)
async def check_ai_extraction_status(request: Request):
    """
    Zwraca aktualny stan asynchronicznego zadania ekstrakcji AI.
    Odpytywany przez HTMX co określony interwał podczas trwania zadania.
    """
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    headers = {}
    if profile:
        from src.level_1_ingestion.extraction_service import ExtractionService

        ext_status = ExtractionService.get_task_status(profile, rok, miesiac)
        ctx["extraction_status"] = ext_status
        ctx["unprocessed_invoices"] = ExtractionService.get_unprocessed_invoices(profile, rok, miesiac)
        ctx["unprocessed_count"] = len(ctx["unprocessed_invoices"])

        # Jeśli zadanie zakończyło się sukcesem, wyzwól odświeżenie tabeli faktur
        # i dołącz zaktualizowaną tabelę przez OOB swap
        if ext_status.get("status") == "completed":
            headers["HX-Trigger"] = "invoices-refresh"
            summary = get_month_invoices_summary(profile, rok, miesiac)
            ctx["summary"] = summary
            ctx["tab"] = "all"
            ctx["table_swap_oob"] = True

    return templates.TemplateResponse(
        request=request,
        name="partials/unprocessed_invoices_banner.html",
        context=ctx,
        headers=headers,
    )


@router.post("/extract-status/dismiss", response_class=HTMLResponse)
async def dismiss_ai_extraction_status(request: Request):
    """
    Resetuje status zadania po zakończeniu lub błędzie i ukrywa powiadomienie.
    """
    ctx = get_global_context(request)
    profile = ctx["profile"]
    rok = ctx["rok"]
    miesiac = ctx["miesiac"]

    if profile:
        from src.level_1_ingestion.extraction_service import ExtractionService

        ExtractionService.clear_task_status(profile, rok, miesiac)
        ctx["extraction_status"] = {"status": "idle", "message": ""}
        ctx["unprocessed_invoices"] = ExtractionService.get_unprocessed_invoices(profile, rok, miesiac)
        ctx["unprocessed_count"] = len(ctx["unprocessed_invoices"])

    return templates.TemplateResponse(
        request=request,
        name="partials/unprocessed_invoices_banner.html",
        context=ctx,
    )
