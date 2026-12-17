"""Administracion -- quinto y ultimo modulo grande movido fuera de app.py
(ver blueprints/disponibilidad.py para el patron). En realidad son 4
sub-dominios que compartian el prefijo /admin en el app.py original:
inventario de equipos (import/eliminar masivo), gestion de empleados
(usuarios + import + sync con Firebase), parametros/catalogos
(departamentos/ciudades). Se dejan juntos en un solo archivo porque las
plantillas admin*.html ya comparten las mismas 4 pestanas (ver active_tab).

OJO al moverlo: los 20 endpoints pasan a llamarse "admin.<vista>" (ej.
admin.admin, admin.admin_equipos) -- se actualizaron todos los url_for()
correspondientes en las plantillas Y en las rutas de app.py que siguen
afuera del blueprint (ej. crear_equipo_manual() redirige a
"admin.admin_equipos" cuando falta la IP).
"""
import io
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

import apagado_remoto
import db
import firebase_sync
import wake_on_lan
from parsers import (
    _leer_xlsx, _parsear_empleados_html, _parsear_gestion_equipos,
    _parsear_gestion_usuarios, _parsear_inventario_html, parsear_inventario_archivo,
)
from services import equipos as equipos_service

bp = Blueprint("admin", __name__)

UPLOAD_DIR = Path(__file__).resolve().parent.parent / "static" / "uploads"
ALLOWED_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

@bp.route("/admin/equipos")
def admin_equipos():
    """Inventario de Equipos -- el armado de los datos (equipos + campos
    calculados + catalogos + resumenes de import/apagado) vive en
    services/equipos.py:armar_vista_admin_equipos(), esta ruta solo pide
    esos datos y los renderiza."""
    return render_template("admin_equipos.html", **equipos_service.armar_vista_admin_equipos(request))


@bp.route("/admin/equipos/estado_vivo")
def admin_equipos_estado_vivo():
    """Version liviana de admin_equipos(), solo con Estado Red + Agente por
    equipo (ver db.list_equipos_estado_vivo). La pagina la consulta sola
    cada pocos segundos para refrescar esas dos columnas SIN recargar toda
    la tabla -- Andres lo pidio (2026-08-24) despues de reiniciar un equipo
    y quedar "en duda" mirando la pantalla sin saber si ya habia vuelto,
    hasta que se le ocurrio refrescar la pagina a mano."""
    equipos = db.list_equipos_estado_vivo()
    agentes_estado = firebase_sync.leer_agentes_estado()
    resultado = {}
    for e in equipos:
        info = agentes_estado.get(e.get("ip"))
        resultado[e["id"]] = {
            "en_linea": bool(e["en_linea"]),
            "sin_datos": bool(e['sin_datos']),
            "origen": e["origen"],
            "agente_visto_en": info.get("visto_en") if info else None,
            "agente_version": (info.get("agente_version") or "") if info else "",
            "agente_wol": (info.get("wol") or "") if info else "",
            "agente_wol_inicio": (info.get("wol_inicio_rapido") or "") if info else "",
            "agente_wol_detalle": (info.get("wol_detalle") or "") if info else "",
        }
    return jsonify(resultado)


# --- Encender PCs (Wake-on-LAN via un agente repetidor, ver wake_on_lan.py) --
@bp.route("/admin/equipos/encender", methods=["POST"])
def encender_equipos():
    ids = [int(x) for x in request.form.getlist("equipo_ids") if str(x).isdigit()]
    if not ids:
        return jsonify({"ok": False, "error": "No se indico ningun equipo."}), 400
    return jsonify(dict(wake_on_lan.encender(ids, forzar=request.form.get("forzar") == "1"), ok=True))


@bp.route("/admin/equipos/encender/estado")
def encender_equipos_estado():
    """Resultado que dejo el repetidor (agentes_estado/{ip}/ultima_orden)."""
    repetidor = request.args.get("repetidor", "")
    orden = request.args.get("orden", "")
    info = firebase_sync.leer_agentes_estado().get(repetidor) or {}
    ultima = info.get("ultima_orden") or {}
    if not orden or ultima.get("id") != orden:
        return jsonify({"estado": "esperando"})
    return jsonify({"estado": ultima.get("resultado") or "error", "detalle": ultima.get("detalle") or ""})


# --- Cambiar el nombre de una PC desde el panel (agente >= 1.3.0) ----------
_NOMBRE_PC_RE = re.compile(r"^[A-Za-z0-9-]{1,15}$")
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_AGENTE_MIN_RENOMBRAR = (1, 3, 0)


def _version_tupla(v):
    try:
        return tuple(int(x) for x in str(v or "").split("."))
    except ValueError:
        return ()


def _nombre_pc_valido(nombre):
    return bool(_NOMBRE_PC_RE.match(nombre)) and not nombre.isdigit() \
        and not nombre.startswith("-") and not nombre.endswith("-")


@bp.route("/admin/equipos/<int:equipo_id>/renombrar", methods=["POST"])
def renombrar_equipo(equipo_id):
    """Encola la orden 'renombrar' para el agente de esa PC (va por Firebase,
    igual que apagar/reiniciar). El resultado se consulta en
    /admin/equipos/<id>/renombrar/estado."""
    equipo = db.get_equipo(equipo_id)
    if not equipo:
        return jsonify({"ok": False, "error": "El equipo no existe."}), 404
    ip = (equipo.get("ip") or "").strip()
    if not _IPV4_RE.match(ip):
        return jsonify({"ok": False, "error": "Este equipo no tiene una IP fija: las ordenes se envian por IP."}), 400
    nombre = (request.form.get("nombre_nuevo") or "").strip()
    if not _nombre_pc_valido(nombre):
        return jsonify({"ok": False, "error": "Nombre no valido: 1 a 15 letras, numeros o guiones (no solo numeros, ni empezar/terminar con guion)."}), 400
    if nombre.upper() == (equipo.get("hostname") or "").strip().upper():
        return jsonify({"ok": False, "error": "La PC ya se llama asi en la ficha."}), 400
    conn = db.get_connection()
    try:
        repetido = conn.execute(
            "SELECT id FROM equipos WHERE UPPER(hostname) = ? AND id != ?", (nombre.upper(), equipo_id)).fetchone()
    finally:
        conn.close()
    if repetido:
        return jsonify({"ok": False, "error": "Ya existe otra ficha con ese hostname."}), 400
    info = firebase_sync.leer_agentes_estado().get(ip)
    if not info or not info.get("visto_en"):
        return jsonify({"ok": False, "error": "Esta PC no tiene el agente instalado (nunca ha avisado)."}), 400
    if _version_tupla(info.get("agente_version")) < _AGENTE_MIN_RENOMBRAR:
        return jsonify({"ok": False, "error": "El agente de esta PC es anterior a la v1.3.0: copia el netwatch_agente.ps1 nuevo y reintenta."}), 400
    reiniciar = request.form.get("reiniciar") in ("1", "true", "on")
    aviso, _msg = apagado_remoto.leer_aviso_y_mensaje()
    orden_id = uuid.uuid4().hex[:12]
    mensaje = ("Sistemas cambio el nombre de este equipo y lo reiniciara para aplicarlo. "
               "Guarda tu trabajo: los programas abiertos se cerraran.")
    ok, detalle = firebase_sync.encolar_comando_equipo(
        ip, "renombrar", aviso, mensaje, orden_id=orden_id, caduca_seg=apagado_remoto.ORDEN_CADUCA_SEG,
        extra={"nombre_nuevo": nombre, "reiniciar": reiniciar})
    if not ok:
        return jsonify({"ok": False, "error": f"No se pudo encolar la orden: {detalle}"}), 502
    return jsonify({"ok": True, "orden_id": orden_id, "nombre": nombre, "reiniciar": reiniciar})


@bp.route("/admin/equipos/<int:equipo_id>/renombrar/estado")
def renombrar_equipo_estado(equipo_id):
    """Resultado real de la orden (lo que dejo el agente en
    agentes_estado/{ip}/ultima_orden). Si salio bien, actualiza el hostname
    de la ficha (una sola vez: es idempotente)."""
    equipo = db.get_equipo(equipo_id)
    orden_id = request.args.get("orden", "")
    nombre = (request.args.get("nombre") or "").strip()
    if not equipo or not orden_id or not _nombre_pc_valido(nombre):
        return jsonify({"estado": "error", "detalle": "Consulta invalida."}), 400
    info = firebase_sync.leer_agentes_estado().get(equipo.get("ip")) or {}
    ultima = info.get("ultima_orden") or {}
    if ultima.get("id") != orden_id:
        return jsonify({"estado": "esperando", "detalle": "Esperando que el agente recoja la orden (revisa cada minuto)."})
    resultado = ultima.get("resultado") or "error"
    if resultado == "ok" and (equipo.get("hostname") or "").upper() != nombre.upper():
        conn = db.get_connection()
        try:
            conn.execute("UPDATE equipos SET hostname = ? WHERE id = ?", (nombre, equipo_id))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"estado": resultado, "detalle": ultima.get("detalle") or ""})


@bp.route("/admin/equipos/cambios_inventario", methods=["POST"])
def resolver_cambios_inventario():
    """Aprobar o rechazar los cambios de inventario que detecto el agente de
    cada PC (ver db/inventario_agentes.py). 'ids' son los marcados; 'todos=1'
    aplica a todos los pendientes. Aprobar escribe el valor nuevo en la ficha."""
    aprobar = request.form.get("accion") == "aprobar"
    if request.form.get("todos") == "1":
        ids = [c["id"] for c in db.listar_cambios_pendientes()]
    else:
        ids = [int(i) for i in request.form.getlist("cambio_ids") if i.isdigit()]
    n = db.resolver_cambios(ids, aprobar) if ids else 0
    return redirect(url_for("admin.admin_equipos", cambios_ok=n) + "#cambios-inventario")


@bp.route("/admin/equipos/cambios_inventario/revisar", methods=["POST"])
def revisar_cambios_inventario():
    """Fuerza la lectura inmediata del inventario que reportan los agentes."""
    from services import inventario_agentes
    inventario_agentes.sincronizar(forzar=True)
    return redirect(url_for("admin.admin_equipos") + "#cambios-inventario")


@bp.route("/admin/equipos/eliminar_masivo", methods=["POST"])
def eliminar_equipos_masivo():
    """Borra de una sola vez los equipos que el usuario haya marcado con el
    checkbox en Inventario de Equipos (pensado para limpiar duplicados/basura
    que trajo una importacion masiva)."""
    ids = [int(i) for i in request.form.getlist("equipo_ids") if i.isdigit()]
    if ids:
        db.delete_equipos(ids)
    return redirect(url_for("admin.admin_equipos"))


@bp.route("/admin/equipos/apagar_masivo", methods=["POST"])
def apagar_equipos_masivo():
    """Arranca en segundo plano el apagado/reinicio encolado de los equipos
    marcados con el checkbox en Inventario de Equipos (no bloquea la
    request, para que el navegador pueda mostrar una barra de progreso
    haciendo poll a /admin/equipos/apagar_masivo/estado -- ver
    apagado_remoto.iniciar_encolado_async). Va por la cola de Firebase (ver
    apagado_remoto.encolar_comandos_equipos): el servidor deja la orden
    encolada, y el agente que corre como tarea programada en cada PC la
    recoge y la ejecuta -- nada se conecta hacia la PC, asi que no depende
    de que ESET (u otro antivirus centralizado que Andres no administra)
    deje pasar una conexion entrante. "Reiniciar" existe sobre todo para
    probar que el agente esta corriendo sin dejar un equipo apagado de
    verdad si algo sale mal -- el equipo vuelve solo."""
    accion = request.form.get("accion") if request.form.get("accion") in ("apagar", "reiniciar") else "apagar"
    ids = [int(i) for i in request.form.getlist("equipo_ids") if i.isdigit()]
    if not ids:
        return jsonify({"iniciado": False, "motivo": "sin_equipos"})
    equipos = [db.get_equipo(i) for i in ids]
    equipos = [e for e in equipos if e]
    aviso_segundos, mensaje = apagado_remoto.leer_aviso_y_mensaje()
    iniciado = apagado_remoto.iniciar_encolado_async(equipos, accion, aviso_segundos, mensaje)
    return jsonify({"iniciado": iniciado})


@bp.route("/admin/equipos/apagar_masivo/estado")
def apagar_equipos_masivo_estado():
    return jsonify(apagado_remoto.obtener_estado_encolado())


@bp.route("/admin/equipos/importar_inventario", methods=["POST"])
def importar_inventario():
    """Importa un inventario externo ya escrito a mano (ej. un Excel exportado
    de otro sistema, guardado como tabla HTML con extension .xls). Completa
    solo los campos vacios de los equipos que el scanner ya detecto por IP, y
    crea los que todavia no existian."""
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return redirect(url_for("admin.admin_equipos", error="archivo_requerido"))

    try:
        filas = parsear_inventario_archivo(archivo.filename, archivo.read())
    except ValueError as exc:
        return redirect(url_for(
            "admin.admin_equipos",
            error="archivo_pagina_web" if str(exc) == "pagina_web" else "archivo_invalido"))
    if not filas:
        return redirect(url_for("admin.admin_equipos", error="archivo_sin_filas"))

    sobrescribir = request.form.get("sobrescribir") == "on"
    simular = request.form.get("simular") == "on"
    if sobrescribir and not simular:
        # Respaldo de la base antes de pisar datos (por si hay que volver atras).
        import shutil
        destino = db.DB_PATH.with_name(f"netwatch_backup_antes_importar_{datetime.now():%Y%m%d_%H%M%S}.db")
        shutil.copy2(db.DB_PATH, destino)

    resumen = db.importar_inventario_masivo(filas, sobrescribir=sobrescribir, simular=simular)
    return redirect(url_for(
        "admin.admin_equipos", importado="1",
        simulado="1" if simular else "", sobrescrito="1" if sobrescribir else "",
        creados=resumen["creados"], actualizados=resumen["actualizados"],
        sin_cambios=resumen["sin_cambios"], omitidos=resumen["omitidos"], total=resumen["total"],
    ))


def _guardar_foto_empleado(request):
    """Procesa el campo de foto de perfil del formulario de empleado: puede
    venir como archivo subido (foto_archivo) o como URL pegada (foto_url).
    Devuelve (valor_foto_perfil, hubo_cambio). Si no vino nada nuevo,
    hubo_cambio=False para que el caller conserve la foto que ya tenia."""
    archivo = request.files.get("foto_archivo")
    if archivo and archivo.filename:
        ext = Path(archivo.filename).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXT:
            return None, False
        nombre_archivo = f"empleado_{uuid.uuid4().hex}{ext}"
        archivo.save(UPLOAD_DIR / nombre_archivo)
        return f"uploads/{nombre_archivo}", True

    url = request.form.get("foto_url", "").strip()
    if url:
        return url, True

    return None, False


@bp.route("/admin")
def admin():
    usuarios = db.list_usuarios()
    equipos_count = db.get_equipos_count_por_responsable()
    for u in usuarios:
        u["equipos_count"] = equipos_count.get(u["id"], 0)
        u["equipos_asignados"] = db.list_equipos_por_responsable(u["id"])
    departamentos = db.list_departamentos()
    ciudades = db.list_ciudades()
    equipos_basico = db.list_equipos_basico()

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

    resumen_importacion_gestion = None
    if request.args.get("importado_gestion") == "1":
        resumen_importacion_gestion = {
            "usuarios": {
                "creados": int(request.args.get("u_creados", 0)),
                "actualizados": int(request.args.get("u_actualizados", 0)),
            },
            "equipos": {
                "creados": int(request.args.get("e_creados", 0)),
                "actualizados": int(request.args.get("e_actualizados", 0)),
            },
        }

    resumen_firebase = None
    if request.args.get("sincronizado") == "1":
        resumen_firebase = {
            "usuarios": {
                "bajados_nuevos": int(request.args.get("fu_bajados", 0)),
                "actualizados": int(request.args.get("fu_actualizados", 0)),
                "subidos": int(request.args.get("fu_subidos", 0)),
            },
            "equipos": {
                "bajados_nuevos": int(request.args.get("fe_bajados", 0)),
                "actualizados": int(request.args.get("fe_actualizados", 0)),
                "subidos": int(request.args.get("fe_subidos", 0)),
            },
        }

    return render_template(
        "admin.html", usuarios=usuarios, departamentos=departamentos, ciudades=ciudades,
        equipos_basico=equipos_basico, perfil_abierto=request.args.get("perfil", type=int),
        active_tab="empleados", resumen_importacion=resumen_importacion,
        resumen_importacion_gestion=resumen_importacion_gestion,
        resumen_firebase=resumen_firebase,
        error=request.args.get("error"),
        hoy=datetime.now().strftime("%Y-%m-%d"),
    )


@bp.route("/admin/sincronizar_firebase", methods=["POST"])
def sincronizar_firebase():
    """Arranca la sincronizacion con Firebase en segundo plano (no bloquea
    la request) para que el navegador pueda mostrar una barra de progreso
    haciendo poll a /admin/sincronizar_firebase/estado."""
    iniciado = firebase_sync.iniciar_sincronizacion_async()
    return jsonify({"iniciado": iniciado})


@bp.route("/admin/sincronizar_firebase/estado")
def sincronizar_firebase_estado():
    return jsonify(firebase_sync.obtener_estado())


@bp.route("/admin/importar_gestion", methods=["POST"])
def importar_gestion():
    """Importa el archivo .xlsx real de otro sistema de gestion (hojas
    Usuarios/Equipos/Departamentos) -- distinto al resto de los importadores,
    que leen un .xls que en realidad es una tabla HTML."""
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return redirect(url_for("admin.admin", error="archivo_requerido"))

    try:
        hojas = _leer_xlsx(io.BytesIO(archivo.read()))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        return redirect(url_for("admin.admin", error="archivo_invalido"))

    usuarios_filas = _parsear_gestion_usuarios(hojas.get("Usuarios", []))
    equipos_filas = _parsear_gestion_equipos(hojas.get("Equipos", []))
    departamentos_hoja = hojas.get("Departamentos", [])

    if not usuarios_filas and not equipos_filas:
        return redirect(url_for("admin.admin", error="archivo_sin_filas"))

    if departamentos_hoja:
        encabezados = [(h or "").strip().lower() for h in departamentos_hoja[0]]
        if "nombre" in encabezados:
            idx_nombre = encabezados.index("nombre")
            for fila in departamentos_hoja[1:]:
                if idx_nombre < len(fila) and fila[idx_nombre]:
                    db.create_departamento(fila[idx_nombre].strip())

    resumen = db.importar_gestion_masiva(usuarios_filas, equipos_filas)
    return redirect(url_for(
        "admin.admin", importado_gestion="1",
        u_creados=resumen["usuarios"]["creados"], u_actualizados=resumen["usuarios"]["actualizados"],
        e_creados=resumen["equipos"]["creados"], e_actualizados=resumen["equipos"]["actualizados"],
    ))


@bp.route("/admin/importar_empleados", methods=["POST"])
def importar_empleados():
    """Importa el Directorio de Responsables desde un archivo externo ya
    escrito a mano (tabla HTML guardada como .xls). Matchea por nombre y solo
    completa los campos vacios -- no pisa datos ya cargados."""
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return redirect(url_for("admin.admin", error="archivo_requerido"))

    contenido = archivo.read().decode("utf-8", errors="replace")
    filas = _parsear_empleados_html(contenido)
    if not filas:
        return redirect(url_for("admin.admin", error="archivo_sin_filas"))

    resumen = db.importar_empleados_masivo(filas)
    return redirect(url_for(
        "admin.admin", importado="1",
        creados=resumen["creados"], actualizados=resumen["actualizados"],
        sin_cambios=resumen["sin_cambios"], omitidos=resumen["omitidos"], total=resumen["total"],
    ))


@bp.route("/admin/usuarios", methods=["POST"])
def crear_usuario():
    nombre = request.form.get("nombre", "").strip()
    if nombre:
        foto_perfil, _ = _guardar_foto_empleado(request)
        nuevo_id = db.create_usuario(
            nombre,
            request.form.get("correo", "").strip() or None,
            request.form.get("cargo", "").strip() or None,
            request.form.get("sucursal", "").strip() or None,
            request.form.get("telefono", "").strip() or None,
            foto_perfil=foto_perfil,
            departamento=request.form.get("departamento", "").strip() or None,
            ciudad=request.form.get("ciudad", "").strip() or None,
            lugar_trabajo=request.form.get("lugar_trabajo", "Presencial"),
            sistemas_autorizados=request.form.get("sistemas_autorizados", "").strip() or None,
            tipo_vpn=request.form.get("tipo_vpn", "").strip() or None,
            vpn_activa=request.form.get("vpn_activa") == "on",
            activo=request.form.get("activo") == "on",
        )
        # Si se eligio un equipo en el mismo modal, se vincula de una vez
        # (no hace falta abrir la ficha del empleado despues solo para eso).
        equipo_id = request.form.get("equipo_id")
        if equipo_id and equipo_id.isdigit():
            db.set_responsable_equipo(int(equipo_id), nuevo_id)
    return redirect(url_for("admin.admin"))


@bp.route("/admin/usuarios/<int:usuario_id>", methods=["POST"])
def editar_usuario(usuario_id):
    foto_perfil, hubo_cambio = _guardar_foto_empleado(request)
    db.update_usuario(
        usuario_id,
        request.form.get("nombre", "").strip(),
        request.form.get("correo", "").strip() or None,
        request.form.get("cargo", "").strip() or None,
        request.form.get("sucursal", "").strip() or None,
        request.form.get("telefono", "").strip() or None,
        foto_perfil=foto_perfil,
        departamento=request.form.get("departamento", "").strip() or None,
        ciudad=request.form.get("ciudad", "").strip() or None,
        lugar_trabajo=request.form.get("lugar_trabajo", "Presencial"),
        sistemas_autorizados=request.form.get("sistemas_autorizados", "").strip() or None,
        tipo_vpn=request.form.get("tipo_vpn", "").strip() or None,
        vpn_activa=request.form.get("vpn_activa") == "on",
        activo=request.form.get("activo") == "on",
        actualizar_foto=hubo_cambio,
    )
    return redirect(url_for("admin.admin"))


@bp.route("/admin/usuarios/<int:usuario_id>/estado", methods=["POST"])
def usuario_estado(usuario_id):
    activo = request.form.get("activo") == "1"
    db.update_usuario_estado(usuario_id, activo)
    return redirect(url_for("admin.admin"))


@bp.route("/admin/usuarios/<int:usuario_id>/eliminar", methods=["POST"])
def eliminar_usuario(usuario_id):
    db.delete_usuario(usuario_id)
    return redirect(url_for("admin.admin"))


@bp.route("/admin/usuarios/eliminar_masivo", methods=["POST"])
def eliminar_usuarios_masivo():
    """Borra de una sola vez los empleados marcados con el checkbox en
    Gestion de Empleados (pensado para limpiar nombres de equipos/
    dispositivos que quedaron cargados como si fueran personas)."""
    ids = [int(i) for i in request.form.getlist("usuario_ids") if i.isdigit()]
    if ids:
        db.delete_usuarios(ids)
    return redirect(url_for("admin.admin"))


@bp.route("/admin/usuarios/<int:usuario_id>/equipos/vincular", methods=["POST"])
def vincular_equipo_usuario(usuario_id):
    equipo_id = request.form.get("equipo_id")
    if equipo_id:
        db.set_responsable_equipo(int(equipo_id), usuario_id)
    return redirect(url_for("admin.admin", perfil=usuario_id))


@bp.route("/admin/usuarios/<int:usuario_id>/equipos/<int:equipo_id>/desvincular", methods=["POST"])
def desvincular_equipo_usuario(usuario_id, equipo_id):
    db.set_responsable_equipo(equipo_id, None)
    return redirect(url_for("admin.admin", perfil=usuario_id))


@bp.route("/admin/parametros")
def admin_parametros():
    return render_template(
        "admin_parametros.html", departamentos=db.list_departamentos(), ciudades=db.list_ciudades(),
        subredes=db.list_subredes(),
        active_tab="parametros",
    )


@bp.route("/admin/departamentos", methods=["POST"])
def crear_departamento():
    nombre = request.form.get("nombre", "").strip()
    if nombre:
        db.create_departamento(nombre)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/departamentos/<int:departamento_id>/eliminar", methods=["POST"])
def eliminar_departamento(departamento_id):
    db.delete_departamento(departamento_id)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/ciudades", methods=["POST"])
def crear_ciudad():
    nombre = request.form.get("nombre", "").strip()
    if nombre:
        db.create_ciudad(nombre)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/ciudades/<int:ciudad_id>/eliminar", methods=["POST"])
def eliminar_ciudad(ciudad_id):
    db.delete_ciudad(ciudad_id)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/subredes", methods=["POST"])
def crear_subred():
    cidr = request.form.get("cidr", "").strip()
    ciudad = request.form.get("ciudad", "").strip()
    if cidr and ciudad:
        db.create_subred(cidr, ciudad)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/subredes/<int:subred_id>", methods=["POST"])
def editar_subred(subred_id):
    cidr = request.form.get("cidr", "").strip()
    ciudad = request.form.get("ciudad", "").strip()
    if cidr and ciudad:
        db.update_subred(subred_id, cidr, ciudad)
    return redirect(url_for("admin.admin_parametros"))


@bp.route("/admin/subredes/<int:subred_id>/eliminar", methods=["POST"])
def eliminar_subred(subred_id):
    db.delete_subred(subred_id)
    return redirect(url_for("admin.admin_parametros"))
