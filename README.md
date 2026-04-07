# ADE Scraper V2 - Fatture Elettroniche

Scraper Python per l'acquisizione automatica delle fatture elettroniche dal **Cassetto Fiscale** dell'Agenzia delle Entrate (portale Fatture e Corrispettivi).

## Funzionalita

- Login automatico via Fisconline/Entratel
- Wizard utenza automatico ("Me stesso")
- Intercettazione token B2B per API interne
- Download fatture **ricevute** e **emesse**
- Download **XML** di ogni fattura
- Salvataggio su **SQLite** o **JSON**
- Suddivisione automatica per periodi > 90 giorni
- CLI interattiva e modalita batch
- API REST opzionale (Flask)

## Requisiti

- Python 3.8+
- Playwright (browser headless)

## Installazione

```bash
pip install -r requirements.txt
playwright install chromium
```

## Uso Rapido

### CLI Interattiva
```bash
python ade_scraper.py --username CODICE_FISCALE --password PASSWORD --pin PIN --codice-fiscale PIVA --from 2025-01-01
```

### Con file .env
```bash
cp .env.example .env
# Modifica .env con le tue credenziali
python ade_scraper.py
```

### API REST
```bash
python api_server.py
# POST http://localhost:5000/api/fetch-invoices
```

## Configurazione (.env)

```env
ADE_USERNAME=CODICE_FISCALE
ADE_PASSWORD=password
ADE_PIN=1234567890
ADE_CODICE_FISCALE=partita_iva
ADE_SERVICE=entratel
ADE_START_DATE=2025-01-01
```

## Output

Le fatture vengono salvate in:
- `output/fatture.db` (SQLite)
- `output/xml/` (file XML originali)
- `output/fatture.json` (export JSON)

## Licenza

MIT - SicilyPOS / Click Menu
