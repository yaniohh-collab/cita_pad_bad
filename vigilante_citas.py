#!/usr/bin/env python3
"""
Vigilante de citas de empadronamiento (OVAC Ayuntamiento de Badajoz).

Consulta directamente la API que usa el calendario de la web
(api.ovac.councilbox.com/graphql) y te avisa por Telegram cuando un día pasa
a tener hueco. NO reserva nada: la reserva la haces tú con el enlace del aviso.

Cómo lee la disponibilidad (igual que el calendario de la web):
  companyOVACSchedule(month "MM-YYYY") -> monthSchedule {día: estado}
      0 = cerrado / aún no abierto, 1 = con hueco, 2 = completo
  companyOVACDaySlots(date) -> franjas de 15 min del día con hueco

Variables de entorno:
  TELEGRAM_BOT_TOKEN   token de tu bot
  TELEGRAM_CHAT_ID     tu chat_id numérico

Uso:
  python vigilante_citas.py --estado                # muestra el estado actual
  python vigilante_citas.py --test-telegram         # prueba el aviso
  python vigilante_citas.py --once                  # una comprobación
  python vigilante_citas.py --duracion 350          # bucle durante 350 min
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

COMPANY_ID = "1800"
STATUTE_ID = "5558"  # trámite: empadronamiento
API = "https://api.ovac.councilbox.com/graphql"
URL = ("https://ovac.aytobadajoz.es/appointmentform/new/company/"
       f"{COMPANY_ID}/procedure/{STATUTE_ID}/date")
TZ = ZoneInfo("Europe/Madrid")
STATE_FILE = Path("estado_citas.json")

LIBRE, COMPLETO = 1, 2

Q_MONTH = ("query CompanyOVACSchedule($companyId: ID!, $statuteId: ID, "
           "$month: String, $reservedMode: Boolean) { companyOVACSchedule("
           "companyId: $companyId, statuteId: $statuteId, month: $month, "
           "reservedMode: $reservedMode) }")
Q_DAY = ("query companyOVACDaySlots($companyId: ID!, $date: String, "
         "$statuteId: ID, $userTimezone: Int, $reservedMode: Boolean) { "
         "companyOVACDaySlots(companyId: $companyId, date: $date, "
         "statuteId: $statuteId, userTimezone: $userTimezone, "
         "reservedMode: $reservedMode) }")


def log(msg):
    print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def hoy():
    return datetime.now(TZ).date()


# ---------- Telegram ----------
def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID; no se envía aviso.")
        return False
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text,
        "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception as e:  # noqa: BLE001
        log(f"Error enviando a Telegram: {type(e).__name__}")
        return False


# ---------- API de citas ----------
def gql(query, variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Content-Type": "application/json",
        "Origin": "https://ovac.aytobadajoz.es",
        "Referer": "https://ovac.aytobadajoz.es/",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode())
    if data.get("errors"):
        raise RuntimeError(f"Error de la API: {data['errors']}")
    return data["data"]


def month_schedule(year, month):
    """Devuelve {date: estado} para un mes."""
    d = gql(Q_MONTH, {"companyId": COMPANY_ID, "statuteId": STATUTE_ID,
                      "month": f"{month:02d}-{year}", "reservedMode": False})
    sched = (d.get("companyOVACSchedule") or {}).get("monthSchedule")
    if not isinstance(sched, dict):
        raise RuntimeError(f"Respuesta inesperada del calendario: {d}")
    return {date(year, month, int(k)): int(v or 0) for k, v in sched.items()}


def day_slots(day):
    """Horas (hora de Madrid) con hueco en un día concreto."""
    d = gql(Q_DAY, {"companyId": COMPANY_ID, "statuteId": STATUTE_ID,
                    "date": f"{day.isoformat()}T00:00:00.000Z",
                    "userTimezone": int(datetime.now(TZ).utcoffset()
                                        .total_seconds() // 60),
                    "reservedMode": False})
    horas = []
    for s in d.get("companyOVACDaySlots") or []:
        if s.get("disabled") or not s.get("availability"):
            continue
        t = datetime.fromisoformat(s["date"].replace("Z", "+00:00"))
        horas.append(t.astimezone(TZ).strftime("%H:%M"))
    return horas


def months_between(a, b):
    y, m = a.year, a.month
    while (y, m) <= (b.year, b.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def check_once(hasta, horizonte=None):
    """Devuelve (libres, resumen): libres = {fecha_iso: [horas]} hasta
    'hasta'; resumen = primer día libre mirando hasta 'horizonte'."""
    h = hoy()
    sched = {}
    for y, m in months_between(h, max(hasta, horizonte or hasta)):
        sched.update(month_schedule(y, m))
        time.sleep(random.uniform(0.5, 1.5))
    libres_todo = sorted(d for d, v in sched.items() if v == LIBRE and d >= h)
    libres = {}
    for d in libres_todo:
        if d > hasta:
            break
        libres[d.isoformat()] = day_slots(d)
    primero = libres_todo[0].strftime("%d/%m/%Y") if libres_todo else "ninguno"
    completos = sum(1 for d, v in sched.items() if v == COMPLETO and d >= h)
    resumen = (f"primer día con hueco: {primero} "
               f"(mirando hasta {max(hasta, horizonte or hasta):%d/%m/%Y}); "
               f"días completos: {completos}")
    return libres, resumen


# ---------- Estado ----------
def load_state():
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        st = {}
    st.setdefault("libres", [])      # días con hueco en la última comprobación
    st.setdefault("ultimo_resumen", "")
    st.setdefault("fallos", 0)
    st.setdefault("ultimo_latido", "")
    return st


def save_state(st):
    STATE_FILE.write_text(json.dumps(st))


def fmt_dia(iso):
    d = date.fromisoformat(iso)
    dias = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
    return f"{dias[d.weekday()]} {d:%d/%m}"


def one_round(st, hasta, urgente):
    # Una vez al día (desde las 9:00) miramos 4 meses y mandamos un
    # "sigo vivo" con el primer día libre, para que sepas que funciona.
    ahora = datetime.now(TZ)
    latido = ahora.hour >= 9 and st["ultimo_latido"] != ahora.date().isoformat()
    horizonte = hoy() + timedelta(days=120) if latido else None
    libres, resumen = check_once(hasta, horizonte)
    if latido:
        if send_telegram(f"👀 Sigo vigilando (cada ~2 min). Ahora mismo: "
                         f"{resumen}."):
            st["ultimo_latido"] = ahora.date().isoformat()
    previos = set(st["libres"])
    nuevos = [d for d in sorted(libres) if d not in previos]
    log(f"En ventana: {len(libres)} día(s) con hueco; {resumen}")
    if nuevos:
        lineas = []
        for d in nuevos:
            marca = "🔥 " if date.fromisoformat(d) <= urgente else ""
            horas = ", ".join(libres[d][:8]) or "(sin horas visibles)"
            lineas.append(f"{marca}{fmt_dia(d)}: {horas}")
        msg = ("📅 ¡Hueco para empadronamiento en Badajoz!\n"
               + "\n".join(lineas) + f"\n\nReserva YA: {URL}")
        log(msg)
        send_telegram(msg)
    # Guardamos los días libres actuales: si uno se llena y vuelve a
    # liberarse (cancelación), se avisará otra vez.
    st["libres"] = sorted(libres)
    st["ultimo_resumen"] = resumen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hasta", type=date.fromisoformat, default=None,
                    help="avisar de huecos hasta esta fecha (AAAA-MM-DD). "
                         "Por defecto, hoy + --days")
    ap.add_argument("--days", type=int, default=15,
                    help="días que se marcan como urgentes (🔥)")
    ap.add_argument("--intervalo", type=float, default=2.0,
                    help="minutos entre comprobaciones (±30%%)")
    ap.add_argument("--duracion", type=float, default=0,
                    help="minutos que dura el bucle (0 = infinito)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--estado", action="store_true",
                    help="muestra el estado del calendario y sale")
    ap.add_argument("--test-telegram", action="store_true")
    a = ap.parse_args()

    if a.test_telegram:
        ok = send_telegram("✅ Prueba del vigilante de citas: Telegram funciona.")
        sys.exit(0 if ok else 1)

    urgente = hoy() + timedelta(days=a.days)
    hasta = a.hasta or urgente

    if a.estado:
        libres, resumen = check_once(hasta, hoy() + timedelta(days=120))
        print(resumen)
        for d, horas in libres.items():
            print(f"  {fmt_dia(d)}: {', '.join(horas)}")
        return

    st = load_state()
    fin = time.time() + a.duracion * 60 if a.duracion else None
    while True:
        try:
            one_round(st, hasta, urgente)
            if st["fallos"] >= 5:
                send_telegram("✅ El vigilante de citas vuelve a funcionar.")
            st["fallos"] = 0
        except Exception as e:  # noqa: BLE001
            st["fallos"] += 1
            log(f"Error en la comprobación ({st['fallos']}): "
                f"{type(e).__name__}: {e}")
            if st["fallos"] == 5:
                send_telegram("⚠️ El vigilante de citas lleva 5 fallos seguidos "
                              f"({type(e).__name__}). Puede que la web haya "
                              "cambiado o esté caída.")
        save_state(st)
        if a.once:
            break
        espera = a.intervalo * 60 * random.uniform(0.7, 1.3)
        if fin and time.time() + espera > fin:
            break
        time.sleep(espera)


if __name__ == "__main__":
    main()
