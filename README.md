<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wordmark-dark.svg">
    <img alt="Rastro" src="docs/assets/wordmark.svg" width="338">
  </picture>
</h1>

<p align="center">
  <a href="docs/CHANGELOG.md"><img alt="Versión" src="https://img.shields.io/github/v/release/jaimealekos/rastro?label=versi%C3%B3n"></a>
  <a href="LICENSE"><img alt="Licencia: MIT" src="https://img.shields.io/badge/licencia-MIT-green"></a>
  <img alt="Plataforma" src="https://img.shields.io/badge/plataforma-Linux%20%7C%20Windows%20%7C%20Docker-lightgrey">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776ab">
</p>

<p align="center"><strong><!-- SINOPSIS_PROGRAMA -->Vigilante de mercados digitales:<br />Amazon, PcComponentes, Discogs, Todocolección, Wallapop, eBay.es y otros<!-- /SINOPSIS_PROGRAMA --></strong></p>

<p align="center"><!-- DESARROLLO_PROGRAMA -->Monitorea el precio de un artículo, guarda su histórico y manda una alerta<br>si sube o baja de&nbsp;un&nbsp;umbral. También en subastas, antes&nbsp;del&nbsp;cierre.<br><br>Guarda búsquedas recurrentes y manda una alerta si&nbsp;hay&nbsp;novedades.<!-- /DESARROLLO_PROGRAMA --></p>

<p align="center"><a href="https://github.com/jaimealekos/rastro/releases/latest"><strong>Descargar Rastro</strong></a>: se arranca con Docker Compose o Python y se usa desde&nbsp;el&nbsp;navegador</p>

![Novedades: últimos anuncios de todas las búsquedas](docs/screenshots/01-novedades.png)

## Funciones

- **Precios.** Lee el precio de un artículo a partir de su enlace, cada 24 horas por defecto o cada las que se fijen en el artículo. Guarda cada lectura y dibuja el histórico, con mínimo, media y máximo.
- **Avisos de precio.** Avisa al bajar de un umbral, al subir de otro o ante cualquier cambio. El umbral avisa una vez y se rearma cuando el precio vuelve a cruzarlo.
- **Subastas.** Avisa antes de que termine la subasta de un artículo vigilado: 180 minutos por defecto.
- **Búsquedas.** Repite un texto en una tienda y avisa de los anuncios que no había visto. Las comillas buscan la frase exacta donde la tienda lo admite. Filtra por precio, palabras excluidas y categoría.
- **Resubidos y reaparecidos.** Marca el anuncio nuevo con el mismo título y precio que otro de los últimos 30 días, y el antiguo que vuelve a salir. Se pueden omitir.
- **Novedades.** Reúne los anuncios de todas las búsquedas y cuenta los que faltan por ver.
- **Notificaciones.** En la aplicación, por correo, Telegram, ntfy o webhook, con resumen diario o semanal y horario de no molestar.
- **Peticiones espaciadas.** Una a una, con 2 a 12 minutos entre dos a la misma tienda y sin actividad de 00:00 a 08:00. Si una tienda bloquea, espera horas antes de volver.

| Histórico de precio | Búsqueda guardada |
|---|---|
| ![Histórico de precio](docs/screenshots/02-historico.png) | ![Búsqueda guardada](docs/screenshots/03-busqueda.png) |
| **Ajustes por búsqueda** | **Vías de notificación** |
| ![Ajustes por búsqueda](docs/screenshots/04-busquedas.png) | ![Vías de notificación](docs/screenshots/05-notificaciones.png) |

## Tiendas

| Tienda | Precio | Búsquedas | Observaciones |
|---|---|---|---|
| Amazon.es | sí | no | enlace completo, con ASIN |
| PcComponentes, MediaMarkt, El Corte Inglés, Casa del Libro, Back Market | sí | no | |
| Discogs | sí | no | API oficial: token personal, en Ajustes |
| todocoleccion | sí | sí | el listado no da el vendedor |
| Wallapop | sí | sí | ubicación en la configuración; Madrid por defecto |
| eBay.es | sí | sí | API oficial: App ID y Cert ID, en Ajustes |
| Catawiki | sí | sí | el listado casi nunca trae el precio |
| IberLibro, Delcampe, MA-Shops, Milanuncios, Vinted | sí | sí | |

No admite enlaces cortos (`amzn.eu`, `amzn.to`, `a.co`) ni otras tiendas de Amazon. No inicia sesión en ninguna tienda ni resuelve captchas. Si una tienda cambia su página, su lectura falla hasta que se actualice el programa.

## Requisitos

- Docker con Compose, o Python 3.12 o posterior en Linux o Windows.
- `ssh`, solo para el túnel de salida. La imagen de Docker lo incluye.

## Uso

1. Descarga el código y entra en `app/`:

   ```bash
   git clone https://github.com/jaimealekos/rastro.git
   cd rastro/app
   ```

2. Arranca el programa. Con Docker Compose:

   ```bash
   docker compose up -d --build
   ```

   Con Python en Linux:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install .
   .venv/bin/rastro run
   ```

   Con Python en Windows:

   ```bat
   py -m venv .venv
   .venv\Scripts\pip install .
   .venv\Scripts\rastro run
   ```

3. Abre `http://localhost:8079` y crea el usuario. El primero que entra se queda con el portal: hazlo antes de dar acceso a nadie.
4. En **Precios**, pega el enlace de un artículo, pulsa **Añadir** y fija su umbral en la ficha.
5. En **Nueva búsqueda**, elige la tienda, escribe el texto y los filtros, y guarda. La primera pasada anota lo que ya hay, sin avisar; las siguientes avisan de lo nuevo.
6. En **Ajustes**, **Notificaciones**, enciende al menos una vía. Todas empiezan apagadas.

El portal escucha en todas las interfaces por el puerto 8079, sin HTTPS. No lo publiques en internet tal cual: usa una VPN o un proxy con HTTPS.

## Órdenes

| Orden | Efecto |
|---|---|
| `rastro run` | arranca el portal; `--host` y `--port` cambian la escucha |
| `rastro run --mock` | lecturas simuladas, sin red |
| `rastro --config config.toml run` | usa ese fichero de configuración |
| `rastro set-password <usuario>` | cambia la contraseña o crea el usuario |
| `rastro version` | muestra la versión |

En Docker: `docker compose exec -u rastro rastro rastro set-password <usuario>`.

## Configuración

Es opcional. [`config.example.toml`](app/config.example.toml) contiene todas las claves con su valor por defecto. El fichero se indica con `--config` o con la variable `RASTRO_CONFIG`; en Docker es `deploy/config.toml`.

| Clave | Por defecto | Efecto |
|---|---|---|
| `data_dir` | `data` | base de datos, claves y copias de las páginas de bloqueo |
| `default_refresh_hours` | `24` | horas entre lecturas al empezar; después manda Ajustes |
| `quiet_hours` | `00:00-08:00` | franja sin peticiones |
| `request_gap_seconds`, `request_jitter_seconds` | `120`, `600` | hueco entre dos peticiones a una tienda, fijo y al azar |
| `backoff_minutes` | `[240, 480, 720]` | espera tras cada bloqueo seguido |
| `search_max_pages` | `3` | páginas que lee una búsqueda en cada pasada |
| `auction_alert_lead_minutes` | `180` | antelación del aviso de fin de subasta |
| `wallapop_latitude`, `wallapop_longitude` | Madrid | ubicación de las búsquedas en Wallapop |
| `[proxies]` | vacío | salidas a internet adicionales |

### eBay

Las credenciales se piden en `developer.ebay.com`. eBay exige recibir avisos de cuentas borradas: publica por HTTPS solo la ruta `/ebay/account-deletion`, pon su dirección en `ebay_deletion_endpoint` y copia en eBay la dirección y el token que aparecen en Ajustes.

### Túnel SSH de salida

Reparte las peticiones entre la conexión propia y la de un servidor accesible por SSH. En **Ajustes**, **Túnel SSH**:

1. Copia la **Clave pública** en `~/.ssh/authorized_keys` del servidor.
2. Rellena servidor, puerto y usuario, marca **Usar el túnel** y guarda.
3. Comprueba la huella del servidor y acéptala.

Si el túnel cae, las peticiones salen por la conexión propia.

## Privacidad

Los datos se guardan en `data_dir`, en el equipo que ejecuta Rastro. Salen de él las lecturas y búsquedas, hacia cada tienda, y los avisos, hacia las vías encendidas: el servidor de correo, `api.telegram.org`, `ntfy.sh` o el servidor de ntfy indicado, y la dirección del webhook. El navegador carga las fotos desde los servidores de las tiendas. No hay telemetría. Las claves de las vías se guardan sin cifrar en `notificaciones.db`, legible solo por el usuario que ejecuta el programa.

## Pruebas

Desde `app/`, sin red:

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

Las pruebas que leen páginas reales de las tiendas se omiten: esas páginas no se publican.

## Licencia

[MIT](LICENSE). La letra Geist tiene licencia [SIL Open Font 1.1](app/src/rastro/web/static/OFL-Geist.txt). Las fotos de los anuncios de las capturas son de The Metropolitan Museum of Art, en dominio público (CC0); los anuncios son inventados.
