#!/usr/bin/env python3
"""
Vigilante de citas de empadronamiento (OVAC Ayuntamiento de Badajoz).

Abre la página con Playwright, lee las respuestas JSON que carga la propia
página y, si encuentra fechas con hueco en los próximos N días, te avisa por
Telegram. NO reserva nada: la reserva la haces tú con el enlace del aviso.

Variables de entorno necesarias:
  TELEGRAM_BOT_TOKEN   token de tu bot (nuevo, tras /revoke en BotFather)
  TELEGRAM_CHAT_ID     tu chat_id numérico

Uso:
  python vigilante_citas.py --test-telegram     # prueba el aviso
  python vigilante_citas.py --debug --once      # una pasada y guarda evidencias
  python vigilante_citas.py                     # bucle continuo (10-15 min)
"""
import argparse
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = ("https://ovac.aytobadajoz.es/appointmentform/new/company/1800/"
       "procedure/5558/date")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
STATE_FILE = Path("estado_citas.json")
DEBUG_DIR = Path("debug_citas")

# Claves típicas que indican "no hay hueco" cuando valen False/0/lista vacía.
AVAIL_KEYS = {"available", "disponible", "free", "isavailable", "hasslots",
              "hasavailability", "enabled", "bookable"}
SLOT_KEYS = {"slots", "huecos", "times", "horas", "availabletimes"}


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------- Telegram ----------
def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID; no se envía aviso.")
        return False
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception as e:  # noqa: BLE001
        log(f"Error enviando a Telegram: {type(e).__name__}")
        return False


# ---------- Extracción de fechas ----------
def _dict_says_unavailable(d):
    for k, v in d.items():
        kl = str(k).lower()
        if kl in AVAIL_KEYS and (v is False or v == 0):
            return True
        if kl in SLOT_KEYS and isinstance(v, list) and len(v) == 0:
            return True
    return False


def extract_dates(obj, found=None):
    """Recorre un JSON y devuelve fechas AAAA-MM-DD que no estén marcadas
    como no disponibles."""
    if found is None:
        found = set()
    if isinstance(obj, dict):
        if not _dict_says_unavailable(obj):
            for v in obj.values():
                if isinstance(v, str) and DATE_RE.match(v):
                    found.add(DATE_RE.match(v).group(1))
        for v in obj.values():
            if isinstance(v, (dict, list)):
                extract_dates(v, found)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, str) and DATE_RE.match(v):
                found.add(DATE_RE.match(v).group(1))
            else:
                extract_dates(v, found)
    return found


# ---------- Una pasada ----------
def check_once(days, url_filter, debug):
    hoy = date.today()
    limite = hoy + timedelta(days=days)
    dates = set()
    seen_urls = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(locale="es-ES", timezone_id="Europe/Madrid",
                                  viewport={"width": 1280, "height": 900})
        page = ctx.new_page()

        def on_response(resp):
            try:
                ctype = resp.headers.get("content-type", "")
                if "json" not in ctype:
                    return
                if url_filter and url_filter not in resp.url:
                    return
                body = resp.json()
            except Exception:  # noqa: BLE001
                return
            seen_urls.append(resp.url)
            found = extract_dates(body)
            dates.update(found)
            if debug:
                DEBUG_DIR.mkdir(exist_ok=True)
                name = re.sub(r"\W+", "_", resp.url)[-80:]
                (DEBUG_DIR / f"{name}.json").write_text(
                    json.dumps(body, ensure_ascii=False, indent=2))

        page.on("response", on_response)
        page.goto(URL, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(4000)
        if debug:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / "pagina.png"), full_page=True)
        browser.close()

    en_ventana = sorted(d for d in dates
                        if hoy <= date.fromisoformat(d) <= limite)
    if debug:
        log(f"URLs JSON vistas: {seen_urls}")
        log(f"Todas las fechas detectadas: {sorted(dates)}")
    return en_ventana


# ---------- Estado (evita avisos repetidos) ----------
def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {"avisadas": []}


def save_state(st):
    STATE_FILE.write_text(json.dumps(st))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=15, help="ventana en días")
    ap.add_argument("--min", type=int, default=10, help="minutos mínimo")
    ap.add_argument("--max", type=int, default=15, help="minutos máximo")
    ap.add_argument("--url-filter", default="",
                    help="texto que debe contener la URL de la API de citas "
                         "(descúbrelo con --debug)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    a = ap.parse_args()

    if a.test_telegram:
        ok = send_telegram("✅ Prueba del vigilante de citas: Telegram funciona.")
        sys.exit(0 if ok else 1)

    fallos = 0
    while True:
        try:
            fechas = check_once(a.days, a.url_filter, a.debug)
            fallos = 0
            st = load_state()
            hoy = date.today().isoformat()
            st["avisadas"] = [d for d in st["avisadas"] if d >= hoy]
            nuevas = [d for d in fechas if d not in st["avisadas"]]
            if nuevas:
                msg = ("📅 Posible cita de empadronamiento en Badajoz para: "
                       + ", ".join(nuevas) + f"\nReserva rápido: {URL}")
                log(msg)
                if send_telegram(msg):
                    st["avisadas"].extend(nuevas)
                    save_state(st)
            else:
                log("Sin huecos nuevos en la ventana.")
        except Exception as e:  # noqa: BLE001
            fallos += 1
            log(f"Error en la comprobación ({fallos}): {type(e).__name__}: {e}")
            if fallos == 5:
                send_telegram("⚠️ El vigilante de citas lleva 5 fallos seguidos. "
                              "Revisa el script o si la web ha cambiado.")
        if a.once:
            break
        espera = random.uniform(a.min, a.max) * 60
        log(f"Próxima comprobación en {espera / 60:.1f} min.")
        time.sleep(espera)


if __name__ == "__main__":
    main()
