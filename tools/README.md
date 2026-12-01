# Exportar la configuración del UHK

`export_uhk_config.py` lee la configuración **directamente del teclado**, la decodifica con el código de
serialización del propio UHK Agent, y si ha cambiado respecto al último commit, la commitea y la sube.

```bash
python tools/export_uhk_config.py              # exporta, commitea y hace push
python tools/export_uhk_config.py --no-push    # exporta y commitea, sin push
python tools/export_uhk_config.py --dry-run    # no toca el repo: deja el JSON en la caché
python tools/export_uhk_config.py --close-agent  # cierra UHK Agent si está abierto
```

Solo **lee** del teclado: nunca escribe en él.

## Requisitos

- Python 3.10 o superior y `git` (el Node portable y el código de Agent los descarga el propio script).
- El teclado conectado, **preferiblemente directo a un puerto trasero, sin hubs**.
- **UHK Agent cerrado.** Si está abierto, su sondeo del teclado se mezcla con la lectura y devuelve datos
  corruptos (verificado: con Agent abierto, ocho lecturas seguidas dieron ocho resultados distintos; con
  Agent cerrado, cuatro idénticos). El script se niega a leer con Agent abierto, salvo `--close-agent`.
- El árbol de git limpio. Es el requisito de entrada de tu protocolo: así el diff muestra solo la exportación.

## Qué hace, en orden

1. **Caché** (fuera del repo: `%LOCALAPPDATA%\uhk-config-tools` en Windows, `~/.cache/uhk-config-tools` en
   Linux; se cambia con `UHK_TOOLS_CACHE`). La primera vez descarga Node 24 portable verificado por SHA256
   y compila Agent (~1 min). Las siguientes ejecuciones tardan unos segundos.
2. **Lecturas repetidas** hasta obtener 3 idénticas seguidas. Si no se estabilizan en 10 intentos, falla en
   lugar de guardar datos dudosos (síntoma de un enlace USB inestable).
3. **Decodificación** con `uhk-common` de Agent (`tools/decode_uhk_config.mjs`).
4. **Commit** convencional en español y **push** a la rama actual.

## Seguridad

- **El repositorio es público.** Si una macro escribe un texto que no estaba en el último commit, el script
  lo muestra y **se detiene** (código de salida 3). Revísalo y repite con `--allow-new-macro-text`.
- Las dependencias de Agent se instalan con `npm ci --ignore-scripts`: ningún paquete ejecuta código al
  instalarse. Node se verifica contra el `SHASUMS256.txt` oficial.
- Si cambias de versión de Agent, usa `--agent-tag vX.Y.Z` (la caché se reconstruye sola).

## Tests

```bash
python -m pytest
```
