"""Encender PCs apagadas por Wake-on-LAN usando como REPETIDOR a otra PC
encendida de la misma subred que tenga el agente >= 1.5.0.

Una PC apagada no puede recibir ordenes (su agente no corre), y el paquete
magico no cruza la VPN (entra por enrutamiento, sin broadcast). Por eso la
orden "encender" va por Firebase hacia una vecina de la oficina, que manda el
paquete en la red local con la MAC de la ficha."""
import re
from datetime import datetime, timezone

import apagado_remoto
import db
import firebase_sync
import latido

AGENTE_MIN_ENCENDER = (1, 5, 0)
VISTO_MAX_SEG = 180        # el repetidor debe haber avisado hace menos de esto
CADUCA_SEG = 300
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

MOTIVOS = {
    "no_existe": "el equipo no existe",
    "sin_ip": "no tiene una IP fija (las ordenes y la subred se deducen de la IP)",
    "sin_mac": "la ficha no tiene una MAC valida",
    "ya_encendida": "ya figura encendida",
    "sin_repetidor": "no hay otra PC encendida en su misma red con el agente v1.5.0",
    "repetidor_ocupado": "el repetidor tiene otra orden pendiente (apagar/reiniciar); reintenta en un minuto",
    "error_firebase": "no se pudo enviar la orden a Firebase",
}


def norm_mac(mac):
    m = re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()
    return ":".join(m[i:i + 2] for i in range(0, 12, 2)) if len(m) == 12 else None


def _version(v):
    try:
        return tuple(int(x) for x in str(v or "").split("."))
    except ValueError:
        return ()


def _prefijo(ip):
    return ".".join(str(ip).split(".")[:3])


def elegir_repetidor(ip_destino, agentes):
    """IP de la PC de la misma subred /24 con el agente nuevo y el aviso mas
    reciente, o None."""
    ahora = datetime.now(timezone.utc)
    mejor = None
    for ip, info in agentes.items():
        if ip == ip_destino or not _IPV4.match(str(ip)) or _prefijo(ip) != _prefijo(ip_destino):
            continue
        if _version(info.get("agente_version")) < AGENTE_MIN_ENCENDER:
            continue
        visto = apagado_remoto._visto_utc(info)
        if not visto or (ahora - visto).total_seconds() > VISTO_MAX_SEG:
            continue
        if mejor is None or visto > mejor[0]:
            mejor = (visto, ip)
    return mejor[1] if mejor else None


def _encolar(repetidor_ip, destinos):
    """destinos: [(mac, nombre)]. Junta con una orden 'encender' que ya este
    pendiente en ese repetidor (una sola orden por IP). Devuelve (orden_id, motivo)."""
    try:
        previa = firebase_sync.leer_comando_equipo(repetidor_ip)
    except firebase_sync.FirebaseConfigError:
        return None, "error_firebase"
    macs, nombres, orden_id = [], [], None
    if previa:
        if previa.get("accion") != "encender":
            return None, "repetidor_ocupado"
        macs = [m for m in str(previa.get("macs") or "").split(",") if m]
        nombres = [n for n in str(previa.get("nombres") or "").split(";")]
        orden_id = previa.get("id")
    for mac, nombre in destinos:
        if mac not in macs:
            macs.append(mac)
            nombres.append(re.sub(r"[^A-Za-z0-9._ -]", "", nombre or "")[:40])
    ok, detalle = firebase_sync.encolar_comando_equipo(
        repetidor_ip, "encender", 0, "Encendido remoto (Wake-on-LAN)", orden_id=orden_id,
        caduca_seg=CADUCA_SEG, forzar=False,
        extra={"macs": ",".join(macs), "nombres": ";".join(nombres)})
    if not ok:
        print(f"[wake_on_lan] no se pudo encolar en {repetidor_ip}: {detalle}")
        return None, "error_firebase"
    # si habia una orden previa se conserva su id; si no, el id lo genero encolar_comando_equipo
    if orden_id:
        return orden_id, None
    try:
        nueva = firebase_sync.leer_comando_equipo(repetidor_ip) or {}
        return nueva.get("id"), None
    except firebase_sync.FirebaseConfigError:
        return None, "error_firebase"


def encender(equipo_ids, forzar=False):
    """Devuelve {'resultados': [{id, nombre, ip, estado, motivo, repetidor, orden_id}],
    'ordenes': [{repetidor, orden_id}]}."""
    agentes = firebase_sync.leer_agentes_estado()
    resultados, grupos = [], {}
    for eid in equipo_ids:
        e = db.get_equipo(eid)
        if e:
            latido.aplicar([e], agentes)
        if not e:
            resultados.append({"id": eid, "nombre": "", "ip": "", "estado": "omitido", "motivo": MOTIVOS["no_existe"]})
            continue
        nombre = e.get("hostname") or e.get("ip") or ""
        base = {"id": eid, "nombre": nombre, "ip": e.get("ip") or ""}
        ip = (e.get("ip") or "").strip()
        mac = norm_mac(e.get("mac"))
        if not _IPV4.match(ip):
            resultados.append(dict(base, estado="omitido", motivo=MOTIVOS["sin_ip"])); continue
        if not mac:
            resultados.append(dict(base, estado="omitido", motivo=MOTIVOS["sin_mac"])); continue
        # forzar: el panel puede tardar unos minutos en notar que se apago; mandar el
        # paquete a una PC que SI esta encendida no hace nada, asi que se puede saltar el filtro.
        if not forzar and e.get("en_linea") and not e.get("sin_datos"):
            resultados.append(dict(base, estado="omitido", motivo=MOTIVOS["ya_encendida"])); continue
        rep_ip = elegir_repetidor(ip, agentes)
        if not rep_ip:
            resultados.append(dict(base, estado="omitido", motivo=MOTIVOS["sin_repetidor"])); continue
        grupos.setdefault(rep_ip, []).append((base, mac))
    ordenes = []
    for rep_ip, items in grupos.items():
        orden_id, motivo = _encolar(rep_ip, [(mac, b["nombre"]) for b, mac in items])
        for base, _mac in items:
            if motivo:
                resultados.append(dict(base, estado="omitido", motivo=MOTIVOS[motivo], repetidor=rep_ip))
            else:
                resultados.append(dict(base, estado="enviado", repetidor=rep_ip, orden_id=orden_id))
        if not motivo:
            ordenes.append({"repetidor": rep_ip, "orden_id": orden_id})
    return {"resultados": resultados, "ordenes": ordenes}
