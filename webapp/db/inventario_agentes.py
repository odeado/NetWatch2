"""Inventario que reporta el agente de cada PC (netwatch_agente.ps1 >= 1.2.0).

El agente deja en Firebase (inventario_agentes/{HOSTNAME}) lo que lee por WMI:
serie, RAM, disco, CPU, Windows, Office, antivirus, marca, modelo, MAC. Aca se
asocia cada reporte con su ficha SIN usar la IP como clave (un notebook de casa
con IP dinamica sigue siendo el mismo equipo) y se comparan los datos. Cuando
algo cambia NO se toca la ficha: se crea un "cambio pendiente" que el tecnico
aprueba o rechaza desde Administracion > Inventario de Equipos.
"""
import json
import re
from datetime import datetime

from ._core import conexion
from .equipos import update_ficha

# campo de la ficha -> clave del reporte del agente
CAMPOS = {
    "numero_serie": "serial_number", "ram": "ram", "almacenamiento": "storage",
    "marca": "brand", "modelo": "model", "cpu": "cpu", "gpu": "gpu",
    "placa_madre": "motherboard", "os": "os", "os_version": "os_version", "office": "office",
    "antivirus": "antivirus", "hostname": "hostname",
}
ETIQUETAS = {
    "numero_serie": "N. Serie", "ram": "RAM", "almacenamiento": "Almacenamiento",
    "marca": "Marca", "modelo": "Modelo", "cpu": "CPU", "gpu": "GPU",
    "placa_madre": "Placa madre", "os": "Windows", "os_version": "Version de Windows", "office": "Office",
    "antivirus": "Antivirus", "hostname": "Hostname", "mac": "MAC",
}
CAMPOS_APROBABLES = set(CAMPOS) | {"mac"}
# Datos "objetivos": se comparan contra la ficha aunque el agente no haya
# cambiado nada (ej. la ficha dice 4 GB y la PC tiene 8). Los de texto libre
# (Windows, Office, antivirus, CPU...) se escriben distinto en la ficha que como
# los nombra Windows, asi que solo se proponen si la PC los reporta distinto a
# su propio reporte anterior, o si la ficha los tiene vacios.
OBJETIVOS = {"numero_serie", "ram", "almacenamiento", "hostname"}


def _ahora():
    return datetime.now().isoformat(timespec="seconds")


def _norm_texto(v):
    return " ".join(str(v or "").lower().split())


def _norm_serie(v):
    return re.sub(r"\s+", "", str(v or "")).upper()


def _norm_mac(v):
    return re.sub(r"[^0-9A-Fa-f]", "", str(v or "")).upper()


def _gb(v):
    """'8 GB' / '8192 MB' / '1 TB' / '16' -> GB como numero (o None)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb)?", str(v or "").lower())
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    unidad = m.group(2) or "gb"
    return n * 1024 if unidad == "tb" else n / 1024 if unidad == "mb" else n


def _gb_total(v):
    """Suma todos los tamanos con unidad ('SSD 240 GB HDD 1000 GB' -> 1240).
    Si no hay ninguno con unidad, usa el primer numero."""
    pares = re.findall(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb)", str(v or "").lower())
    if not pares:
        return _gb(v)
    total = 0.0
    for n, u in pares:
        n = float(n.replace(",", "."))
        total += n * 1024 if u == "tb" else n / 1024 if u == "mb" else n
    return total


def _distinto(campo, actual, nuevo):
    """True si 'nuevo' (lo que reporta la PC) no coincide con 'actual' (ficha)."""
    if campo == "ram":
        a, n = _gb(actual), _gb(nuevo)
        return not (a is not None and n is not None and abs(a - n) < 0.5)
    if campo == "almacenamiento":
        a, n = _gb_total(actual), _gb_total(nuevo)
        # Windows muestra menos GB que la etiqueta del disco (500 -> ~465): 15% de tolerancia.
        return not (a and n and abs(a - n) / max(a, n) <= 0.15)
    if campo == "numero_serie":
        return _norm_serie(actual) != _norm_serie(nuevo)
    return _norm_texto(actual) != _norm_texto(nuevo)


def _asociar(conn, clave, rep, equipo_previo):
    """Devuelve el id de la ficha de esta PC, o None. Orden: la asociacion que
    ya se habia hecho antes, N. de serie, MAC, hostname (o el identificador
    escrito en el campo IP, ej. los notebooks 'Dinamica'), y por ultimo IP.
    Si un criterio apunta a mas de una ficha se considera ambiguo y se pasa al
    siguiente."""
    if equipo_previo:
        fila = conn.execute("SELECT id FROM equipos WHERE id = ?", (equipo_previo,)).fetchone()
        if fila:
            return fila["id"]
    equipos = [dict(r) for r in conn.execute("SELECT id, ip, hostname, mac, numero_serie FROM equipos")]

    def unico(ids):
        ids = set(ids)
        return next(iter(ids)) if len(ids) == 1 else None

    serie = _norm_serie(rep.get("serial_number"))
    if serie:
        r = unico(e["id"] for e in equipos if _norm_serie(e["numero_serie"]) == serie)
        if r:
            return r
    macs = {_norm_mac(m) for m in (rep.get("macs") or []) if len(_norm_mac(m)) == 12}
    if macs:
        r = unico(e["id"] for e in equipos if _norm_mac(e["mac"]) in macs)
        if r:
            return r
    host = str(rep.get("hostname") or "").strip().upper()
    if host:
        r = unico(e["id"] for e in equipos
                  if (e["hostname"] or "").strip().upper() == host or (e["ip"] or "").strip().upper() == host)
        if r:
            return r
    ips = {str(i).strip() for i in (rep.get("ips") or [])}
    if ips:
        r = unico(e["id"] for e in equipos if e["ip"] in ips)
        if r:
            return r
    return None


def _proponer(conn, equipo_id, campo, actual, nuevo, motivo, clave):
    """Crea (o actualiza) el cambio pendiente; no repite uno ya rechazado."""
    rechazados = conn.execute(
        "SELECT valor_nuevo FROM cambios_inventario WHERE equipo_id=? AND campo=? AND estado='rechazado'",
        (equipo_id, campo)).fetchall()
    if any(not _distinto(campo, r["valor_nuevo"], nuevo) for r in rechazados):
        return 0
    pend = conn.execute(
        "SELECT id, valor_nuevo, valor_actual FROM cambios_inventario WHERE equipo_id=? AND campo=? AND estado='pendiente'",
        (equipo_id, campo)).fetchone()
    if pend:
        if pend["valor_nuevo"] != nuevo or (pend["valor_actual"] or "") != (actual or ""):
            conn.execute(
                "UPDATE cambios_inventario SET valor_actual=?, valor_nuevo=?, motivo=?, detectado_en=?, agente_clave=? WHERE id=?",
                (actual, nuevo, motivo, _ahora(), clave, pend["id"]))
        return 0
    conn.execute(
        "INSERT INTO cambios_inventario (equipo_id, campo, valor_actual, valor_nuevo, motivo, agente_clave, detectado_en) "
        "VALUES (?,?,?,?,?,?,?)", (equipo_id, campo, actual, nuevo, motivo, clave, _ahora()))
    return 1


def _limpiar_pendiente(conn, equipo_id, campo):
    conn.execute("DELETE FROM cambios_inventario WHERE equipo_id=? AND campo=? AND estado='pendiente'",
                 (equipo_id, campo))


def procesar_reportes(reportes):
    """Procesa el nodo inventario_agentes completo ({clave: reporte}). Devuelve
    {'agentes', 'asociados', 'sin_asociar', 'cambios_nuevos'}."""
    resumen = {"agentes": 0, "asociados": 0, "sin_asociar": 0, "cambios_nuevos": 0}
    with conexion() as conn:
        # Un pendiente de dato objetivo que, con la regla actual o tras editar la
        # ficha, ya coincide con lo que reporta la PC deja de ser un cambio.
        for pend in [dict(r) for r in conn.execute(
                "SELECT id, equipo_id, campo, valor_nuevo FROM cambios_inventario WHERE estado='pendiente'")]:
            if pend["campo"] not in OBJETIVOS:
                continue
            fila = conn.execute("SELECT * FROM equipos WHERE id=?", (pend["equipo_id"],)).fetchone()
            ficha = ((dict(fila).get(pend["campo"]) if fila else None) or "").strip()
            if fila and ficha and not _distinto(pend["campo"], ficha, pend["valor_nuevo"]):
                conn.execute("DELETE FROM cambios_inventario WHERE id=?", (pend["id"],))
        for clave, rep in (reportes or {}).items():
            if not isinstance(rep, dict) or not (rep.get("hostname") or "").strip():
                continue
            resumen["agentes"] += 1
            previo = conn.execute("SELECT * FROM agente_inventario WHERE clave=?", (clave,)).fetchone()
            equipo_previo = previo["equipo_id"] if previo else None
            if previo and previo["reportado_en"] == rep.get("reportado_en") and equipo_previo:
                resumen["asociados"] += 1
                continue  # mismo reporte ya procesado
            anterior = json.loads(previo["payload"]) if previo and previo["payload"] else None
            equipo_id = _asociar(conn, clave, rep, equipo_previo)
            conn.execute(
                "INSERT INTO agente_inventario (clave, hostname, equipo_id, payload, reportado_en, procesado_en) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(clave) DO UPDATE SET hostname=excluded.hostname, "
                "equipo_id=excluded.equipo_id, payload=excluded.payload, reportado_en=excluded.reportado_en, "
                "procesado_en=excluded.procesado_en",
                (clave, rep.get("hostname"), equipo_id, json.dumps(rep), rep.get("reportado_en"), _ahora()))
            if not equipo_id:
                resumen["sin_asociar"] += 1
                continue
            resumen["asociados"] += 1
            equipo = dict(conn.execute("SELECT * FROM equipos WHERE id=?", (equipo_id,)).fetchone())

            for campo, clave_rep in CAMPOS.items():
                nuevo = str(rep.get(clave_rep) or "").strip()
                if not nuevo:
                    continue
                actual = (equipo.get(campo) or "").strip()
                motivo = None
                if not actual:
                    motivo = "La ficha tiene este dato vacio"
                elif campo in OBJETIVOS:
                    if _distinto(campo, actual, nuevo):
                        motivo = "No coincide con lo que tiene la ficha"
                elif anterior and _distinto(campo, anterior.get(clave_rep), nuevo) and _distinto(campo, actual, nuevo):
                    motivo = "La PC lo reporta distinto a su reporte anterior"
                if motivo:
                    resumen["cambios_nuevos"] += _proponer(conn, equipo_id, campo, actual or None, nuevo, motivo, clave)
                else:
                    _limpiar_pendiente(conn, equipo_id, campo)

            macs = [m for m in (rep.get("macs") or []) if len(_norm_mac(m)) == 12]
            if macs and not (equipo.get("mac") or "").strip():
                resumen["cambios_nuevos"] += _proponer(conn, equipo_id, "mac", None, macs[0],
                                                       "La ficha tiene este dato vacio", clave)
        conn.commit()
    return resumen


def _filas(sql, params=()):
    with conexion() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


_SELECT_CAMBIOS = (
    "SELECT c.*, e.hostname AS equipo_hostname, e.ip AS equipo_ip, e.responsable AS equipo_responsable "
    "FROM cambios_inventario c LEFT JOIN equipos e ON e.id = c.equipo_id ")


def listar_cambios_pendientes():
    filas = _filas(_SELECT_CAMBIOS + "WHERE c.estado='pendiente' ORDER BY e.hostname, c.equipo_id, c.campo")
    for f in filas:
        f["etiqueta"] = ETIQUETAS.get(f["campo"], f["campo"])
    return filas


def listar_cambios_recientes(limite=30):
    filas = _filas(_SELECT_CAMBIOS + "WHERE c.estado!='pendiente' ORDER BY c.resuelto_en DESC LIMIT ?", (limite,))
    for f in filas:
        f["etiqueta"] = ETIQUETAS.get(f["campo"], f["campo"])
    return filas


def listar_agentes_sin_asociar():
    """PCs con agente que reportaron inventario pero no se pudieron asociar a
    ninguna ficha (el tecnico las ve para crearlas o corregir el dato)."""
    filas = _filas("SELECT clave, hostname, payload, reportado_en FROM agente_inventario WHERE equipo_id IS NULL ORDER BY hostname")
    for f in filas:
        try:
            rep = json.loads(f.pop("payload") or "{}")
        except ValueError:
            rep = {}
        f["serie"] = rep.get("serial_number") or ""
        f["ips"] = ", ".join(rep.get("ips") or [])
    return filas


def contar_cambios_pendientes():
    with conexion() as conn:
        return conn.execute("SELECT COUNT(*) FROM cambios_inventario WHERE estado='pendiente'").fetchone()[0]


def resolver_cambios(ids, aprobar):
    """Aprueba (aplica el valor a la ficha) o rechaza los cambios pendientes
    indicados. Devuelve cuantos se resolvieron."""
    resueltos = 0
    with conexion() as conn:
        filas = [dict(r) for r in conn.execute(
            "SELECT * FROM cambios_inventario WHERE estado='pendiente' AND id IN (%s)" % ",".join("?" * len(ids)),
            list(ids)).fetchall()] if ids else []
    for c in filas:
        estado = "rechazado"
        if aprobar:
            existe = _filas("SELECT id FROM equipos WHERE id=?", (c["equipo_id"],))
            if existe and c["campo"] in CAMPOS_APROBABLES:
                update_ficha(c["equipo_id"], {c["campo"]: c["valor_nuevo"]})
                estado = "aprobado"
            else:
                estado = "obsoleto"
        with conexion() as conn:
            conn.execute("UPDATE cambios_inventario SET estado=?, resuelto_en=? WHERE id=?",
                         (estado, _ahora(), c["id"]))
            conn.commit()
        resueltos += 1
    return resueltos


_ORDEN_DETALLE = ["numero_serie", "ram", "almacenamiento", "os", "os_version", "office", "antivirus",
                  "marca", "modelo", "cpu", "gpu", "placa_madre", "hostname"]


def listar_agentes_inventario():
    """Lo que reporta cada PC con agente asociada a una ficha, campo por campo y
    junto a lo que dice la ficha, para ver TODO lo que detecto el agente (no solo
    lo que difiere). estado: igual / falta (ficha vacia) / distinto (dato
    objetivo que no coincide) / texto (se escribe distinto, solo informativo) /
    sin_dato (la PC no lo reporto)."""
    resultado = []
    with conexion() as conn:
        agentes = [dict(r) for r in conn.execute(
            "SELECT clave, hostname, equipo_id, payload, reportado_en FROM agente_inventario "
            "WHERE equipo_id IS NOT NULL ORDER BY reportado_en DESC")]
        # Una PC renombrada deja dos claves (nombre viejo y nuevo): se muestra solo la mas reciente.
        vistos = set()
        agentes = [a for a in agentes if not (a["equipo_id"] in vistos or vistos.add(a["equipo_id"]))]
        agentes.sort(key=lambda a: (a["hostname"] or "").upper())
        for a in agentes:
            eq = conn.execute("SELECT * FROM equipos WHERE id=?", (a["equipo_id"],)).fetchone()
            if not eq:
                continue
            eq = dict(eq)
            try:
                rep = json.loads(a["payload"] or "{}")
            except ValueError:
                continue
            pend = {r["campo"] for r in conn.execute(
                "SELECT campo FROM cambios_inventario WHERE equipo_id=? AND estado='pendiente'", (a["equipo_id"],))}
            filas = []
            for campo in _ORDEN_DETALLE:
                nuevo = str(rep.get(CAMPOS[campo]) or "").strip()
                ficha = (eq.get(campo) or "").strip()
                if not nuevo:
                    estado = "sin_dato"
                elif not ficha:
                    estado = "falta"
                elif not _distinto(campo, ficha, nuevo):
                    estado = "igual"
                else:
                    estado = "distinto" if campo in OBJETIVOS else "texto"
                filas.append({"etiqueta": ETIQUETAS[campo], "ficha": ficha, "pc": nuevo,
                              "estado": estado, "pendiente": campo in pend})
            macs = [m for m in (rep.get("macs") or []) if m]
            ficha_mac = (eq.get("mac") or "").strip()
            if not macs:
                estado_mac = "sin_dato"
            elif not ficha_mac:
                estado_mac = "falta"
            else:
                estado_mac = "igual" if _norm_mac(ficha_mac) in {_norm_mac(m) for m in macs} else "texto"
            filas.append({"etiqueta": "MAC", "ficha": ficha_mac, "pc": ", ".join(macs),
                          "estado": estado_mac, "pendiente": "mac" in pend})
            resultado.append({
                "hostname": eq.get("hostname") or eq.get("ip"), "ip_ficha": eq.get("ip"),
                "reportado_en": rep.get("reportado_en") or a["reportado_en"],
                "agente_version": rep.get("agente_version"), "filas": filas,
                "pendientes": sum(1 for f in filas if f["pendiente"]),
            })
    return resultado
