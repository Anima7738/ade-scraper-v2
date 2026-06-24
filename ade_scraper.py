#!/usr/bin/env python3
"""
ADE Scraper V2 - Fatture Elettroniche Agenzia delle Entrate
Acquisizione automatica fatture dal Cassetto Fiscale (Fatture e Corrispettivi)

Flusso:
  1. Browser headless Playwright: login via Fisconline/Entratel
  2. Wizard: selezione utenza "Me stesso" -> Procedi -> Conferma
  3. Navigazione a "Fatture elettroniche e altri dati IVA"
  4. Intercettazione token B2B dalla navigazione
  5. API fetch fatture ricevute/emesse
  6. Download XML di ogni fattura
"""

import argparse
import base64
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from dotenv import load_dotenv

load_dotenv()

FEC_URL = "https://ivaservizi.agenziaentrate.gov.it"


class AdeScraperV2:
    def __init__(self, username, password, pin, codice_fiscale, service="entratel"):
        self.username = username
        self.password = password
        self.pin = pin
        self.codice_fiscale = codice_fiscale
        self.service = service.upper()
        self.browser = None
        self.page = None
        self.b2b_cookie = None
        self.x_token = None
        self.logs = []

    def log(self, level, message):
        entry = {"timestamp": datetime.now().isoformat(), "level": level, "message": message}
        self.logs.append(entry)
        ts = datetime.now().strftime("%H:%M:%S")
        colors = {"INFO": "\033[92m", "WARN": "\033[93m", "ERROR": "\033[91m"}
        color = colors.get(level, "")
        print(f"  {color}[{ts}] [{level}] {message}\033[0m")

    async def authenticate(self):
        """Login completo al portale Fatture e Corrispettivi"""
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        self.browser = await pw.chromium.launch(headless=True)
        context = await self.browser.new_context(ignore_https_errors=True)
        self.page = await context.new_page()

        # Intercetta token B2B
        async def on_response(response):
            headers = response.headers
            if "x-b2bcookie" in headers:
                self.b2b_cookie = headers["x-b2bcookie"]
                self.x_token = headers.get("x-token", "")

        self.page.on("response", on_response)

        # Step 1: Login
        self.log("INFO", "Step 1: Login al portale...")
        await self.page.goto(f"{FEC_URL}/portale/web/guest", wait_until="networkidle", timeout=30000)
        await self.page.wait_for_selector('a[role="tab"]', timeout=15000)
        await self.page.locator('a[role="tab"]:has-text("Fisconline/Entratel")').click()
        await self.page.wait_for_timeout(500)
        await self.page.locator("#username-fo-ent").fill(self.username)
        await self.page.locator("#password-fo-ent-1").fill(self.password)
        await self.page.locator("#pin-fo-ent").fill(self.pin)
        await self.page.locator('button[type="submit"]:has-text("Accedi"):visible').first.click()

        # Attendi redirect post-login
        login_ok = False
        for _ in range(60):
            await self.page.wait_for_timeout(1000)
            url = self.page.url
            if "iampe" not in url and ("wizard" in url or "Instradamento" in url or "PortaleWeb/home" in url):
                login_ok = True
                break
            alerts = await self.page.locator(".alert-danger:visible, .text-danger:visible").count()
            if alerts > 0:
                error_text = await self.page.locator(".alert-danger:visible, .text-danger:visible").first.text_content()
                raise Exception(f"Login fallito: {error_text.strip()}")

        if not login_ok:
            raise Exception("Login non completato. Verificare le credenziali.")

        self.log("INFO", f"Login OK: {self.page.url}")

        # Step 2: Wizard utenza
        self.log("INFO", "Step 2: Configurazione utenza...")
        await self.page.wait_for_timeout(3000)

        me_stesso = self.page.locator("text=Me stesso")
        if await me_stesso.count() > 0:
            await me_stesso.first.click()
            await self.page.wait_for_timeout(500)

            procedi = self.page.locator('button:visible:has-text("Procedi")')
            if await procedi.count() > 0:
                await procedi.first.click()
                await self.page.wait_for_timeout(3000)

            conferma = self.page.locator('button:visible:has-text("Conferma")')
            if await conferma.count() > 0:
                await conferma.first.click()
                await self.page.wait_for_timeout(5000)

        if "wizard" in self.page.url:
            self.log("INFO", "Wizard ancora attivo, navigazione diretta...")
            await self.page.goto(f"{FEC_URL}/instr/InstradamentofcWeb/home", wait_until="networkidle", timeout=15000)
            await self.page.wait_for_timeout(2000)

        self.log("INFO", f"Wizard OK: {self.page.url}")

        # Step 3: Consultazione fatture
        self.log("INFO", "Step 3: Accesso consultazione fatture...")

        cons_link = self.page.locator('a:has-text("Fatture elettroniche e altri dati IVA")')
        if await cons_link.count() > 0:
            await cons_link.first.click()
            await self.page.wait_for_timeout(5000)
        else:
            await self.page.goto(f"{FEC_URL}/cons/cons-web/", wait_until="networkidle", timeout=20000)
            await self.page.wait_for_timeout(3000)

        if not self.b2b_cookie:
            await self.page.wait_for_timeout(5000)

        if not self.b2b_cookie:
            raise Exception("Token B2B non ottenuto. Sessione non stabilita.")

        self.log("INFO", "Autenticazione completa, token B2B ottenuti")

    async def get_fatture_ricevute(self, data_dal, data_al):
        """Scarica lista fatture ricevute (max 90 giorni per chiamata)"""
        self.log("INFO", f"Scarico fatture ricevute dal {data_dal} al {data_al}...")

        result = await self.page.evaluate(
            """async (args) => {
                try {
                    const r = await fetch(`/cons/cons-services/rs/fe/ricevute/dal/${args.dal}/al/${args.al}/ricerca/ricezione?v=${Date.now()}`, {
                        credentials: 'include',
                        headers: { 'Accept': 'application/json', 'x-b2bcookie': args.b2b, 'x-token': args.token }
                    });
                    const data = await r.json();
                    return { status: r.status, data: data };
                } catch (e) {
                    return { error: e.message };
                }
            }""",
            {"dal": data_dal, "al": data_al, "b2b": self.b2b_cookie, "token": self.x_token},
        )

        if result.get("error"):
            raise Exception(f"Errore fetch fatture: {result['error']}")

        fatture = result.get("data", {}).get("fatture", [])
        self.log("INFO", f"Trovate {len(fatture)} fatture ricevute")
        return fatture

    async def get_fatture_emesse(self, data_dal, data_al):
        """Scarica lista fatture emesse"""
        self.log("INFO", f"Scarico fatture emesse dal {data_dal} al {data_al}...")

        result = await self.page.evaluate(
            """async (args) => {
                try {
                    const r = await fetch(`/cons/cons-services/rs/fe/emesse/dal/${args.dal}/al/${args.al}?v=${Date.now()}`, {
                        credentials: 'include',
                        headers: { 'Accept': 'application/json', 'x-b2bcookie': args.b2b, 'x-token': args.token }
                    });
                    const data = await r.json();
                    return { status: r.status, data: data };
                } catch (e) {
                    return { error: e.message };
                }
            }""",
            {"dal": data_dal, "al": data_al, "b2b": self.b2b_cookie, "token": self.x_token},
        )

        if result.get("error"):
            raise Exception(f"Errore fetch fatture emesse: {result['error']}")

        fatture = result.get("data", {}).get("fatture", [])
        self.log("INFO", f"Trovate {len(fatture)} fatture emesse")
        return fatture

    async def download_xml(self, fattura):
        """Download del file fattura mantenendo integri anche i .p7m binari."""
        file_download = fattura.get("fileDownload", {})
        id_invio = file_download.get("idInvio") if file_download else None
        fattura_id = fattura.get("tipoInvio", "") + str(fattura.get("idFattura", ""))

        if not id_invio:
            return None

        result = await self.page.evaluate(
            """async (args) => {
                try {
                    const r = await fetch(`/cons/cons-services/rs/fatture/file/${args.id}?tipoFile=FILE_FATTURA&download=1&v=${Date.now()}`, {
                        credentials: 'include',
                        headers: { 'Accept': '*/*', 'x-b2bcookie': args.b2b, 'x-token': args.token }
                    });
                    if (!r.ok) return { status: r.status, error: 'Download fallito' };
                    const bytes = new Uint8Array(await r.arrayBuffer());
                    let binary = '';
                    const chunkSize = 0x8000;
                    for (let i = 0; i < bytes.length; i += chunkSize) {
                        binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
                    }
                    return {
                        content_base64: btoa(binary),
                        content_type: r.headers.get('content-type') || '',
                        content_disposition: r.headers.get('content-disposition') || ''
                    };
                } catch (e) {
                    return { error: e.message };
                }
            }""",
            {"id": fattura_id, "b2b": self.b2b_cookie, "token": self.x_token},
        )

        if result.get("error"):
            raise Exception(result["error"])

        content_base64 = result.get("content_base64")
        if not content_base64:
            return None

        content = base64.b64decode(content_base64)
        filename = filename_from_content_disposition(result.get("content_disposition"))
        if not filename:
            filename = default_invoice_filename(fattura_id, content)

        return {
            "content": content,
            "filename": filename,
            "content_type": result.get("content_type", ""),
        }

    async def close(self):
        """Chiudi browser"""
        if self.browser:
            await self.browser.close()
            self.browser = None

    async def fetch_all(self, date_from, date_to=None):
        """
        Scarica tutte le fatture (ricevute + emesse) per il periodo.
        Suddivide automaticamente in blocchi di 90 giorni.
        """
        if date_to is None:
            date_to = datetime.now().strftime("%Y-%m-%d")

        from_dt = datetime.strptime(date_from, "%Y-%m-%d")
        to_dt = datetime.strptime(date_to, "%Y-%m-%d")

        all_ricevute = []
        all_emesse = []

        # Suddividi in blocchi di 90 giorni
        ranges = split_date_range(from_dt, to_dt, 90)

        for i, (start, end) in enumerate(ranges):
            dal = start.strftime("%d%m%Y")
            al = end.strftime("%d%m%Y")
            self.log("INFO", f"Periodo {i + 1}/{len(ranges)}: {start.strftime('%d/%m/%Y')} - {end.strftime('%d/%m/%Y')}")

            try:
                ricevute = await self.get_fatture_ricevute(dal, al)
                all_ricevute.extend(ricevute)
            except Exception as e:
                self.log("WARN", f"Errore fatture ricevute: {e}")

            try:
                emesse = await self.get_fatture_emesse(dal, al)
                all_emesse.extend(emesse)
            except Exception as e:
                self.log("WARN", f"Errore fatture emesse: {e}")

        self.log("INFO", f"Totale: {len(all_ricevute)} ricevute, {len(all_emesse)} emesse")
        return all_ricevute, all_emesse


def split_date_range(from_dt, to_dt, max_days=90):
    """Suddivide un range di date in blocchi di max_days"""
    ranges = []
    current = from_dt
    while current < to_dt:
        end = min(current + timedelta(days=max_days - 1), to_dt)
        ranges.append((current, end))
        current = end + timedelta(days=1)
    return ranges


def init_db(db_path):
    """Inizializza database SQLite"""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fatture (
            id TEXT PRIMARY KEY,
            sdi_id TEXT UNIQUE,
            numero_fattura TEXT,
            data_fattura TEXT,
            fornitore_denominazione TEXT,
            fornitore_piva TEXT,
            importo_totale REAL,
            imponibile REAL,
            iva REAL,
            tipo_documento TEXT,
            stato TEXT DEFAULT 'acquisita',
            direzione TEXT,
            xml_content TEXT,
            json_content TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


def save_fattura(conn, fattura, direzione, xml_content=None):
    """Salva una fattura nel database"""
    fattura_id = fattura.get("tipoInvio", "") + str(fattura.get("idFattura", ""))
    sdi_id = fattura.get("identificativoSdi", fattura_id)

    try:
        conn.execute(
            """INSERT OR IGNORE INTO fatture
               (id, sdi_id, numero_fattura, data_fattura, fornitore_denominazione,
                fornitore_piva, importo_totale, tipo_documento, direzione, xml_content, json_content)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                fattura_id,
                sdi_id,
                fattura.get("numero", ""),
                fattura.get("dataFattura", fattura.get("data", "")),
                fattura.get("denominazioneCedente", fattura.get("denominazioneCessionario", "")),
                fattura.get("codiceFiscaleCedente", fattura.get("codiceFiscaleCessionario", "")),
                fattura.get("importoTotale", 0),
                fattura.get("tipoDocumento", ""),
                direzione,
                xml_content,
                json.dumps(fattura, default=str),
            ),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def filename_from_content_disposition(content_disposition):
    """Estrae un filename RFC 6266/5987 da Content-Disposition."""
    if not content_disposition:
        return None

    match = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition, flags=re.IGNORECASE)
    if match:
        return sanitize_filename(unquote(match.group(1).strip()))

    match = re.search(r'filename="?([^";]+)"?', content_disposition, flags=re.IGNORECASE)
    if match:
        return sanitize_filename(match.group(1).strip())

    return None


def sanitize_filename(filename):
    filename = os.path.basename(filename or "")
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)
    filename = filename.strip("._")
    return filename or None


def default_invoice_filename(fattura_id, content):
    if isinstance(content, bytes) and content.startswith(b"<?xml"):
        return f"{fattura_id}.xml"
    return f"{fattura_id}.xml.p7m"


def invoice_file_content(downloaded_file):
    if isinstance(downloaded_file, dict):
        return downloaded_file.get("content")
    return downloaded_file


def invoice_xml_content_for_db(downloaded_file):
    """Restituisce XML testuale solo quando il file scaricato e' davvero XML."""
    content = invoice_file_content(downloaded_file)
    if isinstance(content, bytes) and content.startswith(b"<?xml"):
        return content.decode("utf-8")
    if isinstance(content, str) and content.lstrip().startswith("<?xml"):
        return content
    return None


def save_xml_file(xml_path, fattura_id, downloaded_file):
    """Salva il file fattura su disco senza conversioni testuali."""
    content = invoice_file_content(downloaded_file)
    if not content:
        return None

    os.makedirs(xml_path, exist_ok=True)
    filename = None
    if isinstance(downloaded_file, dict):
        filename = sanitize_filename(downloaded_file.get("filename"))
    filename = filename or default_invoice_filename(fattura_id, content)
    filepath = os.path.join(xml_path, filename)

    if isinstance(content, bytes):
        with open(filepath, "wb") as f:
            f.write(content)
    else:
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)

    return filepath


async def main():
    parser = argparse.ArgumentParser(description="ADE Scraper V2 - Fatture Elettroniche")
    parser.add_argument("--username", default=os.getenv("ADE_USERNAME"), help="Codice fiscale operatore")
    parser.add_argument("--password", default=os.getenv("ADE_PASSWORD"), help="Password Entratel")
    parser.add_argument("--pin", default=os.getenv("ADE_PIN"), help="PIN Entratel")
    parser.add_argument("--codice-fiscale", default=os.getenv("ADE_CODICE_FISCALE"), help="P.IVA/CF azienda")
    parser.add_argument("--service", default=os.getenv("ADE_SERVICE", "entratel"), help="Tipo servizio")
    parser.add_argument("--from", dest="date_from", default=os.getenv("ADE_START_DATE", "2025-01-01"), help="Data inizio (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", default=None, help="Data fine (default: oggi)")
    parser.add_argument("--db", default=os.getenv("DB_PATH", "output/fatture.db"), help="Path database SQLite")
    parser.add_argument("--xml-dir", default=os.getenv("XML_PATH", "output/xml"), help="Cartella XML")
    parser.add_argument("--no-xml", action="store_true", help="Non scaricare XML")
    parser.add_argument("--json", action="store_true", help="Esporta anche in JSON")
    parser.add_argument("--test", action="store_true", help="Solo test connessione")
    args = parser.parse_args()

    if not args.username or not args.password or not args.pin:
        print("\033[91mErrore: credenziali obbligatorie. Usa --username, --password, --pin oppure file .env\033[0m")
        sys.exit(1)

    print("\n\033[1m" + "=" * 60)
    print("  ADE SCRAPER V2 - Fatture Elettroniche")
    print("=" * 60 + "\033[0m\n")

    scraper = AdeScraperV2(
        username=args.username,
        password=args.password,
        pin=args.pin,
        codice_fiscale=args.codice_fiscale or args.username,
        service=args.service,
    )

    try:
        # Autenticazione
        await scraper.authenticate()

        if args.test:
            print("\n\033[92mTest connessione riuscito!\033[0m")
            await scraper.close()
            return

        # Fetch fatture
        ricevute, emesse = await scraper.fetch_all(args.date_from, args.date_to)

        # Salva su DB
        conn = init_db(args.db)
        new_count = 0
        skip_count = 0

        print(f"\n\033[1mSalvataggio {len(ricevute)} fatture ricevute...\033[0m")
        for f in ricevute:
            downloaded_file = None
            if not args.no_xml:
                try:
                    downloaded_file = await scraper.download_xml(f)
                    fattura_id = f.get("tipoInvio", "") + str(f.get("idFattura", ""))
                    save_xml_file(args.xml_dir, fattura_id, downloaded_file)
                except Exception:
                    pass
            xml = invoice_xml_content_for_db(downloaded_file)
            if save_fattura(conn, f, "ricevuta", xml):
                new_count += 1
            else:
                skip_count += 1

        print(f"\033[1mSalvataggio {len(emesse)} fatture emesse...\033[0m")
        for f in emesse:
            downloaded_file = None
            if not args.no_xml:
                try:
                    downloaded_file = await scraper.download_xml(f)
                    fattura_id = f.get("tipoInvio", "") + str(f.get("idFattura", ""))
                    save_xml_file(args.xml_dir, fattura_id, downloaded_file)
                except Exception:
                    pass
            xml = invoice_xml_content_for_db(downloaded_file)
            if save_fattura(conn, f, "emessa", xml):
                new_count += 1
            else:
                skip_count += 1

        conn.close()

        # Export JSON
        if args.json:
            json_path = os.path.join(os.path.dirname(args.db), "fatture.json")
            with open(json_path, "w", encoding="utf-8") as jf:
                json.dump({"ricevute": ricevute, "emesse": emesse}, jf, indent=2, default=str, ensure_ascii=False)
            print(f"\033[92mJSON esportato: {json_path}\033[0m")

        print(f"\n\033[1m{'=' * 60}\033[0m")
        print(f"\033[92m  Completato: {new_count} nuove, {skip_count} gia presenti\033[0m")
        print(f"\033[92m  Database: {args.db}\033[0m")
        if not args.no_xml:
            print(f"\033[92m  XML: {args.xml_dir}/\033[0m")
        print(f"\033[1m{'=' * 60}\033[0m\n")

    except Exception as e:
        print(f"\n\033[91mErrore: {e}\033[0m\n")
        sys.exit(1)
    finally:
        await scraper.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
