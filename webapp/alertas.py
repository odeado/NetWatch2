"""Avisos al celular / correo cuando algo importante se cae (y cuando vuelve).

Que se vigila:
- Equipos marcados como "critico" en su ficha.
- Dispositivos de red (switches, routers, firewalls...) de la pestana Infraestructura:
  si cae un switch cae toda la oficina, asi que se avisa aunque nadie lo haya
  marcado como critico (se puede apagar con "incluir_dispositivos_red": false).

Canales (scanner/config.json > "alertas"):
- ntfy (https://ntfy.sh): notificacion push en el celular con la app gratis "ntfy".
  Se suscribe al "topic" y listo, sin cuentas ni tokens. El topic es la "clave":
  que sea largo y no se comparta. Tambien sirve un servidor ntfy propio.
- email (SMTP), opcional.

Se llama una vez por ciclo desde scanner/monitor.py. El estado de cada aviso
queda en la tabla alertas_enviadas para no repetir el mismo aviso mientras siga
caido, avisar una sola vez cuando vuelve y volver a avisar si se cae de nuevo.

Probar los canales:  python alertas.py --probar
"""
import json
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path

import db
from db._core import conexion

MAX_INDIVIDUALES = 5      # si caen mas de estos en un ciclo, va un solo aviso resumen
DEFECTOS = {
    "habilitado": True,
    "umbral_offline_min": 3,
    "avisar_recuperacion": True,
    "incluir_dispositivos_red": True,
    "ignorar_caidas_mayores_horas": 24,
}


def _cfg(config):
    c = dict(DEFECTOS)
    c.update((config or {}).get("alertas") or {})
    return c


def _crear_tabla(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS alertas_enviadas (
               ip TEXT PRIMARY KEY, nombre TEXT, desde TEXT,
               abierta INTEGER NOT NULL DEFAULT 1,
               enviada INTEGER NOT NULL DEFAULT 0,
               avisado_en TEXT)"""
    )


# ---------------------------------------------------------------- canales
def _enviar_ntfy(cfg, titulo, texto, prioridad, etiquetas, log):
    n = cfg.get("ntfy") or {}
    topic = (n.get("topic") or "").strip()
    if not topic:
        return None
    cuerpo = json.dumps({
        "topic": topic, "title": titulo, "message": texto,
        "priority": prioridad, "tags": etiquetas,
    }).encode("utf-8")
    req = urllib.request.Request((n.get("servidor") or "https://ntfy.sh").rstrip("/"), data=cuerpo,
                                 headers={"Content-Type": "application/json"}, method="POST")
    if n.get("token"):
        req.add_header("Authorization", "Bearer " + n["token"])
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"  [ALERTA ntfy FALLO] {type(exc).__name__}: {exc}")
        return False


def _enviar_email(cfg, titulo, texto, log):
    e = cfg.get("email") or {}
    if not (e.get("habilitado") and e.get("servidor") and e.get("para")):
        return None
    msg = MIMEText(texto, "plain", "utf-8")
    msg["Subject"] = titulo
    msg["From"] = e.get("desde") or e.get("usuario") or "netwatch@localhost"
    destinos = e["para"] if isinstance(e["para"], list) else [e["para"]]
    msg["To"] = ", ".join(destinos)
    try:
        with smtplib.SMTP(e["servidor"], int(e.get("puerto", 587)), timeout=20) as s:
            if e.get("usar_tls", True):
                s.starttls()
            if e.get("usuario"):
                s.login(e["usuario"], e.get("clave", ""))
            s.sendmail(msg["From"], destinos, msg.as_string())
        return True
    except (smtplib.SMTPException, OSError) as exc:
        log(f"  [ALERTA email FALLO] {type(exc).__name__}: {exc}")
        return False


def enviar(cfg, titulo, texto, urgente=True, log=print):
    """Manda por todos los canales configurados. True si al menos uno lo entrego;
    None si no hay ningun canal configurado."""
    resultados = [
        _enviar_ntfy(cfg, titulo, texto, 5 if urgente else 3,
                     ["rotating_light"] if urgente else ["white_check_mark"], log),
        _enviar_email(cfg, titulo, texto, log),
    ]
    usados = [r for r in resultados if r is not None]
    if not usados:
        return None
    return any(usados)


# ---------------------------------------------------------------- deteccion
def _minutos(desde):
    try:
        return (datetime.now() - datetime.fromisoformat(desde)).total_seconds() / 60
    except (ValueError, TypeError):
        return None


def _hay_caidos_y_estado(cfg):
    """(caidos, estado_por_ip). caidos: {ip: {nombre, desde, detalle}} de lo que se
    vigila; estado_por_ip: {ip: True/False} para saber si algo ya volvio."""
    caidos, estado = {}, {}
    if cfg.get("incluir_dispositivos_red"):
        for d in db.list_dispositivos():
            ip = (d.get("ip") or "").strip()
            if not ip:
                continue
            if not d.get("sin_datos"):
                estado[ip] = bool(d.get("en_linea"))
            if not d.get("en_linea") and not d.get("sin_datos") and d.get("desde"):
                ub = " / ".join(p for p in (d.get("sucursal"), d.get("piso")) if p)
                caidos[ip] = {"nombre": d.get("nombre") or ip, "desde": d["desde"],
                              "detalle": f"{(d.get('tipo') or 'dispositivo')} {d.get('marca') or ''} {d.get('modelo') or ''}".strip()
                                         + (f" - {ub}" if ub else "")}
    for e in db.list_equipos():
        ip = (e.get("ip") or "").strip()
        if not ip or e.get("sin_datos"):
            continue
        estado.setdefault(ip, bool(e.get("en_linea")))
        if (e.get("critico") and not e.get("en_linea") and e.get("desde")
                and e.get("estado_deteccion") != "descartado" and not e.get("ip_temporal")
                and ip not in caidos):
            ub = " / ".join(p for p in (e.get("sucursal"), e.get("ciudad")) if p)
            caidos[ip] = {"nombre": e.get("hostname") or e.get("responsable") or ip, "desde": e["desde"],
                          "detalle": "equipo critico" + (f" - {ub}" if ub else "")}
    return caidos, estado


def _fmt_dur(min_):
    min_ = int(round(min_))
    if min_ < 60:
        return f"{min_} min"
    h, m = divmod(min_, 60)
    if h < 24:
        return f"{h} h {m} min"
    return f"{h // 24} d {h % 24} h"


def revisar(config, log=print):
    cfg = _cfg(config)
    if not cfg.get("habilitado"):
        return
    umbral = float(cfg.get("umbral_offline_min", 3))
    limite_viejo = float(cfg.get("ignorar_caidas_mayores_horas", 24)) * 60
    caidos, estado = _hay_caidos_y_estado(cfg)
    ahora = datetime.now().isoformat()

    with conexion() as conn:
        _crear_tabla(conn)
        filas = {r["ip"]: dict(r) for r in conn.execute("SELECT * FROM alertas_enviadas")}

        # --- nuevas caidas
        nuevas = []
        for ip, c in caidos.items():
            min_ = _minutos(c["desde"])
            f = filas.get(ip)
            if min_ is None or (f and f["abierta"] and f["desde"] == c["desde"]):
                continue
            if min_ >= limite_viejo and not f:   # caida vieja ya conocida: no se avisa
                conn.execute("INSERT OR REPLACE INTO alertas_enviadas(ip,nombre,desde,abierta,enviada,avisado_en) VALUES(?,?,?,1,0,?)",
                             (ip, c["nombre"], c["desde"], ahora))
                continue
            if min_ >= umbral:
                nuevas.append((ip, c, min_))
        if nuevas:
            if len(nuevas) > MAX_INDIVIDUALES:
                lineas = [f"- {c['nombre']} ({ip}) hace {_fmt_dur(m)}" for ip, c, m in nuevas[:15]]
                if len(nuevas) > 15:
                    lineas.append(f"... y {len(nuevas) - 15} mas")
                titulo, texto = f"NetWatch: {len(nuevas)} equipos caidos", "\n".join(lineas)
            elif len(nuevas) == 1:
                ip, c, m = nuevas[0]
                titulo = f"CAIDO: {c['nombre']}"
                texto = f"{c['nombre']} ({ip}) lleva {_fmt_dur(m)} sin responder.\n{c['detalle']}"
            else:
                titulo = f"NetWatch: {len(nuevas)} equipos caidos"
                texto = "\n".join(f"- {c['nombre']} ({ip}) hace {_fmt_dur(m)}" for ip, c, m in nuevas)
            ok = enviar(cfg, titulo, texto, urgente=True, log=log)
            if ok is None:
                log("  [ALERTAS] Sin canal configurado (alertas.ntfy.topic o alertas.email); no se aviso la caida.")
            elif ok:
                for ip, c, _m in nuevas:
                    conn.execute("INSERT OR REPLACE INTO alertas_enviadas(ip,nombre,desde,abierta,enviada,avisado_en) VALUES(?,?,?,1,1,?)",
                                 (ip, c["nombre"], c["desde"], ahora))
                log(f"  [ALERTA] Caida avisada: {', '.join(c['nombre'] for _i, c, _m in nuevas)}")
            # si fallo el envio no se marca nada: se reintenta en el proximo ciclo

        # --- recuperaciones
        vueltos = []
        for ip, f in filas.items():
            if f["abierta"] and ip not in caidos:
                if estado.get(ip) is True:
                    vueltos.append((ip, f))
                elif ip not in estado:           # ya no existe / dejo de vigilarse: se cierra sin avisar
                    conn.execute("UPDATE alertas_enviadas SET abierta=0 WHERE ip=?", (ip,))
        avisar = [(ip, f) for ip, f in vueltos if f["enviada"]]
        for ip, f in vueltos:
            if not f["enviada"] or not cfg.get("avisar_recuperacion"):
                conn.execute("UPDATE alertas_enviadas SET abierta=0 WHERE ip=?", (ip,))
        if avisar and cfg.get("avisar_recuperacion"):
            def dur(f):
                m = _minutos(f["desde"])
                return _fmt_dur(m) if m is not None else "?"
            if len(avisar) == 1:
                ip, f = avisar[0]
                titulo, texto = f"VOLVIO: {f['nombre']}", f"{f['nombre']} ({ip}) esta de nuevo en linea (estuvo caido {dur(f)})."
            else:
                titulo = f"NetWatch: {len(avisar)} equipos volvieron"
                texto = "\n".join(f"- {f['nombre']} ({ip})" for ip, f in avisar[:15])
            if enviar(cfg, titulo, texto, urgente=False, log=log):
                for ip, _f in avisar:
                    conn.execute("UPDATE alertas_enviadas SET abierta=0 WHERE ip=?", (ip,))
                log(f"  [ALERTA] Recuperacion avisada: {', '.join(f['nombre'] for _i, f in avisar)}")
        conn.commit()


def _cargar_config():
    ruta = Path(__file__).resolve().parent.parent / "scanner" / "config.json"
    return json.loads(ruta.read_text(encoding="utf-8"))


if __name__ == "__main__":
    if "--probar" in sys.argv:
        cfg = _cfg(_cargar_config())
        r = enviar(cfg, "NetWatch: prueba de alertas", "Si ves este aviso en el celular, las alertas funcionan.", True)
        print({None: "No hay ningun canal configurado (alertas.ntfy.topic o alertas.email).",
               True: "Enviado. Revisa el celular.", False: "Fallo el envio (mira el mensaje de arriba)."}[r])
    else:
        print(__doc__)
