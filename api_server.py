#!/usr/bin/env python3
"""
ADE Scraper V2 - API REST Server
Espone endpoint per acquisire fatture via HTTP
"""

import asyncio
import os
import json
import sqlite3
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS

from ade_scraper import AdeScraperV2, init_db, invoice_xml_content_for_db, save_fattura, save_xml_file, split_date_range

load_dotenv()

app = Flask(__name__)
CORS(app)

DB_PATH = os.getenv("DB_PATH", "output/fatture.db")
XML_PATH = os.getenv("XML_PATH", "output/xml")


@app.route("/api/test-connection", methods=["POST"])
def test_connection():
    """Testa la connessione con le credenziali"""
    data = request.json or {}
    username = data.get("username") or os.getenv("ADE_USERNAME")
    password = data.get("password") or os.getenv("ADE_PASSWORD")
    pin = data.get("pin") or os.getenv("ADE_PIN")
    codice_fiscale = data.get("codice_fiscale") or os.getenv("ADE_CODICE_FISCALE")

    if not username or not password or not pin:
        return jsonify({"success": False, "error": "Credenziali obbligatorie"}), 400

    async def run():
        scraper = AdeScraperV2(username, password, pin, codice_fiscale or username)
        try:
            await scraper.authenticate()
            return {"success": True, "message": "Connessione riuscita!", "logs": scraper.logs[-5:]}
        except Exception as e:
            return {"success": False, "error": str(e), "logs": scraper.logs}
        finally:
            await scraper.close()

    result = asyncio.run(run())
    return jsonify(result)


@app.route("/api/fetch-invoices", methods=["POST"])
def fetch_invoices():
    """Scarica fatture dal portale"""
    data = request.json or {}
    username = data.get("username") or os.getenv("ADE_USERNAME")
    password = data.get("password") or os.getenv("ADE_PASSWORD")
    pin = data.get("pin") or os.getenv("ADE_PIN")
    codice_fiscale = data.get("codice_fiscale") or os.getenv("ADE_CODICE_FISCALE")
    date_from = data.get("date_from") or os.getenv("ADE_START_DATE", "2025-01-01")
    date_to = data.get("date_to")
    download_xml = data.get("download_xml", True)

    if not username or not password or not pin:
        return jsonify({"success": False, "error": "Credenziali obbligatorie"}), 400

    async def run():
        scraper = AdeScraperV2(username, password, pin, codice_fiscale or username)
        try:
            await scraper.authenticate()
            ricevute, emesse = await scraper.fetch_all(date_from, date_to)

            conn = init_db(DB_PATH)
            new_count = 0
            skip_count = 0

            for f in ricevute:
                downloaded_file = None
                if download_xml:
                    try:
                        downloaded_file = await scraper.download_xml(f)
                        fid = f.get("tipoInvio", "") + str(f.get("idFattura", ""))
                        save_xml_file(XML_PATH, fid, downloaded_file)
                    except Exception:
                        pass
                xml = invoice_xml_content_for_db(downloaded_file)
                if save_fattura(conn, f, "ricevuta", xml):
                    new_count += 1
                else:
                    skip_count += 1

            for f in emesse:
                downloaded_file = None
                if download_xml:
                    try:
                        downloaded_file = await scraper.download_xml(f)
                        fid = f.get("tipoInvio", "") + str(f.get("idFattura", ""))
                        save_xml_file(XML_PATH, fid, downloaded_file)
                    except Exception:
                        pass
                xml = invoice_xml_content_for_db(downloaded_file)
                if save_fattura(conn, f, "emessa", xml):
                    new_count += 1
                else:
                    skip_count += 1

            conn.close()

            return {
                "success": True,
                "message": f"Completato: {new_count} nuove, {skip_count} gia presenti",
                "new": new_count,
                "skipped": skip_count,
                "total_ricevute": len(ricevute),
                "total_emesse": len(emesse),
            }
        except Exception as e:
            return {"success": False, "error": str(e), "logs": scraper.logs}
        finally:
            await scraper.close()

    result = asyncio.run(run())
    return jsonify(result)


@app.route("/api/invoices", methods=["GET"])
def list_invoices():
    """Lista fatture salvate"""
    direzione = request.args.get("direzione")
    limit = int(request.args.get("limit", 100))
    offset = int(request.args.get("offset", 0))

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    query = "SELECT id, sdi_id, numero_fattura, data_fattura, fornitore_denominazione, fornitore_piva, importo_totale, tipo_documento, stato, direzione, created_at FROM fatture"
    params = []

    if direzione:
        query += " WHERE direzione = ?"
        params.append(direzione)

    query += " ORDER BY data_fattura DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    rows = conn.execute(query, params).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM fatture" + (" WHERE direzione = ?" if direzione else ""), [direzione] if direzione else []).fetchone()[0]

    conn.close()

    return jsonify({
        "success": True,
        "data": [dict(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@app.route("/api/invoices/<invoice_id>", methods=["GET"])
def get_invoice(invoice_id):
    """Dettaglio fattura con XML"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM fatture WHERE id = ? OR sdi_id = ?", (invoice_id, invoice_id)).fetchone()
    conn.close()

    if not row:
        return jsonify({"success": False, "error": "Fattura non trovata"}), 404

    return jsonify({"success": True, "data": dict(row)})


@app.route("/api/stats", methods=["GET"])
def stats():
    """Statistiche fatture"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    totali = conn.execute("SELECT direzione, COUNT(*) as count, COALESCE(SUM(importo_totale), 0) as totale FROM fatture GROUP BY direzione").fetchall()
    conn.close()

    return jsonify({
        "success": True,
        "stats": {r["direzione"]: {"count": r["count"], "totale": r["totale"]} for r in totali},
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    print(f"\n  ADE Scraper V2 API Server")
    print(f"  http://localhost:{port}\n")
    app.run(host="0.0.0.0", port=port, debug=True)
