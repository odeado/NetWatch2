"""Detecta reinicios de las PCs con agente usando la hora de arranque de
Windows (arranque_en, la manda el agente en cada heartbeat). Un reinicio es
muy rapido para el escaner (revisa cada 60-120 s) y casi nunca alcanza a ver
el "offline"; la hora de arranque cambia siempre.

Solo se registra "reinicio" cuando la PC venia encendida (su ultimo aviso
anterior fue pocos minutos antes del arranque). Si estuvo apagada un buen
rato (la prenden en la manana) no es un reinicio: eso ya lo cubren los
eventos online/offline del escaner, y se llenaria el panel cada manana."""
from datetime import datetime, timezone

from ._core import conexion

MAX_HUECO_SEG = 15 * 60       # ultimo aviso previo -> arranque nuevo
MIN_DIF_ARRANQUE_SEG = 30     # tolerancia de reloj entre dos lecturas del arranque


def _parse(iso):
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def detectar_reinicios(estados):
    """estados: {ip: info} de agentes_estado. Devuelve cuantos reinicios nuevos
    se registraron como evento tipo 'reinicio'."""
    nuevos = 0
    with conexion() as conn:
        for ip, info in (estados or {}).items():
            if not isinstance(info, dict):
                continue
            arranque = _parse(info.get("arranque_en"))
            visto = _parse(info.get("visto_en"))
            if not arranque or not visto:
                continue
            previo = conn.execute("SELECT arranque_en, visto_en FROM agente_arranque WHERE ip=?", (ip,)).fetchone()
            if previo is None:
                conn.execute("INSERT INTO agente_arranque (ip, arranque_en, visto_en) VALUES (?,?,?)",
                             (ip, arranque.isoformat(), visto.isoformat()))
                continue  # primera lectura: solo se guarda, no se inventa un evento
            arranque_prev = _parse(previo["arranque_en"])
            visto_prev = _parse(previo["visto_en"])
            if arranque_prev and (arranque - arranque_prev).total_seconds() > MIN_DIF_ARRANQUE_SEG:
                hueco = (arranque - visto_prev).total_seconds() if visto_prev else None
                if hueco is not None and hueco <= MAX_HUECO_SEG:
                    eq = conn.execute("SELECT id, hostname FROM equipos WHERE ip=?", (ip,)).fetchone()
                    if eq:
                        # los demas eventos guardan hora local sin zona (isoformat naive)
                        ts_local = datetime.fromtimestamp(arranque.timestamp()).isoformat()
                        conn.execute("INSERT INTO eventos (equipo_id, ip, hostname, tipo, ts) VALUES (?,?,?,?,?)",
                                     (eq["id"], ip, eq["hostname"], "reinicio", ts_local))
                        nuevos += 1
            if visto_prev is None or visto >= visto_prev:
                conn.execute("UPDATE agente_arranque SET arranque_en=?, visto_en=? WHERE ip=?",
                             (arranque.isoformat(), visto.isoformat(), ip))
        conn.commit()
    return nuevos
