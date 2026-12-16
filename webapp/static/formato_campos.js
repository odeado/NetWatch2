// Autoformato de campos de equipo (MAC y N. de serie), compartido entre
// ficha.html, admin_equipos.html e index.html (panel lateral) -- pedido de
// Andres: en MAC quiere ver siempre "AA:BB:CC:DD:EE:FF" (mayuscula, dos
// puntos cada 2 digitos) sin tener que escribirlo asi el mismo, y el
// numero de serie siempre en mayuscula para no terminar con la misma serie
// cargada de dos formas distintas (ej. "abc123" vs "ABC123") entre equipos.
//
// La MAC se formatea EN VIVO mientras se escribe (evento "input"), cuidando
// la posicion del cursor para que escribir/pegar/borrar en medio del campo
// no lo mande al final. Se deja tambien en "blur" por si acaso. El N. de
// serie sigue formateandose al salir del campo.

function netwatchFormatearMac(input, evento) {
  const valor = input.value;
  const esHex = /[^0-9A-F]/g;
  const cursor = input.selectionStart == null ? valor.length : input.selectionStart;
  let hexAntesCursor = valor.slice(0, cursor).toUpperCase().replace(esHex, "").length;
  let hex = valor.toUpperCase().replace(esHex, "");

  // Borrar un ":" (Backspace/Delete justo al lado) no cambia los digitos, y
  // el reformateo lo volveria a poner -- el cursor quedaria atascado. En ese
  // caso se borra tambien el digito vecino, que es lo que el usuario espera.
  const previo = (input.dataset.macPrevio || "").replace(esHex, "");
  if (evento && hex === previo) {
    if (evento.inputType === "deleteContentBackward" && hexAntesCursor > 0) {
      hex = hex.slice(0, hexAntesCursor - 1) + hex.slice(hexAntesCursor);
      hexAntesCursor--;
    } else if (evento.inputType === "deleteContentForward" && hexAntesCursor < hex.length) {
      hex = hex.slice(0, hexAntesCursor) + hex.slice(hexAntesCursor + 1);
    }
  }

  hex = hex.slice(0, 12);
  if (hexAntesCursor > hex.length) hexAntesCursor = hex.length;
  const grupos = hex.match(/.{1,2}/g);
  const formateado = grupos ? grupos.join(":") : hex;
  input.value = formateado;
  input.dataset.macPrevio = formateado;

  if (document.activeElement === input && input.setSelectionRange) {
    const pos = hexAntesCursor === 0 ? 0 : hexAntesCursor + Math.floor((hexAntesCursor - 1) / 2);
    input.setSelectionRange(pos, pos);
  }
}

function netwatchFormatearSerie(input) {
  input.value = input.value.toUpperCase();
}

// Compartido por la ficha completa, el acordeon y el dock. El archivo viaja
// en FormData; la vista previa no significa que el servidor ya lo guardo.
function netwatchPrepararFotoEquipo(input, id) {
  const archivo = input.files && input.files[0];
  if (!archivo) return;
  const estado = document.getElementById('foto-equipo-estado-' + id);
  input.setCustomValidity('');
  if (!/\.(jpe?g|jfif|png|gif|webp|bmp|avif)$/i.test(archivo.name) || !archivo.size) {
    input.value = '';
    if (estado) {
      estado.textContent = 'No se seleccionó una imagen compatible. Usa JPG, PNG, GIF, WebP, BMP o AVIF.';
      estado.dataset.error = 'true';
    }
    return;
  }
  // Se actualiza antes de leer: guardar rapido despues de cambiar una foto
  // eliminada no debe mandar todavia eliminar_foto=1.
  document.getElementById('foto-equipo-eliminar-' + id).value = '0';
  const reader = new FileReader();
  reader.onload = function (ev) {
    const img = document.getElementById('foto-equipo-img-' + id);
    if (!img || input.files[0] !== archivo) return;
    img.src = ev.target.result;
    img.style.display = 'block';
    const placeholder = document.getElementById('foto-equipo-placeholder-' + id);
    if (placeholder) placeholder.style.display = 'none';
    if (estado) {
      estado.textContent = 'Imagen seleccionada. Pulsa Guardar cambios para conservarla.';
      estado.dataset.error = 'false';
    }
  };
  reader.onerror = function () {
    input.value = '';
    if (estado) {
      estado.textContent = 'No se pudo leer el archivo. Vuelve a seleccionarlo.';
      estado.dataset.error = 'true';
    }
  };
  reader.readAsDataURL(archivo);
}

function netwatchFotoEquipoError(img, id) {
  if (!img.getAttribute('src')) return;
  img.style.display = 'none';
  const placeholder = document.getElementById('foto-equipo-placeholder-' + id);
  if (placeholder) { placeholder.style.display = 'flex'; placeholder.textContent = 'Imagen no disponible'; }
  const estado = document.getElementById('foto-equipo-estado-' + id);
  if (estado) {
    estado.textContent = 'No se pudo cargar la imagen. Intenta cambiarla y guardar de nuevo.';
    estado.dataset.error = 'true';
  }
  const input = document.getElementById('foto-equipo-archivo-' + id);
  if (input && input.files.length) {
    input.value = '';
    if (estado) estado.textContent = 'El archivo no se pudo abrir como imagen. Selecciona otra imagen antes de guardar.';
  }
}


// Cambiar el nombre de una PC con el agente (v1.3.0): encola la orden y va
// consultando el resultado real que deja el agente. Al terminar bien, el
// campo Hostname del formulario se actualiza para que "Guardar cambios" no
// vuelva a escribir el nombre viejo.
async function netwatchRenombrarPc(btn) {
  const caja = btn.closest('.renombrar-pc');
  const estado = caja.querySelector('.renombrar-pc-estado');
  const nombre = caja.querySelector('.renombrar-pc-nombre').value.trim();
  const reiniciar = caja.querySelector('.renombrar-pc-reiniciar').checked;
  const id = caja.dataset.equipoId;
  const mostrar = function (txt, error) {
    estado.textContent = txt;
    estado.style.color = error ? '#f87171' : '';
  };
  if (!/^[A-Za-z0-9-]{1,15}$/.test(nombre) || /^[0-9]+$/.test(nombre) || /^-|-$/.test(nombre)) {
    mostrar('Nombre no valido: 1 a 15 letras, numeros o guiones (no solo numeros, ni empezar/terminar con guion).', true);
    return;
  }
  const aviso = reiniciar
    ? 'La PC se REINICIARA para aplicar el nombre ' + nombre + '. La persona que la usa perdera lo que no haya guardado. ¿Continuar?'
    : 'Se cambiara el nombre a ' + nombre + ' (Windows lo aplicara en el proximo reinicio). ¿Continuar?';
  if (!confirm(aviso)) return;
  btn.disabled = true;
  mostrar('Enviando la orden...', false);
  try {
    const datos = new FormData();
    datos.append('nombre_nuevo', nombre);
    datos.append('reiniciar', reiniciar ? '1' : '0');
    const r = await fetch('/admin/equipos/' + id + '/renombrar', { method: 'POST', body: datos });
    const j = await r.json();
    if (!j.ok) { mostrar(j.error || 'No se pudo enviar la orden.', true); btn.disabled = false; return; }
    mostrar('Orden enviada. Esperando al agente (revisa cada minuto)...', false);
    const limite = Date.now() + 3 * 60 * 1000;
    const consultar = async function () {
      try {
        const e = await (await fetch('/admin/equipos/' + id + '/renombrar/estado?orden=' + encodeURIComponent(j.orden_id) + '&nombre=' + encodeURIComponent(nombre))).json();
        if (e.estado === 'esperando') {
          if (Date.now() > limite) {
            mostrar('Sin respuesta del agente en 3 minutos (PC apagada o sin conexion). La orden caduca sola a los 10 minutos.', true);
            btn.disabled = false;
            return;
          }
          setTimeout(consultar, 4000);
          return;
        }
        btn.disabled = false;
        if (e.estado === 'ok') {
          mostrar('Listo: ' + e.detalle, false);
          const form = caja.closest('form');
          const campo = form && form.querySelector('input[name="hostname"]');
          if (campo) campo.value = nombre;
        } else {
          mostrar('No se pudo: ' + (e.detalle || e.estado), true);
        }
      } catch (err) {
        btn.disabled = false;
        mostrar('Error consultando el resultado: ' + err, true);
      }
    };
    setTimeout(consultar, 4000);
  } catch (err) {
    btn.disabled = false;
    mostrar('Error enviando la orden: ' + err, true);
  }
}


// Encender PCs apagadas (Wake-on-LAN): la orden va a una PC encendida de la misma
// red con el agente 1.5.0, que manda el paquete. Aqui se envia y se va mostrando
// lo que responde ese repetidor. mostrar(lineas, esError) pinta los mensajes.
async function netwatchEncenderEquipos(ids, mostrar, forzar) {
  const datos = new URLSearchParams();
  if (forzar) datos.append('forzar', '1');
  ids.forEach(function (id) { datos.append('equipo_ids', id); });
  let j;
  try {
    const r = await fetch('/admin/equipos/encender', { method: 'POST', body: datos });
    j = await r.json();
    if (!j.ok) { mostrar([j.error || 'No se pudo enviar la orden.'], true); return; }
  } catch (err) {
    mostrar(['Error enviando la orden: ' + err], true);
    return;
  }
  const respuestas = {};   // repetidor -> {estado, detalle}
  const armar = function (final) {
    return j.resultados.map(function (x) {
      if (x.estado !== 'enviado') return x.nombre + ': no se envio - ' + x.motivo + '.';
      const resp = respuestas[x.repetidor];
      if (!resp || resp.estado === 'esperando') {
        return x.nombre + (final ? ': el repetidor ' + x.repetidor + ' no respondio en 3 minutos (revisa que siga encendido).'
                                  : ': orden enviada al repetidor ' + x.repetidor + ', esperando que la recoja (hasta 1 minuto)...');
      }
      if (resp.estado === 'ok') return x.nombre + ': paquete enviado por ' + x.repetidor + '. Si esta configurada para Wake-on-LAN, enciende en 1 a 2 minutos y aparecera online.';
      return x.nombre + ': el repetidor ' + x.repetidor + ' reporto un error - ' + (resp.detalle || resp.estado) + '.';
    });
  };
  mostrar(armar(false), false);
  if (!j.ordenes.length) return;
  const limite = Date.now() + 3 * 60 * 1000;
  const consultar = async function () {
    let faltan = 0;
    for (const o of j.ordenes) {
      const previa = respuestas[o.repetidor];
      if (previa && previa.estado !== 'esperando') continue;
      try {
        const e = await (await fetch('/admin/equipos/encender/estado?repetidor=' + encodeURIComponent(o.repetidor) + '&orden=' + encodeURIComponent(o.orden_id))).json();
        respuestas[o.repetidor] = e;
        if (e.estado === 'esperando') faltan++;
      } catch (err) { faltan++; }
    }
    const termino = faltan === 0 || Date.now() > limite;
    mostrar(armar(termino && faltan > 0), false);
    if (!termino) setTimeout(consultar, 4000);
  };
  setTimeout(consultar, 4000);
}

function netwatchEncenderDesdeFicha(btn) {
  const caja = btn.closest('.encender-pc');
  const estado = caja.querySelector('.encender-pc-estado');
  if (!confirm('Se mandara la orden de encendido (Wake-on-LAN) a esta PC por medio de otra PC encendida de su misma red. ¿Continuar?')) return;
  btn.disabled = true;
  estado.textContent = 'Enviando la orden...';
  estado.style.color = '';
  netwatchEncenderEquipos([caja.dataset.equipoId], function (lineas, error) {
    estado.textContent = lineas.join(' ');
    estado.style.color = error ? '#f87171' : '';
    btn.disabled = false;
  }, true);
}
