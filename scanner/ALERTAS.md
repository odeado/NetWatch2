# Avisos al celular (ntfy) y correo

Cuando un equipo critico o un dispositivo de red (switch, router, firewall) lleva caido mas de
`umbral_offline_min` minutos, NetWatch manda un aviso. Cuando vuelve, manda otro.

1. Instala la app **ntfy** en el celular (Android / iPhone, gratis).
2. En la app: "+" -> suscribirse al topic que esta en `scanner/config.json` > `alertas.ntfy.topic`.
3. Prueba: `python webapp\alertas.py --probar` (debe sonar el celular).
4. Reinicia el monitor (Detener / Iniciar NetWatch).

El topic funciona como clave: no lo compartas (config.json no se sube a GitHub). Los avisos pasan por
el servidor publico ntfy.sh; si prefieres que no salgan nombres de equipos de tu red, usa un servidor
ntfy propio y cambia `alertas.ntfy.servidor`. Correo: completa `alertas.email` y pon `habilitado: true`.

Ajustes en `alertas`: `umbral_offline_min` (3), `avisar_recuperacion`, `incluir_dispositivos_red`
(avisa de cualquier switch/router aunque no este marcado critico) y `ignorar_caidas_mayores_horas` (24:
lo que ya llevaba un dia caido al activar esto no genera aviso).
