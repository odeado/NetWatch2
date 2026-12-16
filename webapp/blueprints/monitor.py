"""Pantalla 'Inicio monitor': tres columnas (encendidas / apagadas / estado en
vivo) con todos los equipos, en el estilo del monitor de diarios. Es una
pagina nueva que convive con el inventario (/) mientras se decide cual queda.
Los datos salen del mismo /api/estado que ya usa el inventario."""
from flask import Blueprint, render_template

bp = Blueprint("monitor", __name__)


@bp.route("/monitor")
def monitor():
    return render_template("monitor.html")
