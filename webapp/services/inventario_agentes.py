"""Sincroniza el inventario que reportan los agentes (Firebase
inventario_agentes) con la base local y deja los cambios detectados como
'pendientes' para que el tecnico los apruebe (ver db/inventario_agentes.py).
La lectura de Firebase se limita a una vez cada INTERVALO_MIN_SEG para no
consultarla en cada recarga de la pagina; 'forzar' salta ese limite (boton
"Revisar ahora")."""
import threading
import time

import db
import firebase_sync

INTERVALO_MIN_SEG = 120
_lock = threading.Lock()
_estado = {"ultimo": 0.0, "error": None, "resumen": None}


def sincronizar(forzar=False):
    """Devuelve {'error': str|None, 'resumen': dict|None}. Nunca lanza."""
    with _lock:
        if not forzar and time.monotonic() - _estado["ultimo"] < INTERVALO_MIN_SEG:
            return {"error": _estado["error"], "resumen": _estado["resumen"]}
        _estado["ultimo"] = time.monotonic()
        datos, error = firebase_sync.leer_inventario_agentes()
        resumen = None
        if not error and datos:
            try:
                resumen = db.procesar_reportes(datos)
            except Exception as exc:  # no debe romper la pagina de Administracion
                error = f"no se pudo procesar el inventario: {exc}"[:200]
        _estado["error"] = error
        _estado["resumen"] = resumen
        return {"error": error, "resumen": resumen}


INTERVALO_AUTO_SEG = 300
INTERVALO_REINICIOS_SEG = 120
_hilo = None


def iniciar_en_segundo_plano(intervalo=INTERVALO_AUTO_SEG):
    """Revisa Firebase cada 'intervalo' segundos sin que nadie abra la pagina,
    para que los cambios pendientes aparezcan solos (contador en la pestana
    Inventario de Equipos). Un solo hilo por proceso."""
    global _hilo
    if _hilo is not None and _hilo.is_alive():
        return False

    def _bucle():
        time.sleep(20)  # deja arrancar el servidor
        ultimo_inventario = 0.0
        while True:
            try:
                if time.monotonic() - ultimo_inventario >= intervalo:
                    ultimo_inventario = time.monotonic()
                    sincronizar(forzar=True)
            except Exception:
                pass
            try:  # reinicios: hora de arranque que reporta cada agente (ver db/reinicios.py)
                db.detectar_reinicios(firebase_sync.leer_agentes_estado())
            except Exception:
                pass
            time.sleep(INTERVALO_REINICIOS_SEG)

    _hilo = threading.Thread(target=_bucle, name="inventario-agentes", daemon=True)
    _hilo.start()
    return True
