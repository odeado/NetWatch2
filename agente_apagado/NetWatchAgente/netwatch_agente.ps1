# netwatch_agente.ps1
#
# Agente de apagado/reinicio remoto para Win NetWatch RMM.
#
# QUE HACE: corre como tarea programada en CADA PC (no en el servidor).
# Cada vez que se ejecuta, pregunta a Firebase si hay una orden de
# apagar/reiniciar pendiente para la(s) IP(s) de esta PC y, si la hay, la
# ejecuta localmente con "shutdown.exe" y borra la orden.
#
# POR QUE ASI Y NO COMO ANTES: el metodo viejo (net use + shutdown /m desde
# el servidor) requeria que el servidor se conectara HACIA cada PC por el
# puerto 445 (SMB) -- eso lo bloqueaba ESET Endpoint Security sin que Andres
# tuviera acceso a esa consola para hacer una excepcion (ver conversacion
# 2026-08-18). Este agente da vuelta la direccion: es la PC la que pregunta
# hacia afuera (HTTPS saliente, puerto 443), que casi ningun antivirus
# bloquea por defecto.
#
# COMO SE INSTALA: ver README_agente.md en esta misma carpeta -- resumen:
# Rendic/Rendic2 no tienen dominio/Active Directory, asi que se instala PC
# por PC (por RDP): se copia esta carpeta a la PC y se corre
# instalar_agente.bat como administrador, que crea una tarea programada
# que ejecuta este script cada 1 minuto, como SYSTEM, sin necesitar que
# nadie este logueado.
#
# REQUISITOS: Windows con PowerShell 2.0 o superior (viene con Windows 7 SP1
# en adelante) -- por eso este script usa [System.Net.WebClient] en vez de
# Invoke-RestMethod/Invoke-WebRequest (esos cmdlets no existen en PowerShell
# 2.0, que es lo que trae Windows 7 de fabrica).
#
# NOTA IMPORTANTE (compatibilidad JSON): ConvertFrom-Json/ConvertTo-Json
# TAMPOCO existen en PowerShell 2.0 (llegaron recien en PS 3.0 / WMF 3.0).
# Por eso este script NO los usa directamente: en su lugar define
# ConvertFrom-Json2 / ConvertTo-Json2 mas abajo, que hacen lo mismo usando
# System.Web.Extensions (JavaScriptSerializer), disponible desde .NET
# Framework 3.5, que ya viene instalado en Windows 7 SP1.

$CarpetaScript = Split-Path -Parent $MyInvocation.MyCommand.Path
$RutaConfig = Join-Path $CarpetaScript "agente_config.json"
$RutaLog = Join-Path $CarpetaScript "netwatch_agente.log"
$RutaCache = Join-Path $CarpetaScript "agente_token_cache.json"
$RutaUltimaOrden = Join-Path $CarpetaScript "agente_ultima_orden.txt"

# Version del agente -- se reporta en el heartbeat (agentes_estado/{ip}/agente_version)
# para que el servidor sepa que PCs tienen la version nueva. Subirla en cada cambio.
#   1.1.0 (2026-11-19): las ordenes CADUCAN (10 min), cada orden lleva id y se
#   anota el ultimo id ejecutado en agente_ultima_orden.txt (anti-bucle), se
#   revisa el codigo de salida de shutdown.exe, el resultado real se reporta en
#   agentes_estado/{ip}/ultima_orden, y el heartbeat suma arranque_en (hora de
#   arranque de Windows) + visto_en_srv (hora del servidor de Firebase).
#   1.1.1 (2026-11-19): shutdown.exe ahora lleva /f (forzar el cierre de los
#   programas abiertos al terminar la cuenta regresiva). Sin /f, un programa
#   con datos sin guardar bloqueaba el reinicio y la PC se quedaba con el
#   cartel "Estas a punto de cerrar la sesion" para siempre. La orden puede
#   traer forzar=false para no forzar.
#   1.2.0 (2026-12-02): el agente tambien reporta el INVENTARIO de la PC
#   (serie, RAM, disco, CPU, Windows, Office, antivirus, marca, modelo, MAC)
#   en inventario_agentes/{HOSTNAME}, una vez al dia y tras cada reinicio de
#   Windows. NetWatch compara contra la ficha y propone los cambios para que
#   el tecnico los apruebe; el agente no modifica la ficha.
#   1.3.0 (2026-12-03): nueva orden "renombrar": cambia el nombre de la PC
#   desde el panel (solo grupo de trabajo). Windows lo aplica al reiniciar; la
#   orden puede pedir el reinicio. El resultado vuelve en ultima_orden.
#   1.4.0 (2026-12-05): el inventario incluye la VERSION de Windows (Windows 7/8:
#   "SP1 64 bits"; Windows 10/11: 22H2, etc.) y se reenvia al subir de version.
#   1.5.0 (2026-12-14): nueva orden "encender" (Wake-on-LAN): esta PC manda el paquete
#   magico a su red para encender otras PCs apagadas; las MAC vienen en la orden.
#   1.6.0 (2026-12-17): el heartbeat informa si esta PC esta lista para Wake-on-LAN
#   desde Windows (wol, wol_inicio_rapido, wol_detalle); se recalcula cada 6 horas.
$AgenteVersion = "1.6.0"

function Escribir-Log {
    param([string]$Mensaje)
    $linea = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Mensaje"
    try {
        Add-Content -Path $RutaLog -Value $linea -ErrorAction SilentlyContinue
        # Autoborrado / rotacion: si el log pasa de 500 KB, recortar a las ultimas 1000 lineas
        if ((Test-Path $RutaLog) -and (Get-Item $RutaLog).Length -gt 512000) {
            $todas = [System.IO.File]::ReadAllLines($RutaLog)
            if ($todas.Length -gt 1500) {
                $inicio = $todas.Length - 1000
                $recorte = $todas[$inicio..($todas.Length - 1)]
                [System.IO.File]::WriteAllLines($RutaLog, $recorte)
            }
        }
    } catch {}
}

# TLS 1.2: el enum [Net.SecurityProtocolType]::Tls12 solo existe si esta PC
# tiene .NET Framework 4.5+ instalado. En PCs con solo .NET 3.5 (Windows 7
# "de fabrica") esta linea truena. Usamos el valor numerico (3072 = Tls12)
# para no depender del nombre del enum, pero OJO: esto NO alcanza si el
# .NET instalado en verdad no soporta TLS 1.2 a nivel de protocolo -- en
# ese caso hay que instalar .NET Framework 4.7.2+ en la PC (una vez, no
# rompe nada, corre en paralelo con el 3.5 que ya tiene).
try {
    [Net.ServicePointManager]::SecurityProtocol = 3072
} catch {
    Escribir-Log "ERROR: no se pudo activar TLS 1.2 ($($_.Exception.Message)). Esta PC necesita .NET Framework 4.7.2 o superior instalado (Firebase exige TLS 1.2). Instalalo y reinicia la PC."
    exit 1
}

# --- Capa de compatibilidad JSON para PowerShell 2.0 -----------------------
try {
    Add-Type -AssemblyName System.Web.Extensions -ErrorAction Stop
} catch {
    Escribir-Log "ERROR: no se pudo cargar System.Web.Extensions (JSON): $($_.Exception.Message)"
    exit 1
}
$script:JsSerializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
$script:JsSerializer.MaxJsonLength = 67108864

function ConvertFrom-Json2 {
    param([Parameter(ValueFromPipeline=$true)][string]$InputObject)
    process {
        # DeserializeObject devuelve Hashtable/ArrayList; los envolvemos en
        # PSObject para poder seguir usando $x.propiedad como en el resto
        # del script (igual que con ConvertFrom-Json nativo).
        $obj = $script:JsSerializer.DeserializeObject($InputObject)
        return (ConvertTo-PSObjectRecursivo $obj)
    }
}

function ConvertTo-PSObjectRecursivo {
    param($Valor)
    if ($Valor -is [System.Collections.IDictionary]) {
        $props = @{}
        foreach ($clave in $Valor.Keys) {
            $props[$clave] = ConvertTo-PSObjectRecursivo $Valor[$clave]
        }
        return New-Object PSObject -Property $props
    } elseif ($Valor -is [System.Collections.IEnumerable] -and -not ($Valor -is [string])) {
        $lista = @()
        foreach ($item in $Valor) { $lista += ,(ConvertTo-PSObjectRecursivo $item) }
        return ,$lista
    } else {
        return $Valor
    }
}

function ConvertTo-Json2 {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {
        return $script:JsSerializer.Serialize($InputObject)
    }
}
# ---------------------------------------------------------------------------

if (-not (Test-Path $RutaConfig)) {
    Escribir-Log "ERROR: no se encontro $RutaConfig -- copia agente_config.json.example y completa los datos."
    exit 1
}

try {
    $cfg = Get-Content $RutaConfig -Raw | ConvertFrom-Json2
} catch {
    Escribir-Log "ERROR: agente_config.json no es JSON valido: $($_.Exception.Message)"
    exit 1
}

foreach ($campo in @("databaseURL", "apiKey", "email", "password")) {
    if (-not $cfg.$campo) {
        Escribir-Log "ERROR: falta el campo '$campo' en agente_config.json"
        exit 1
    }
}
$databaseURL = $cfg.databaseURL.TrimEnd("/")

# Hora del servidor (cabecera HTTP "Date" de Firebase) vs reloj de esta PC.
# Hay PCs con el reloj mal (pila de la BIOS agotada, sin NTP) y la caducidad de
# las ordenes no puede depender de eso: se mide el desfase la primera vez que
# Firebase responde y se corrige con el.
$script:DesfaseServidor = $null

function Guardar-FechaServidor {
    param($Cliente)
    try {
        $texto = $Cliente.ResponseHeaders["Date"]
        if ($texto) {
            $fecha = [datetime]::Parse($texto, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AdjustToUniversal)
            $script:DesfaseServidor = $fecha - (Get-Date).ToUniversalTime()
        }
    } catch {}
}

function Obtener-AhoraUtc {
    $ahora = (Get-Date).ToUniversalTime()
    if ($script:DesfaseServidor -ne $null) { $ahora = $ahora + $script:DesfaseServidor }
    return $ahora
}

function Llamar-Http {
    param([string]$Url, [string]$Metodo, [string]$Cuerpo)
    $wc = New-Object System.Net.WebClient
    $wc.Headers["Content-Type"] = "application/json"
    try {
        if ($Metodo -eq "GET") {
            $resultadoHttp = $wc.DownloadString($Url)
        } else {
            if ($null -eq $Cuerpo) { $Cuerpo = "" }
            $resultadoHttp = $wc.UploadString($Url, $Metodo, $Cuerpo)
        }
        Guardar-FechaServidor $wc
        return $resultadoHttp
    } catch [System.Net.WebException] {
        # Firebase manda el detalle util (ej. "Permission denied") en el
        # CUERPO de la respuesta de error, que .NET no incluye en
        # $_.Exception.Message por defecto -- lo leemos aparte para que
        # quede en el log y sepamos exactamente que regla/permiso falla.
        $cuerpoError = $null
        try {
            $streamError = $_.Exception.Response.GetResponseStream()
            $lector = New-Object System.IO.StreamReader($streamError)
            $cuerpoError = $lector.ReadToEnd()
            $lector.Close()
        } catch {}
        if ($cuerpoError) {
            throw "$($_.Exception.Message) -- respuesta de Firebase: $cuerpoError"
        } else {
            throw
        }
    } finally {
        $wc.Dispose()
    }
}

# --- 1. Conseguir un idToken valido, gastando la cuota de Firebase lo menos
# posible. ---
# OJO -- bug real encontrado el 2026-08-25 en 172.30.100.64: esta version
# hacia signInWithPassword (verificar la contrasena) EN CADA CORRIDA, y la
# tarea programada corre cada 1 minuto. Con esa sola PC ya se agoto la
# cuota de "verifyPassword" de Firebase a los pocos dias (log real: "ERROR
# al autenticar contra Firebase ... QUOTA_EXCEEDED : Exceeded quota for
# verifying passwords") -- con mas PCs instaladas esto iba a dejar a TODOS
# los agentes sin poder autenticarse, no solo a uno. Arreglo (mismo patron
# que usan los SDK oficiales de Firebase): loguearse con password UNA sola
# vez, guardar idToken + refreshToken en un archivo local
# (agente_token_cache.json, junto al script), y en las corridas siguientes
# reusar el idToken mientras no haya vencido, o renovarlo con el
# refresh_token (endpoint distinto, con cuota mucho mas generosa, pensado
# justo para esto) -- solo se vuelve a pedir password si no hay cache o el
# refresh token dejo de servir.
function Guardar-Cache {
    param([string]$IdToken, [string]$RefreshToken, [int]$ExpiraEnSeg)
    $vence = (Get-Date).ToUniversalTime().AddSeconds($ExpiraEnSeg - 300)  # 5 min de margen
    $datos = (@{ idToken = $IdToken; refreshToken = $RefreshToken; vence = $vence.ToString("o") } | ConvertTo-Json2)
    try { Set-Content -Path $RutaCache -Value $datos -ErrorAction SilentlyContinue } catch {}
}

function Refrescar-Token {
    param([string]$RefreshTokenActual)
    $urlRefresh = "https://securetoken.googleapis.com/v1/token?key=$($cfg.apiKey)"
    $cuerpo = "grant_type=refresh_token&refresh_token=$RefreshTokenActual"
    $wc = New-Object System.Net.WebClient
    $wc.Headers["Content-Type"] = "application/x-www-form-urlencoded"
    try {
        $resp = ($wc.UploadString($urlRefresh, "POST", $cuerpo)) | ConvertFrom-Json2
        return @{ idToken = $resp.id_token; refreshToken = $resp.refresh_token; expiraEnSeg = [int]$resp.expires_in }
    } finally {
        $wc.Dispose()
    }
}

function Login-ConPassword {
    $urlLogin = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=$($cfg.apiKey)"
    $cuerpoLogin = (@{ email = $cfg.email; password = $cfg.password; returnSecureToken = $true } | ConvertTo-Json2)
    $resp = (Llamar-Http -Url $urlLogin -Metodo "POST" -Cuerpo $cuerpoLogin) | ConvertFrom-Json2
    if (-not $resp.idToken) { throw "respuesta sin idToken" }
    return @{ idToken = $resp.idToken; refreshToken = $resp.refreshToken; expiraEnSeg = [int]$resp.expiresIn }
}

$idToken = $null
$cacheValido = $false
$cache = $null
if (Test-Path $RutaCache) {
    try {
        $cache = Get-Content $RutaCache -Raw | ConvertFrom-Json2
        if ($cache.vence) {
            $venceFecha = [datetime]::Parse($cache.vence, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::RoundtripKind)
            if ((Get-Date).ToUniversalTime() -lt $venceFecha) {
                $idToken = $cache.idToken
                $cacheValido = $true
            }
        }
    } catch {
        $cache = $null
    }
}

if (-not $cacheValido) {
    $resultado = $null
    if ($cache -and $cache.refreshToken) {
        try {
            $resultado = Refrescar-Token -RefreshTokenActual $cache.refreshToken
        } catch {
            Escribir-Log "AVISO: fallo el refresh de token ($($_.Exception.Message)), se reautentica con password."
        }
    }
    if (-not $resultado) {
        try {
            $resultado = Login-ConPassword
        } catch {
            Escribir-Log "ERROR al autenticar contra Firebase: $($_.Exception.Message)"
            exit 1
        }
    }
    $idToken = $resultado.idToken
    Guardar-Cache -IdToken $resultado.idToken -RefreshToken $resultado.refreshToken -ExpiraEnSeg $resultado.expiraEnSeg
}

if (-not $idToken) {
    Escribir-Log "ERROR: no se pudo obtener un idToken por ningun metodo."
    exit 1
}

# --- 2. IPs locales (se prueban todas las que tenga esta PC, por si tiene
# mas de una tarjeta de red -- WMI en vez de Get-NetIPAddress porque este
# ultimo no existe en PowerShell 2.0/Windows 7). ---
$ipsLocales = @()
try {
    $adaptadores = Get-WmiObject Win32_NetworkAdapterConfiguration -Filter "IPEnabled = TRUE"
    foreach ($a in $adaptadores) {
        foreach ($ip in $a.IPAddress) {
            if ($ip -match '^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$') { $ipsLocales += $ip }
        }
    }
} catch {
    Escribir-Log "ERROR leyendo IPs locales: $($_.Exception.Message)"
    exit 1
}

if ($ipsLocales.Count -eq 0) {
    Escribir-Log "Sin IPs IPv4 locales detectadas -- nada que revisar esta vez."
    exit 0
}

# Deja en agentes_estado/{ip}/ultima_orden lo que paso con la ultima orden
# (ok / error / caducada / ignorada). PATCH, no PUT: asi no pisa el resto del
# heartbeat (y el heartbeat, tambien PATCH, no borra este resultado).
function Reportar-Resultado {
    param([string]$Ip, [string]$IdOrden, [string]$Accion, [string]$Resultado, [int]$Codigo, [string]$Detalle)
    $claveRes = $Ip -replace '\.', '_'
    $urlRes = "$databaseURL/agentes_estado/$claveRes.json?auth=$idToken"
    $cuerpoRes = (@{
        ip = $Ip
        ultima_orden = @{
            id = $IdOrden
            accion = $Accion
            resultado = $Resultado
            codigo = $Codigo
            detalle = $Detalle
            ejecutada_en = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
            ejecutada_en_srv = @{ ".sv" = "timestamp" }
        }
    } | ConvertTo-Json2)
    try {
        Llamar-Http -Url $urlRes -Metodo "PATCH" -Cuerpo $cuerpoRes | Out-Null
    } catch {
        Escribir-Log "ERROR reportando el resultado de la orden $IdOrden para $Ip : $($_.Exception.Message)"
    }
}

# --- 3. Por cada IP local, preguntar si hay una orden pendiente. ---
foreach ($ip in $ipsLocales) {
    $claveIp = $ip -replace '\.', '_'
    $urlComando = "$databaseURL/comandos_equipo/$claveIp.json?auth=$idToken"
    try {
        $crudo = Llamar-Http -Url $urlComando -Metodo "GET"
    } catch {
        Escribir-Log "ERROR consultando comando para $ip : $($_.Exception.Message)"
        continue
    }
    if (-not $crudo -or $crudo -eq "null") { continue }

    try {
        $orden = $crudo | ConvertFrom-Json2
    } catch {
        Escribir-Log "ERROR: orden para $ip no es JSON valido, se ignora: $crudo"
        continue
    }

    $accion = $orden.accion

    # Id de la orden: lo pone el servidor al encolar. Las ordenes viejas (sin id)
    # usan solicitado_en como identificador.
    $idOrden = $orden.id
    if (-not $idOrden) { $idOrden = "legacy-" + $orden.solicitado_en }
    $idOrden = [string]$idOrden

    # ANTI-BUCLE: el id de la ultima orden ejecutada queda en un archivo local.
    # Si el DELETE de abajo falla (corte de red justo despues de ejecutar) la
    # orden seguiria en Firebase y, tras el reinicio, se ejecutaria otra vez, y
    # otra, en bucle. Con el id anotado, una orden ya ejecutada solo se borra.
    $ultimaEjecutada = $null
    if (Test-Path $RutaUltimaOrden) {
        try { $ultimaEjecutada = (Get-Content $RutaUltimaOrden -ErrorAction Stop | Select-Object -First 1) } catch {}
    }
    if ($ultimaEjecutada -and ([string]$ultimaEjecutada).Trim() -eq $idOrden) {
        Escribir-Log "Orden $idOrden para $ip ya se ejecuto antes en esta PC -- se descarta y se borra (evita reinicio en bucle)."
        try { Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null } catch {}
        continue
    }

    # CADUCIDAD: una orden de reinicio que lleva horas en la cola (PC apagada
    # cuando se encolo) no debe ejecutarse apenas alguien prenda la PC. Se mide
    # contra la hora del servidor (ver Obtener-AhoraUtc), no contra el reloj de
    # esta PC. El servidor puede fijar su propio plazo con caduca_seg.
    $maxEdadSeg = 600
    if ($orden.caduca_seg) {
        try { $c = [int]$orden.caduca_seg; if ($c -ge 30 -and $c -le 3600) { $maxEdadSeg = $c } } catch {}
    }
    $edadSeg = $null
    if ($orden.solicitado_en) {
        try {
            $solicitadoUtc = [datetime]::Parse([string]$orden.solicitado_en, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AdjustToUniversal)
            $difEdad = (Obtener-AhoraUtc) - $solicitadoUtc
            $edadSeg = [int]$difEdad.TotalSeconds
        } catch {
            Escribir-Log "AVISO: no se pudo leer solicitado_en ('$($orden.solicitado_en)') de la orden $idOrden : $($_.Exception.Message)"
        }
    }
    if ($edadSeg -ne $null -and $edadSeg -gt $maxEdadSeg) {
        Escribir-Log "Orden $idOrden ($accion) para $ip CADUCADA: tiene $edadSeg s de antiguedad (maximo $maxEdadSeg s). No se ejecuta."
        Reportar-Resultado -Ip $ip -IdOrden $idOrden -Accion $accion -Resultado "caducada" -Codigo 0 -Detalle "orden con $edadSeg s de antiguedad (maximo $maxEdadSeg s)"
        try { Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null } catch {}
        continue
    }

    # Valores que vienen de Firebase: se acotan (aviso 10-900 s, mensaje <= 400
    # caracteres) para que una orden mal formada no pueda apagar sin aviso.
    $avisoSegundos = 60
    if ($orden.aviso_segundos) {
        try { $avisoSegundos = [int]$orden.aviso_segundos } catch { $avisoSegundos = 60 }
    }
    if ($avisoSegundos -lt 10) { $avisoSegundos = 10 }
    if ($avisoSegundos -gt 900) { $avisoSegundos = 900 }
    $mensaje = "Apagado programado desde NetWatch - Sistemas"
    if ($orden.mensaje) { $mensaje = [string]$orden.mensaje }
    if ($mensaje.Length -gt 400) { $mensaje = $mensaje.Substring(0, 400) }
    # Por defecto SIEMPRE se fuerza el cierre (ver nota de la version 1.1.1).
    $forzar = $true
    if ($orden.forzar -eq $false) { $forzar = $false }

    # --- Orden "renombrar" (agente v1.3.0): cambia el nombre de la PC (solo
    # grupo de trabajo; en dominio hace falta una cuenta del dominio y NO se
    # intenta). Windows aplica el nombre nuevo al REINICIAR; la orden puede
    # pedir el reinicio (reiniciar=true). ---
    if ($accion -eq "renombrar") {
        $nombreNuevo = ""
        if ($orden.nombre_nuevo) { $nombreNuevo = ([string]$orden.nombre_nuevo).Trim() }
        $reiniciarDespues = $false
        if ($orden.reiniciar -eq $true) { $reiniciarDespues = $true }
        $nombreActual = [string]$env:COMPUTERNAME

        try { Set-Content -Path $RutaUltimaOrden -Value $idOrden -ErrorAction Stop } catch {
            Escribir-Log "AVISO: no se pudo guardar $RutaUltimaOrden ($($_.Exception.Message)) -- sin proteccion anti-bucle para esta orden."
        }

        $resultadoOrden = "ok"
        $codigoSalida = 0
        $detalleOrden = ""

        $nombreValido = $true
        if ($nombreNuevo -notmatch '^[A-Za-z0-9-]{1,15}$') { $nombreValido = $false }
        if ($nombreNuevo -match '^[0-9]+$') { $nombreValido = $false }
        if ($nombreNuevo.StartsWith("-") -or $nombreNuevo.EndsWith("-")) { $nombreValido = $false }

        if (-not $nombreValido) {
            $resultadoOrden = "error"
            $codigoSalida = -2
            $detalleOrden = "nombre no valido: '$nombreNuevo' (1 a 15 letras, numeros o guiones)"
        } elseif ($nombreNuevo.ToUpper() -eq $nombreActual.ToUpper()) {
            $resultadoOrden = "ignorada"
            $detalleOrden = "la PC ya se llama $nombreActual"
        } else {
            try {
                $cs = Get-WmiObject Win32_ComputerSystem -ErrorAction Stop
                if ($cs.PartOfDomain) {
                    $resultadoOrden = "error"
                    $codigoSalida = -3
                    $detalleOrden = "la PC esta en un dominio; el agente solo renombra equipos en grupo de trabajo"
                } else {
                    $rr = $cs.Rename($nombreNuevo, $null, $null)
                    $codigoSalida = [int]$rr.ReturnValue
                    if ($codigoSalida -ne 0) {
                        $resultadoOrden = "error"
                        $detalleOrden = "Windows rechazo el cambio de nombre (codigo $codigoSalida)"
                    } else {
                        $detalleOrden = "renombrada de $nombreActual a $nombreNuevo"
                    }
                }
            } catch {
                $resultadoOrden = "error"
                $codigoSalida = -1
                $detalleOrden = $_.Exception.Message
            }
        }

        if ($resultadoOrden -eq "ok") {
            if ($reiniciarDespues) {
                try {
                    $shutdownExe = Join-Path $env:WINDIR "System32\shutdown.exe"
                    $argsRen = @("/r", "/t", [string]$avisoSegundos, "/c", $mensaje)
                    if ($forzar) { $argsRen += "/f" }
                    & $shutdownExe $argsRen
                    if ($LASTEXITCODE -ne 0) {
                        $detalleOrden = $detalleOrden + " (pero shutdown.exe devolvio el codigo ${LASTEXITCODE} - reiniciar la PC a mano)"
                    } else {
                        $detalleOrden = $detalleOrden + " (reiniciando en $avisoSegundos s)"
                    }
                } catch {
                    $detalleOrden = $detalleOrden + " (no se pudo reiniciar: $($_.Exception.Message))"
                }
            } else {
                $detalleOrden = $detalleOrden + " (se aplica al reiniciar la PC)"
            }
            Escribir-Log "Orden $idOrden renombrar OK para $ip : $detalleOrden"
        } else {
            Escribir-Log "Orden $idOrden renombrar: $resultadoOrden para $ip : $detalleOrden"
        }

        Reportar-Resultado -Ip $ip -IdOrden $idOrden -Accion "renombrar" -Resultado $resultadoOrden -Codigo $codigoSalida -Detalle $detalleOrden
        try { Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null } catch {
            Escribir-Log "ERROR borrando la orden ya ejecutada para $ip : $($_.Exception.Message)"
        }
        continue
    }

    # --- Orden "encender" (agente v1.5.0): Wake-on-LAN. Esta PC hace de REPETIDOR: manda
    # el paquete magico a la red local para encender otras PCs apagadas (la orden trae sus MAC).
    # Una PC apagada no puede recibir ordenes por Firebase, por eso lo manda una vecina. ---
    if ($accion -eq "encender") {
        try { Set-Content -Path $RutaUltimaOrden -Value $idOrden -ErrorAction Stop } catch {
            Escribir-Log "AVISO: no se pudo guardar $RutaUltimaOrden ($($_.Exception.Message)) -- sin proteccion anti-bucle para esta orden."
        }
        $resultadoOrden = "ok"
        $codigoSalida = 0
        $detalleOrden = ""
        $listaMacs = @()
        if ($orden.macs) { $listaMacs = ([string]$orden.macs).Split(",") }

        # Broadcast de la subred de ESTA IP (ej. 172.30.100.255) a partir de la mascara.
        $bcast = "255.255.255.255"
        try {
            $adaps = Get-WmiObject Win32_NetworkAdapterConfiguration -Filter "IPEnabled = TRUE"
            foreach ($ad in $adaps) {
                for ($k = 0; $k -lt $ad.IPAddress.Count; $k++) {
                    if ($ad.IPAddress[$k] -eq $ip) {
                        $ipB = ([System.Net.IPAddress]::Parse($ip)).GetAddressBytes()
                        $mkB = ([System.Net.IPAddress]::Parse([string]$ad.IPSubnet[$k])).GetAddressBytes()
                        $bb = New-Object byte[] 4
                        for ($j = 0; $j -lt 4; $j++) { $bb[$j] = [byte]($ipB[$j] -bor (255 - $mkB[$j])) }
                        $bcast = ("{0}.{1}.{2}.{3}" -f $bb[0], $bb[1], $bb[2], $bb[3])
                    }
                }
            }
        } catch {}

        $enviados = 0
        $invalidas = 0
        $udp = $null
        try {
            $extremoLocal = New-Object System.Net.IPEndPoint -ArgumentList @([System.Net.IPAddress]::Parse($ip), 0)
            $udp = New-Object System.Net.Sockets.UdpClient -ArgumentList $extremoLocal
            $udp.EnableBroadcast = $true
            foreach ($m in $listaMacs) {
                $mm = ($m.Trim().ToUpper()) -replace '[^0-9A-F]', ''
                if ($mm.Length -ne 12) { $invalidas++; continue }
                $macBytes = New-Object byte[] 6
                for ($j = 0; $j -lt 6; $j++) { $macBytes[$j] = [Convert]::ToByte($mm.Substring($j * 2, 2), 16) }
                $paquete = New-Object byte[] 102
                for ($j = 0; $j -lt 6; $j++) { $paquete[$j] = 255 }
                for ($rep = 0; $rep -lt 16; $rep++) {
                    for ($j = 0; $j -lt 6; $j++) { $paquete[6 + ($rep * 6) + $j] = $macBytes[$j] }
                }
                foreach ($destino in @($bcast, "255.255.255.255")) {
                    foreach ($puerto in @(9, 7)) {
                        [void]$udp.Send($paquete, $paquete.Length, $destino, $puerto)
                    }
                }
                $enviados++
            }
        } catch {
            $resultadoOrden = "error"
            $codigoSalida = -1
            $detalleOrden = $_.Exception.Message
        }
        if ($udp -ne $null) { try { $udp.Close() } catch {} }

        if ($resultadoOrden -eq "ok") {
            if ($enviados -eq 0) {
                $resultadoOrden = "error"
                $codigoSalida = -2
                $detalleOrden = "la orden no traia ninguna MAC valida"
            } else {
                $detalleOrden = "paquete magico enviado a $enviados equipo(s) por broadcast $bcast"
                if ($invalidas -gt 0) { $detalleOrden = $detalleOrden + " ($invalidas MAC invalida(s) omitida(s))" }
            }
        }
        Escribir-Log "Orden $idOrden encender: $resultadoOrden - $detalleOrden"
        Reportar-Resultado -Ip $ip -IdOrden $idOrden -Accion "encender" -Resultado $resultadoOrden -Codigo $codigoSalida -Detalle $detalleOrden
        try { Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null } catch {
            Escribir-Log "ERROR borrando la orden ya ejecutada para $ip : $($_.Exception.Message)"
        }
        continue
    }

    $bandera = $null
    if ($accion -eq "apagar") { $bandera = "/s" }
    elseif ($accion -eq "reiniciar") { $bandera = "/r" }

    if (-not $bandera) {
        Escribir-Log "Orden $idOrden para $ip con accion desconocida ('$accion'), se ignora y se borra."
        Reportar-Resultado -Ip $ip -IdOrden $idOrden -Accion ([string]$accion) -Resultado "ignorada" -Codigo 0 -Detalle "accion desconocida"
        try { Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null } catch {}
        continue
    }

    Escribir-Log "Orden $idOrden encontrada para $ip : $accion en $avisoSegundos s (antiguedad $edadSeg s, forzar=$forzar). Ejecutando shutdown.exe..."

    # Anotar el id ANTES de ejecutar (ver ANTI-BUCLE arriba).
    try { Set-Content -Path $RutaUltimaOrden -Value $idOrden -ErrorAction Stop } catch {
        Escribir-Log "AVISO: no se pudo guardar $RutaUltimaOrden ($($_.Exception.Message)) -- sin proteccion anti-bucle para esta orden."
    }

    $resultadoOrden = "ok"
    $codigoSalida = 0
    $detalleOrden = ""
    try {
        # OJO -- 2026-08-25: en al menos una PC (172.30.100.64) el PATH del
        # sistema no incluye System32 (tambien fallaba "schtasks" a mano por
        # lo mismo), asi que invocar "shutdown.exe" por nombre corto fallaba
        # con "term not recognized" aunque el archivo si existe. Se llama por
        # ruta completa via $env:WINDIR para que funcione sin importar el
        # PATH de esa PC en particular.
        $shutdownExe = Join-Path $env:WINDIR "System32\shutdown.exe"
        $argsShutdown = @($bandera, "/t", [string]$avisoSegundos, "/c", $mensaje)
        if ($forzar) { $argsShutdown += "/f" }
        & $shutdownExe $argsShutdown
        # shutdown.exe NO lanza excepcion si falla (ej. 1190 = ya hay un apagado
        # programado, 5 = acceso denegado): solo deja el codigo de salida.
        $codigoSalida = $LASTEXITCODE
        if ($codigoSalida -ne 0) {
            $resultadoOrden = "error"
            $detalleOrden = "shutdown.exe devolvio el codigo $codigoSalida"
        }
    } catch {
        $resultadoOrden = "error"
        $codigoSalida = -1
        $detalleOrden = $_.Exception.Message
    }

    if ($resultadoOrden -eq "ok") {
        Escribir-Log "shutdown.exe ejecutado OK para $ip ($accion, orden $idOrden)."
    } else {
        Escribir-Log "ERROR ejecutando shutdown.exe para $ip (orden $idOrden): $detalleOrden"
    }

    # El resultado REAL queda en Firebase para que el panel no tenga que
    # adivinar por el simple hecho de que la orden desaparecio.
    Reportar-Resultado -Ip $ip -IdOrden $idOrden -Accion $accion -Resultado $resultadoOrden -Codigo $codigoSalida -Detalle $detalleOrden

    # Borrar la orden SIEMPRE despues de intentar ejecutarla -- si no, la
    # proxima vez que corra el agente (1 minuto despues) la va a volver a
    # ejecutar, y el usuario terminaria con un reinicio en loop cada minuto.
    try {
        Llamar-Http -Url $urlComando -Metodo "DELETE" -Cuerpo "" | Out-Null
    } catch {
        Escribir-Log "ERROR borrando la orden ya ejecutada para $ip : $($_.Exception.Message)"
    }
}

# --- 4. Heartbeat: avisa que este agente esta vivo y a que hora paso por
# ultima vez, por IP -- esto es lo que NetWatch usa para la columna "Agente"
# en Inventario de Equipos.
# OJO -- 2026-08-27: antes esto tenia "catch {}" vacio, o sea que si el PUT
# fallaba (permiso denegado, IP que ya no coincide con la registrada en
# NetWatch, red caida, etc.) quedaba en silencio total -- y si no fallaba,
# tampoco se logueaba nada. Resultado: un agente sano y corriendo cada
# minuto podia dejar el log VACIO para siempre, indistinguible de un agente
# que nunca corrio. Andres pidio poder confirmar "esta corriendo" mirando el
# log -- ahora cada corrida deja SIEMPRE una linea (OK o ERROR real) por
# cada IP local, sin importar si hubo o no una orden de apagado pendiente. ---

# Hora de arranque de Windows (UTC). El panel la usa para saber, sin adivinar,
# que un reinicio realmente ocurrio: cambia solo cuando la PC volvio a bootear.
$arranqueEn = $null
try {
    $sistemaOp = Get-WmiObject Win32_OperatingSystem
    $arranqueEn = $sistemaOp.ConvertToDateTime($sistemaOp.LastBootUpTime).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
} catch {
    Escribir-Log "AVISO: no se pudo leer la hora de arranque de Windows: $($_.Exception.Message)"
}

# --- Wake-on-LAN (agente v1.6.0): informa si ESTA PC esta lista, desde Windows, para
# encenderse por red. Lee la tarjeta de red de la IP local (WMI, PowerShell 2.0): si tiene
# marcado "Permitir que este dispositivo reactive el equipo" (MSPower_DeviceWakeEnable),
# si es Wi-Fi, y si el Inicio rapido de Windows esta activo (puede impedir el encendido
# desde apagado). La opcion "S5 Wake on LAN" de la BIOS NO se puede leer desde Windows.
# Valores de wol: listo | falta | wifi | sin_soporte | desconocido
function Obtener-EstadoWolDeIp {
    param([string]$IpLocal)
    $res = @{ wol = "desconocido"; inicio_rapido = "n/a"; detalle = "" }
    try {
        $cfgNic = $null
        foreach ($c in @(Get-WmiObject Win32_NetworkAdapterConfiguration -Filter "IPEnabled = TRUE")) {
            if ($c.IPAddress -and ($c.IPAddress -contains $IpLocal)) { $cfgNic = $c; break }
        }
        if (-not $cfgNic) { return $res }
        $nic = Get-WmiObject Win32_NetworkAdapter -Filter ("Index = " + $cfgNic.Index)
        $nombreNic = [string]$nic.Name
        $pnp = ([string]$nic.PNPDeviceID).ToUpper()
        $res["detalle"] = $nombreNic

        $hb = $null
        try { $hb = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power" -ErrorAction Stop).HiberbootEnabled } catch {}
        if ($hb -eq 1) { $res["inicio_rapido"] = "si" } elseif ($hb -eq 0) { $res["inicio_rapido"] = "no" }

        if ($nombreNic -match "Wireless|Wi-Fi|WiFi|WLAN|802\.11") { $res["wol"] = "wifi"; return $res }

        $habilitado = $null
        try {
            foreach ($w in @(Get-WmiObject -Namespace "root\wmi" -Class MSPower_DeviceWakeEnable -ErrorAction Stop)) {
                if (([string]$w.InstanceName).ToUpper().StartsWith($pnp)) { $habilitado = [bool]$w.Enable }
            }
        } catch {}
        $soloMagico = $null
        try {
            foreach ($w in @(Get-WmiObject -Namespace "root\wmi" -Class MSNdis_DeviceWakeOnMagicPacketOnly -ErrorAction Stop)) {
                if (([string]$w.InstanceName).ToUpper().StartsWith($pnp)) { $soloMagico = [bool]$w.EnableWakeOnMagicPacketOnly }
            }
        } catch {}

        if ($habilitado -eq $null) { $res["wol"] = "sin_soporte" }
        elseif ($habilitado) { $res["wol"] = "listo" }
        else { $res["wol"] = "falta" }
        $txtMagico = "?"
        if ($soloMagico -eq $true) { $txtMagico = "si" } elseif ($soloMagico -eq $false) { $txtMagico = "no" }
        $res["detalle"] = $nombreNic + " | solo paquete magico: " + $txtMagico
    } catch {
        Escribir-Log "AVISO: no se pudo leer el estado de Wake-on-LAN: $($_.Exception.Message)"
    }
    return $res
}

# Se recalcula como maximo cada 6 horas (o al cambiar de version) y se guarda en
# agente_wol.txt para no consultar WMI en cada corrida del minuto.
function Obtener-EstadoWol {
    $rutaWol = Join-Path $CarpetaScript "agente_wol.txt"
    try {
        if (Test-Path $rutaWol) {
            $partes = (Get-Content $rutaWol -ErrorAction Stop | Select-Object -First 1).Split("|")
            if ($partes.Count -ge 5 -and $partes[1] -eq $AgenteVersion) {
                $hace = (Get-Date).ToUniversalTime() - [DateTime]::ParseExact($partes[0], "yyyy-MM-ddTHH:mm:ssZ", [System.Globalization.CultureInfo]::InvariantCulture).ToUniversalTime()
                if ($hace.TotalHours -lt 6) {
                    return @{ wol = $partes[2]; inicio_rapido = $partes[3]; detalle = $partes[4] }
                }
            }
        }
    } catch {}
    $res = @{ wol = "desconocido"; inicio_rapido = "n/a"; detalle = "" }
    foreach ($ipLoc in $ipsLocales) {
        $res = Obtener-EstadoWolDeIp -IpLocal $ipLoc
        if ($res["wol"] -ne "desconocido") { break }
    }
    try {
        $linea = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ") + "|" + $AgenteVersion + "|" + $res["wol"] + "|" + $res["inicio_rapido"] + "|" + ($res["detalle"] -replace '\|', '/')
        Set-Content -Path $rutaWol -Value $linea -ErrorAction Stop
    } catch {}
    Escribir-Log ("Wake-on-LAN de Windows: " + $res["wol"] + " (inicio rapido: " + $res["inicio_rapido"] + ") " + $res["detalle"])
    return $res
}

$estadoWol = Obtener-EstadoWol

foreach ($ip in $ipsLocales) {
    $claveIp = $ip -replace '\.', '_'
    $urlEstado = "$databaseURL/agentes_estado/$claveIp.json?auth=$idToken"
    $estadoAgente = @{
        ip = $ip
        hostname = $env:COMPUTERNAME
        visto_en = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        visto_en_srv = @{ ".sv" = "timestamp" }
        agente_version = $AgenteVersion
    }
    if ($arranqueEn) { $estadoAgente["arranque_en"] = $arranqueEn }
    $estadoAgente["wol"] = $estadoWol["wol"]
    $estadoAgente["wol_inicio_rapido"] = $estadoWol["inicio_rapido"]
    $estadoAgente["wol_detalle"] = $estadoWol["detalle"]
    $cuerpoEstado = ($estadoAgente | ConvertTo-Json2)
    try {
        # PATCH (no PUT): conserva agentes_estado/{ip}/ultima_orden.
        Llamar-Http -Url $urlEstado -Metodo "PATCH" -Cuerpo $cuerpoEstado | Out-Null
        Escribir-Log "Heartbeat OK para $ip ($env:COMPUTERNAME, agente v$AgenteVersion)."
    } catch {
        Escribir-Log "ERROR enviando heartbeat para $ip : $($_.Exception.Message)"
    }
}

# --- 5. Inventario del equipo (agente v1.2.0) -------------------------------
# Lee el hardware/software real por WMI y lo deja en Firebase
# (inventario_agentes/{HOSTNAME}) para que NetWatch detecte cambios (serie, RAM,
# disco, Windows, Office, antivirus...) y se los muestre al tecnico para que
# los APRUEBE. El agente NUNCA modifica la ficha por su cuenta. Se envia una
# vez al dia y cada vez que Windows se reinicio desde el ultimo envio (un
# cambio de RAM/disco obliga a apagar la PC). La clave es el nombre de la PC y
# no su IP: un notebook de casa con IP dinamica sigue siendo el mismo equipo.
$ValoresBasuraInv = @("to be filled by o.e.m.", "system product name", "system manufacturer",
    "default string", "not applicable", "none", "o.e.m", "not specified", "unknown", "n/a", "")

function Limpiar-ValorInv($s) {
    if ($s -eq $null) { return "" }
    $t = $s.ToString().Trim()
    if ($ValoresBasuraInv -contains $t.ToLower()) { return "" }
    if ($t.Length -gt 150) { $t = $t.Substring(0, 150) }
    return $t
}

function Obtener-InventarioLocal {
    $inv = @{}
    $inv["hostname"] = $env:COMPUTERNAME

    $macs = @()
    try {
        $adap = Get-WmiObject Win32_NetworkAdapterConfiguration -Filter "IPEnabled = TRUE"
        foreach ($a in $adap) {
            if ($a.MACAddress) { $macs += $a.MACAddress.Replace("-", ":").ToUpper() }
        }
    } catch {}
    $inv["macs"] = $macs

    $osTxt = ""
    try {
        $oi = Get-WmiObject Win32_OperatingSystem
        $osTxt = Limpiar-ValorInv $oi.Caption
        if ($oi.OSArchitecture) { $osTxt = "$osTxt ($($oi.OSArchitecture))" }
    } catch {}
    $inv["os"] = $osTxt

    # Version de Windows (agente v1.4.0): Windows 7/8 -> "SP1 64 bits"; Windows 10/11 -> su
    # version (ej. 22H2). NetWatch la propone para el campo "Version" de la ficha.
    $osVersion = ""
    try {
        $oi2 = Get-WmiObject Win32_OperatingSystem
        $numVersion = [string]$oi2.Version
        if ($numVersion.StartsWith("10.")) {
            $cv = Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion" -ErrorAction Stop
            if ($cv.DisplayVersion) { $osVersion = [string]$cv.DisplayVersion }
            elseif ($cv.ReleaseId) { $osVersion = [string]$cv.ReleaseId }
        } else {
            $spMayor = 0
            try { $spMayor = [int]$oi2.ServicePackMajorVersion } catch {}
            if ($spMayor -gt 0) { $osVersion = "SP" + [string]$spMayor } else { $osVersion = "sin SP" }
            $arqOs = [string]$oi2.OSArchitecture
            if ($arqOs -like "64*") { $osVersion = $osVersion + " 64 bits" }
            elseif ($arqOs -like "32*") { $osVersion = $osVersion + " 32 bits" }
        }
    } catch {}
    $inv["os_version"] = (Limpiar-ValorInv $osVersion)

    $marca = ""; $modelo = ""; $amigable = ""
    try {
        $cs = Get-WmiObject Win32_ComputerSystem
        $marca = Limpiar-ValorInv $cs.Manufacturer
        $modelo = Limpiar-ValorInv $cs.Model
        if ($cs.SystemFamily) { $amigable = Limpiar-ValorInv $cs.SystemFamily }
        if (-not $amigable) {
            try { $amigable = Limpiar-ValorInv (Get-WmiObject Win32_ComputerSystemProduct).Version } catch {}
        }
    } catch {}
    if ($amigable -and $amigable -ne $modelo) { $modelo = "$modelo ($amigable)" }
    $inv["brand"] = $marca
    $inv["model"] = $modelo

    $serie = ""
    try { $serie = Limpiar-ValorInv (Get-WmiObject Win32_Bios).SerialNumber } catch {}
    if (-not $serie) {
        try { $serie = Limpiar-ValorInv (Get-WmiObject Win32_SystemEnclosure).SerialNumber } catch {}
    }
    $inv["serial_number"] = $serie

    $cpu = ""
    try { $cpu = Limpiar-ValorInv (Get-WmiObject Win32_Processor | Select-Object -First 1).Name } catch {}
    $inv["cpu"] = $cpu

    $ram = ""
    try {
        $gb = [Math]::Round((Get-WmiObject Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
        $ram = "$gb GB"
    } catch {}
    $inv["ram"] = $ram

    $disco = ""
    try {
        $bytes = 0
        foreach ($d in (Get-WmiObject Win32_LogicalDisk | Where-Object { $_.DriveType -eq 3 })) { $bytes += $d.Size }
        $disco = "$([Math]::Round($bytes / 1GB)) GB"
    } catch {}
    $inv["storage"] = $disco

    $gpu = ""
    try { $gpu = Limpiar-ValorInv (Get-WmiObject Win32_VideoController | Select-Object -First 1).Name } catch {}
    $inv["gpu"] = $gpu

    $placa = ""
    try { $placa = Limpiar-ValorInv (Get-WmiObject Win32_BaseBoard).Product } catch {}
    $inv["motherboard"] = $placa

    $av = ""
    try {
        $p = Get-WmiObject -Namespace "root\SecurityCenter2" -Class "AntiVirusProduct" -ErrorAction SilentlyContinue
        if (-not $p) { $p = Get-WmiObject -Namespace "root\SecurityCenter" -Class "AntiVirusProduct" -ErrorAction SilentlyContinue }
        if ($p) { $av = Limpiar-ValorInv (($p | ForEach-Object { $_.displayName }) -join ", ") }
        else { $av = "Windows Defender" }
    } catch { $av = "Windows Defender" }
    $inv["antivirus"] = $av

    $office = ""
    try {
        $claves = @("HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*",
                    "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*")
        $apps = Get-ItemProperty $claves -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName -like "*Microsoft Office*" -or $_.DisplayName -like "*Microsoft 365*" -or
                           $_.DisplayName -like "*Office 365*" -or $_.DisplayName -like "*Office LTSC*" } |
            Select-Object -ExpandProperty DisplayName
        if ($apps) { $office = Limpiar-ValorInv ($apps | Sort-Object { $_.Length } -Descending | Select-Object -First 1) }
    } catch {}
    $inv["office"] = $office

    return $inv
}

$RutaInvEstado = Join-Path $CarpetaScript "agente_inventario_estado.txt"
$RutaInvIntento = Join-Path $CarpetaScript "agente_inventario_intento.txt"
$firmaActual = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd") + "|" + $arranqueEn + "|v" + $AgenteVersion
$firmaPrevia = ""
try { if (Test-Path $RutaInvEstado) { $firmaPrevia = ([System.IO.File]::ReadAllText($RutaInvEstado)).Trim() } } catch {}

# Si un intento fallo (ej. reglas de Firebase sin permiso), no se reintenta
# cada minuto: se espera 30 min para no gastar WMI/red de la PC en vano.
$esperarReintento = $false
try {
    if (Test-Path $RutaInvIntento) {
        if (((Get-Date) - (Get-Item $RutaInvIntento).LastWriteTime).TotalMinutes -lt 30) { $esperarReintento = $true }
    }
} catch {}

if (($firmaActual -ne $firmaPrevia) -and (-not $esperarReintento)) {
    try {
        [System.IO.File]::WriteAllText($RutaInvIntento, $firmaActual)
        $inv = Obtener-InventarioLocal
        $inv["ips"] = $ipsLocales
        $inv["reportado_en"] = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        $inv["reportado_en_srv"] = @{ ".sv" = "timestamp" }
        $inv["agente_version"] = $AgenteVersion
        $claveInv = ($env:COMPUTERNAME.ToUpper()) -replace '[^A-Z0-9_-]', '_'
        $urlInv = "$databaseURL/inventario_agentes/$claveInv.json?auth=$idToken"
        # PUT: reemplaza el inventario anterior de ESTA PC por el actual.
        Llamar-Http -Url $urlInv -Metodo "PUT" -Cuerpo ($inv | ConvertTo-Json2) | Out-Null
        [System.IO.File]::WriteAllText($RutaInvEstado, $firmaActual)
        Escribir-Log "Inventario enviado para $env:COMPUTERNAME (RAM $($inv['ram']), serie $($inv['serial_number']))."
    } catch {
        Escribir-Log "ERROR enviando inventario: $($_.Exception.Message)"
    }
}

exit 0