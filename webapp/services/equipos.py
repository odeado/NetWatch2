"""Win NetWatch RMM - Servicios de Equipos
==========================================
Logica de negocio para la ficha de un equipo, separada de las rutas de
Flask (app.py) -- Fase 2 del reorden. La idea es que la ruta quede
delgada: recibe el request, llama a una funcion de aca, y decide que
responder (redirect/render/fragmento ajax) segun el resultado. El acceso
a sqlite sigue viviendo solo en db/ (ver webapp/db/__init__.py); este
modulo no abre conexiones, solo llama a las funciones de db y valida/
arma los datos antes y despues.
"""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import json
import re
import uuid

import db
import firebase_sync

# Version actual del agente (agente_apagado/netwatch_agente.ps1, $AgenteVersion).
# Subirla aqui cuando se publique una nueva para que el panel marque las PCs desactualizadas.
AGENTE_VERSION_ACTUAL = "1.4.0"  # version minima "al dia": esa o una superior cuenta como agente nuevo


def _version_tupla(v):
    try:
        return tuple(int(x) for x in str(v or "").split("."))
    except ValueError:
        return ()

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
ALLOWED_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".bmp", ".avif"}


@dataclass
class ResultadoActualizarFicha:
    """Lo que la ruta ficha() en app.py necesita para decidir que responder
    tras guardar el formulario. Conserva separados los errores de IP y foto."""
    ip_error: str = None
    ip_conflicto_id: int = None
    ip_nueva: str = None
    foto_error: str = None


def guardar_foto_equipo(request):
    """Igual que guardar_foto_empleado (blueprints/admin.py) pero para la
    foto del equipo (PC): puede venir como archivo subido (foto_archivo) o
    URL pegada (foto_url). Devuelve (valor_foto, hubo_cambio)."""
    archivo = request.files.get("foto_archivo")
    if archivo and archivo.filename:
        ext = Path(archivo.filename).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXT:
            raise ValueError("foto_formato")
        # Algunos JPG llegan con extension .jfif. Se guardan como .jpg para
        # que Flask los sirva con el tipo image/jpeg en todos los equipos.
        if ext == ".jfif":
            ext = ".jpg"
        if not archivo.stream.read(1):
            raise ValueError("foto_vacia")
        archivo.stream.seek(0)
        nombre_archivo = f"equipo_{uuid.uuid4().hex}{ext}"
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        archivo.save(UPLOAD_DIR / nombre_archivo)
        return f"uploads/{nombre_archivo}", True

    url = request.form.get("foto_url", "").strip()
    if url:
        return url, True

    return None, False



def es_ip_dinamica(valor):
    """True si el usuario escribio la palabra "Dinamica" (sin importar
    mayusculas/tildes) en el campo IP / identificador."""
    limpio = (valor or "").strip().lower().replace("á", "a")
    return limpio == "dinamica"


def identificador_dinamico(equipo_id, hostname):
    """Identificador unico para un equipo sin IP fija: su hostname, o
    "dinamica-<id>" si no tiene hostname o ese nombre ya lo usa otro equipo.
    Mismo patron que usa el importador (hostname como identificador)."""
    base = (hostname or "").strip()
    if base:
        existente = db.get_equipo_by_ip(base)
        if not existente or existente == equipo_id:
            return base
    return f"dinamica-{equipo_id}"


def actualizar_ficha(equipo_id, request):
    """Aplica los cambios del formulario de ficha (webapp/templates/ficha.html
    y el panel lateral/acordeon que comparten el mismo formulario) a un
    equipo. Devuelve None si el equipo no existe (la ruta decide que hacer
    con eso), o un ResultadoActualizarFicha con el resultado de la
    validacion de IP."""
    equipo_actual = db.get_equipo(equipo_id)
    if not equipo_actual:
        return None

    fields = {k: (request.form.get(k, "").strip() or None) for k in db.FICHA_FIELDS}
    fields["critico"] = 1 if request.form.get("critico") == "on" else 0
    fields["gestionado"] = 1 if request.form.get("gestionado") == "on" else 0
    fields["ip_temporal"] = 1 if request.form.get("ip_temporal") == "on" else 0

    foto_error = None
    if request.form.get("eliminar_foto") == "1":
        fields["foto"] = None
    else:
        try:
            foto, hubo_cambio_foto = guardar_foto_equipo(request)
            if hubo_cambio_foto:
                fields["foto"] = foto
        except ValueError as exc:
            foto_error = str(exc)
        except OSError:
            foto_error = "foto_guardado"

    responsable_id_raw = request.form.get("responsable_id") or None
    responsable_id = int(responsable_id_raw) if responsable_id_raw else None
    if responsable_id:
        usuario = db.get_usuario(responsable_id)
        fields["responsable_id"] = responsable_id
        fields["responsable"] = usuario["nombre"] if usuario else None
        fields["correo_responsable"] = usuario["correo"] if usuario else None
    else:
        fields["responsable_id"] = None
        fields["responsable"] = None
        fields["correo_responsable"] = None

    dispositivo_id = request.form.get("dispositivo_id") or None
    fields["dispositivo_id"] = int(dispositivo_id) if dispositivo_id else None

    # La IP es la clave unica que usa el escaner para hacer match con cada
    # fila -- validamos que no quede vacia ni choque con otro equipo antes
    # de guardar (equipos.ip es NOT NULL UNIQUE en la base de datos).
    ip_error = None
    ip_conflicto_id = None
    nueva_ip = request.form.get("ip", "").strip()
    if es_ip_dinamica(nueva_ip):
        # Notebook sin IP fija: se escribe "Dinamica" en vez de una IP. Como
        # equipos.ip es UNIQUE, se le arma un identificador propio (su
        # hostname) para que haya tantos equipos dinamicos como se quiera.
        nueva_ip = identificador_dinamico(
            equipo_id, request.form.get("hostname") or equipo_actual["hostname"])
    if not nueva_ip:
        ip_error = "ip_requerida"
    elif nueva_ip != equipo_actual["ip"]:
        existente = db.get_equipo_by_ip(nueva_ip)
        if existente and existente != equipo_id:
            # Caso comun: un equipo cambio de IP de verdad (la vieja se
            # dio de baja) pero el escaneo ya creo un registro aparte para
            # la IP nueva apenas la vio en la red. Se ofrece "Fusionar" en
            # vez de solo bloquear el cambio (ver fusionar_equipo_ip en
            # app.py y db.fusionar_equipo_por_ip).
            ip_error = "ip_duplicada"
            ip_conflicto_id = existente
        else:
            fields["ip"] = nueva_ip

    db.update_ficha(equipo_id, fields)

    return ResultadoActualizarFicha(
        ip_error=ip_error, ip_conflicto_id=ip_conflicto_id,
        ip_nueva=nueva_ip if ip_error else None,
        foto_error=foto_error,
    )


# --- topologia: filtro de dispositivos por subred -------------------------
def _octetos_ipv4(ip):
    """Devuelve los primeros 3 octetos de una IPv4 valida (ej. ["172", "30",
    "102"]), o None si no lo es -- el campo "ip" de un equipo tambien se usa
    como identificador libre (hostname) cuando el escaneo no detecto una IP
    real, ver el hint en el formulario de la ficha."""
    partes = (ip or "").strip().split(".")
    if len(partes) != 4 or not all(p.isdigit() for p in partes):
        return None
    return partes[:3]


def dispositivos_de_subred(dispositivos, ip_equipo, dispositivo_actual_id=None):
    """Filtra la lista de dispositivos de red para el selector "Dispositivo
    de red" de Topologia en la ficha de un equipo, dejando solo los que
    estan en la misma subred /24 que la IP del equipo (todas las subredes
    de este proyecto son /24, ver scanner/config.json) -- asi el dropdown no
    mezcla switches de otras sucursales.

    Dos casos que a proposito NO se filtran, para no esconder opciones
    validas por datos incompletos:
    - Un dispositivo sin IP cargada no se puede clasificar en ninguna
      subred (hoy mas de la mitad de los dispositivos cargados no tienen
      IP) -- se deja en la lista igual.
    - Si la IP del equipo no es una IPv4 valida, no hay subred con la que
      comparar -- se devuelve la lista completa sin filtrar.
    Ademas, el dispositivo ya asignado a este equipo (dispositivo_actual_id)
    siempre se incluye aunque no calce, para no hacer desaparecer una
    asignacion existente al abrir la ficha."""
    octetos_equipo = _octetos_ipv4(ip_equipo)
    if octetos_equipo is None:
        return dispositivos
    return [
        d for d in dispositivos
        if d["id"] == dispositivo_actual_id
        or not d.get("ip")
        or _octetos_ipv4(d["ip"]) == octetos_equipo
    ]


# --- vista de Inventario de Equipos (Administracion) ---------------------
RESULTS_DIR = Path(__file__).resolve().parent.parent.parent / "scanner" / "results"
_IP_ORDEN_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def _ip_orden_key(equipo):
    """Ordena por IP real de menor a mayor (172.30.100.9 antes que
    172.30.100.80); los equipos sin IP real (manuales/importados sin IP fija,
    que usan el hostname como identificador) quedan al final, ordenados por
    hostname para que la lista no quede desordenada."""
    m = _IP_ORDEN_RE.match(equipo.get("ip") or "")
    if m:
        return (0, tuple(int(g) for g in m.groups()))
    return (1, (equipo.get("hostname") or equipo.get("ip") or "").lower())


def _row_with_ports_admin(row):
    row = dict(row)
    row["open_ports"] = json.loads(row["open_ports"] or "[]")
    return row


def armar_vista_admin_equipos(request):
    """Arma todos los datos que blueprints/admin.py:admin_equipos() necesita
    para renderizar Inventario de Equipos: la lista de equipos con sus
    campos calculados (tickets abiertos, ubicacion, agente de apagado), los
    catalogos para los selects/modales, y los resumenes de import/apagado
    que llegan por query string tras un redirect. Devuelve un dict listo
    para pasarle a render_template como **contexto -- no escribe nada en la
    base, solo lee y arma la vista."""
    # Inventario que reportan los agentes: se sincroniza (maximo cada 2 min) y
    # los cambios detectados quedan pendientes de aprobacion del tecnico.
    from services import inventario_agentes
    sync_inventario = inventario_agentes.sincronizar()
    equipos = [_row_with_ports_admin(e) for e in db.list_equipos()]
    ticket_counts = db.get_open_ticket_counts()
    # Tickets de soporte inline en el acordeon de cada equipo (Andres lo pidio
    # 2026-08-27, para no tener que abrir Ficha completa solo para crear un
    # ticket rapido). Una sola consulta para TODOS los tickets y se agrupan
    # aca en memoria -- evita N consultas (una por equipo) en un inventario
    # que puede tener cientos de filas; la cantidad total de tickets del
    # sistema es chica en comparacion, asi que esto sale barato.
    tickets_por_equipo = {}
    for t in db.list_all_tickets():
        tickets_por_equipo.setdefault(t["equipo_id"], []).append(t)
    # Agente de apagado/reinicio remoto (ver agente_apagado/): cada PC con el
    # agente instalado deja su propio heartbeat en Firebase por IP (ver
    # firebase_sync.leer_agentes_estado). Se matchea directo por IP del
    # equipo -- esto va por maquina, no por empleado (antes se puso por
    # error en Gestion de Empleados).
    agentes_estado = firebase_sync.leer_agentes_estado()
    for e in equipos:
        e["tickets_abiertos"] = ticket_counts.get(e["id"], 0)
        ubicacion_partes = [p for p in (e.get("sucursal"), e.get("ciudad")) if p]
        e["ubicacion"] = " / ".join(ubicacion_partes) if ubicacion_partes else None
        info = agentes_estado.get(e.get("ip"))
        e["agente_visto_en"] = info.get("visto_en") if info else None
        e["agente_version"] = (info.get("agente_version") or "") if info else ""
        # Wake-on-LAN visto desde Windows (agente >= 1.6.0); vacio si el agente es mas viejo.
        e["agente_wol"] = (info.get("wol") or "") if info else ""
        e["agente_wol_inicio"] = (info.get("wol_inicio_rapido") or "") if info else ""
        e["agente_wol_detalle"] = (info.get("wol_detalle") or "") if info else ""
    equipos.sort(key=_ip_orden_key)
    con_agente = [e for e in equipos if e.get("agente_visto_en")]
    agentes_resumen = {
        "con_agente": len(con_agente),
        "nuevos": sum(1 for e in con_agente if _version_tupla(e["agente_version"]) >= _version_tupla(AGENTE_VERSION_ACTUAL)),
    }
    agentes_resumen["antiguos"] = agentes_resumen["con_agente"] - agentes_resumen["nuevos"]

    scan_files = [f.name for f in db.list_scan_files(RESULTS_DIR)]
    usuarios = db.list_usuarios(solo_activos=True)
    dispositivos = db.list_dispositivos()

    # Para el modal "ver ficha del responsable" inline (sin salir de Inventario
    # de Equipos): trae TODOS los usuarios (no solo activos, para no fallar si
    # el responsable de un equipo quedo inactivo) con sus equipos asignados.
    usuarios_perfil = db.list_usuarios()
    # Una sola consulta agrupada para todos los usuarios en vez de una por
    # usuario (ver db.list_equipos_agrupados_por_responsable) -- antes eran
    # 80+ consultas separadas en cada carga de Inventario de Equipos.
    equipos_por_responsable = db.list_equipos_agrupados_por_responsable()
    for u in usuarios_perfil:
        u["equipos_asignados"] = equipos_por_responsable.get(u["id"], [])

    resumen_importacion = None
    if request.args.get("importado") == "1":
        resumen_importacion = {
            "creados": int(request.args.get("creados", 0)),
            "actualizados": int(request.args.get("actualizados", 0)),
            "sin_cambios": int(request.args.get("sin_cambios", 0)),
            "omitidos": int(request.args.get("omitidos", 0)),
            "total": int(request.args.get("total", 0)),
            "simulado": request.args.get("simulado") == "1",
            "sobrescrito": request.args.get("sobrescrito") == "1",
        }

    resumen_apagado = None
    if request.args.get("apagado") == "1":
        resumen_apagado = {
            "accion": request.args.get("ap_accion", "apagar"),
            "ok": int(request.args.get("ap_ok", 0)),
            "fuera": int(request.args.get("ap_fuera", 0)),
            "fallo": int(request.args.get("ap_fallo", 0)),
            "detalle": request.args.get("ap_detalle") or None,
            # Confirmacion real de ejecucion (no solo "quedo encolado"): ver
            # apagado_remoto.iniciar_encolado_async, fase "confirmando".
            "confirmados": int(request.args.get("ap_confirmados", 0)),
            "sin_confirmar": int(request.args.get("ap_sin_confirmar", 0)),
            # Solo viene poblado para "reiniciar" (fase "esperando_vuelta"):
            # cuantos ya avisaron de vuelta despues de bootear.
            "vueltos": int(request.args.get("ap_vueltos", 0)),
            "sin_volver": int(request.args.get("ap_sin_volver", 0)),
            # El agente recibio la orden pero shutdown.exe fallo (o la descarto).
            "con_error": int(request.args.get("ap_con_error", 0)),
            # IPs (ya acotadas por el JS) de los equipos que necesitan atencion.
            "ips_sin_confirmar": request.args.get("ap_ips_sin_confirmar") or None,
            "ips_sin_volver": request.args.get("ap_ips_sin_volver") or None,
            "ips_con_error": request.args.get("ap_ips_con_error") or None,
        }

    # Si venimos de un choque de IP al editar (ver ficha() en app.py), esto le
    # dice a la fila de ESE equipo especifico que muestre el boton "Fusionar"
    # y se abra sola -- el resto de las filas de la tabla no se tocan.
    error_equipo_id = request.args.get("equipo_id", type=int)
    ip_conflicto = None
    if request.args.get("error") == "ip_duplicada" and request.args.get("ip_conflicto_id"):
        ip_conflicto = db.get_equipo(int(request.args["ip_conflicto_id"]))

    return dict(
        equipos=equipos,
        agentes_resumen=agentes_resumen,
        agente_version_actual=AGENTE_VERSION_ACTUAL,
        scan_files=scan_files,
        usuarios=usuarios,
        usuarios_perfil=usuarios_perfil,
        dispositivos=dispositivos,
        error=request.args.get("error"),
        error_equipo_id=error_equipo_id,
        ip_conflicto=ip_conflicto,
        ip_nueva=request.args.get("ip_nueva"),
        tickets_por_equipo=tickets_por_equipo,
        resumen_importacion=resumen_importacion,
        cambios_inventario=db.listar_cambios_pendientes(),
        cambios_recientes=db.listar_cambios_recientes(),
        agentes_sin_asociar=db.listar_agentes_sin_asociar(),
        agentes_inventario=db.listar_agentes_inventario(),
        inventario_error=sync_inventario["error"],
        cambios_resueltos=request.args.get("cambios_ok", type=int),
        resumen_apagado=resumen_apagado,
        active_tab="equipos",
        hoy=datetime.now().strftime("%Y-%m-%d"),
        categorias_equipo=db.CATEGORIAS_EQUIPO,
    )
