// Decodifica el binario de configuración del UHK a JSON usando el código de
// serialización del propio Agent (paquete uhk-common compilado).
//
// Uso: node decode_uhk_config.mjs <uhk-common/dist/index.js> <entrada.bin> <salida.json>
//
// Imprime en stdout una línea JSON con un resumen (versión, nombre, keymaps, macros).
import { readFileSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [commonDist, binPath, outPath] = process.argv.slice(2);
if (!commonDist || !binPath || !outPath) {
    console.error('Uso: node decode_uhk_config.mjs <uhk-common/dist/index.js> <entrada.bin> <salida.json>');
    process.exit(2);
}

const { UhkBuffer, UserConfiguration } = await import(pathToFileURL(commonDist).href);

const config = new UserConfiguration();
config.fromBinary(UhkBuffer.fromArray([...readFileSync(binPath)]));
const json = config.toJsonObject();

writeFileSync(outPath, JSON.stringify(json, null, 2) + '\n', 'utf8');

console.log(JSON.stringify({
    version: `${json.userConfigMajorVersion}.${json.userConfigMinorVersion}.${json.userConfigPatchVersion}`,
    deviceName: json.deviceName,
    keymaps: json.keymaps.length,
    macros: json.macros.length,
}));
