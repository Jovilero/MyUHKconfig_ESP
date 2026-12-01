# Exportar la configuración del UHK

`export_uhk_config.py` lee la configuración **directamente del teclado**, la decodifica con el código de
serialización del propio UHK Agent y, si ha cambiado, la commitea y la sube.

```bash
python tools/export_uhk_config.py                # exporta, commitea y hace push
python tools/export_uhk_config.py --no-push      # exporta y commitea, sin push
python tools/export_uhk_config.py --dry-run      # no toca el repo: deja el JSON en la caché
python tools/export_uhk_config.py --close-agent  # cierra UHK Agent (petición normal) si está abierto
```

Solo **lee** del teclado: nunca escribe en él.

## Requisitos

- Python 3.10 o superior (3.12+ recomendado: extracción segura de `tar` en Linux) y `git`. El Node portable y
  el código de Agent los descarga el propio script.
- El teclado conectado, **preferiblemente directo a un puerto trasero, sin hubs**.
- **UHK Agent cerrado.** Con Agent abierto, su sondeo del teclado se mezcla con la lectura y devuelve datos
  corruptos (verificado: ocho lecturas seguidas dieron ocho resultados distintos; con Agent cerrado, cuatro
  idénticas). El script se niega a leer con Agent abierto salvo que uses `--close-agent`. Ese cierre es una
  petición normal (no forzada, para no interrumpir una escritura); si Agent está minimizado en la bandeja y no
  responde, ciérralo desde ahí o usa `--force-close` como último recurso.
- El árbol de git limpio (requisito de entrada: así el diff muestra solo la exportación).

## Qué hace, en orden

1. **Caché** fuera del repo (`%LOCALAPPDATA%\uhk-config-tools` en Windows, `~/.cache/uhk-config-tools` en Linux;
   se cambia con `UHK_TOOLS_CACHE`). La primera vez descarga Node 24 portable (integridad verificada por SHA256)
   y compila Agent (~1 min). Después tarda unos segundos y no necesita red para esto (`--update-node` busca un
   Node más reciente).
2. **Lecturas repetidas** hasta obtener 3 idénticas seguidas (`--reads`, mínimo 2). Si no se estabilizan en 10
   intentos, falla en lugar de guardar datos dudosos: suele indicar un enlace USB inestable.
3. **Decodificación** con `uhk-common` de Agent (`tools/decode_uhk_config.mjs`).
4. **Sincroniza con el remoto** (fast-forward; trabajas en más de una máquina), **commit** convencional en
   español y **push** a la rama actual. Si un push anterior falló, el siguiente intento sube los commits
   pendientes en vez de dar el trabajo por hecho.

## Seguridad

- **El repositorio es público.** Si aparece **cualquier texto nuevo** en la configuración respecto a lo ya
  publicado (texto de macros, comandos, nombres, descripciones...), el script lo muestra y **se detiene**
  (código de salida 3). Revísalo y repite con `--allow-new-text` si no contiene nada privado. Los cambios de
  versión de firmware/Agent no cuentan como texto nuevo.
- Las dependencias de Agent se instalan con `npm ci --ignore-scripts` y el tag de Agent se fija también por
  commit (`AGENT_TAG_COMMITS`). Aun así, `npm run build` ejecuta código de esas dependencias: la confianza
  descansa en el `package-lock.json` de ese commit. El SHA256 de Node garantiza **integridad**, no autenticidad.
- Al subir de versión de Agent: `--agent-tag vX.Y.Z` (la caché se reconstruye sola) y añade su commit a
  `AGENT_TAG_COMMITS`.
- Los commits llevan el `user.email` de tu git. En un repo público, usa el correo `noreply` de GitHub si no
  quieres publicar el tuyo.

## Tests

```bash
python -m pytest
```

Incluye repositorios git temporales con un remoto local: cubren el gate de privacidad, el árbol sucio, el
push fallido que se reintenta, el commit rechazado por un hook y la sincronización entre máquinas.
