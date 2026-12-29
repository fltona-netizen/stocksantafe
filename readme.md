# Bot de Stock - Depósito Santa Fe (GitHub Actions + JSON)

Versión simple 100% en **GitHub Actions** (corre cada 5 minutos, sin Railway ni Google Sheets por ahora). Cuando quieras pasar a Google Sheets o a respuesta instantánea 24/7, solo se cambia el guardado de `stock.json` por la API de Sheets.

## Archivos para subir al repo nuevo (privado)

1. `bot.py`

2. `stock.json` (los 24 productos; revisá `PN2` y `EP1` que venían vacíos en la foto y quedaron en `0`)

3. `movimientos.json`

4. `estado.json`

5. `requirements.txt`

6. `stock.yml` → **subilo dentro de `.github/workflows/stock.yml`**

## 1. Crear el bot en Telegram

1. Hablá con `@BotFather`, mandá `/newbot` y guardá el token (`TELEGRAM_TOKEN`).

2. En `@BotFather` → `/mybots` → elegí tu bot → **Bot Settings → Group Privacy → Turn off**.

3. Armá el grupo privado de Telegram con los celulares autorizados y agregá el bot.

## 2. Cargar Secrets en GitHub

En tu repositorio → **Settings → Secrets and variables → Actions → New repository secret**:

* `TELEGRAM_TOKEN` → token de `@BotFather`

* `GEMINI_API_KEY` → tu clave de Google AI Studio (para fotos y texto libre)

* `ALLOWED_CHAT_IDS` → primero dejalo vacío, mandá `/chatid` en tu grupo de Telegram, ejecutá el workflow manualmente desde la pestaña **Actions** y cargá el número que te devuelve (ej. `-1001234567890`).

## Comandos

* `/stock` → envía la tarjeta visual ejecutiva (`0` en rojo, `1–4` en amarillo, `> 4` en verde + resumen de alertas).

* `/pdf` → envía la planilla completa en PDF imprimible.

* `/bajo` → lista rápida de productos en `0` o `1–4`.

* `/venta PA18 2` / `/compra FB3 5` → suma o resta (si no ponés código exacto, lo interpreta Gemini).

* **Foto + pie de foto (`venta`, `compra` o `inventario`)** → guarda la vista previa en `estado.json` y espera `/ok` o `/cancelar` en la siguiente corrida.

> Nota: GitHub Actions permite programar `*/5 * * * *` (cada 5 minutos), pero en horarios de mucha carga puede demorar unos minutos extra.