"""Estado de encendido mas rapido usando el latido del agente (agentes_estado).

El escaner tarda varios minutos en marcar una PC como apagada (varios pings
fallidos seguidos, un ciclo por minuto). El agente avisa cada ~1 minuto, asi
que el latido reacciona antes. Esto SOLO ajusta lo que se muestra (en memoria):
no escribe en la base ni genera eventos o alertas de WhatsApp, esos siguen
siendo del escaner.

Reglas (solo para PCs con agente):
- Apagada: el ultimo latido tiene mas de APAGADA_SEG Y el escaner ya fallo al menos
  un ping seguido (dos senales, para no marcar apagada una PC encendida cuya
  tarea del agente se detuvo).
- Encendida: hay un latido de menos de ENCENDIDA_SEG (una PC que avisa ahora
  esta encendida, aunque el escaner todavia la vea caida; ej. recien encendida
  por Wake-on-LAN).
"""
import time
from datetime import datetime, timezone

import apagado_remoto
import firebase_sync

APAGADA_SEG = 150
ENCENDIDA_SEG = 100
CACHE_SEG = 10

_cache = {"t": 0.0, "datos": {}}


def agentes_cache():
    """leer_agentes_estado() con cache corto: el panel consulta /api/estado cada
    pocos segundos y no hay por que ir a Firebase en cada consulta."""
    if time.time() - _cache["t"] > CACHE_SEG:
        try:
            _cache["datos"] = firebase_sync.leer_agentes_estado() or {}
        except Exception:
            pass  # sin Firebase se muestra lo que dice el escaner
        _cache["t"] = time.time()
    return _cache["datos"]


def _local_iso(dt_utc):
    return dt_utc.astimezone().replace(tzinfo=None).isoformat()


def aplicar(equipos, agentes=None):
    """Ajusta en_linea/desde de cada dict de equipo segun el latido. Marca
    e['por_agente'] = 'apagada'|'encendida' cuando cambia el estado mostrado."""
    agentes = agentes_cache() if agentes is None else agentes
    if not agentes:
        return equipos
    por_host = {}
    for info in agentes.values():
        if isinstance(info, dict) and info.get("hostname"):
            por_host[str(info["hostname"]).upper()] = info
    ahora = datetime.now(timezone.utc)
    for e in equipos:
        if e.get("sin_datos"):
            continue
        info = agentes.get(e.get("ip")) or por_host.get(str(e.get("hostname") or "").upper())
        visto = apagado_remoto._visto_utc(info) if info else None
        if not visto:
            continue
        edad = (ahora - visto).total_seconds()
        if edad <= ENCENDIDA_SEG and not e.get("en_linea"):
            e["en_linea"] = 1
            e["desde"] = _local_iso(visto)
            e["por_agente"] = "encendida"
        elif edad > APAGADA_SEG and e.get("en_linea") and (e.get("fallos_consecutivos") or 0) >= 1:
            e["en_linea"] = 0
            e["desde"] = _local_iso(visto)
            e["por_agente"] = "apagada"
    return equipos
