# Registro de cambios

## 1.0.1 — 2026-12-27
Corrige cuándo se hacen las lecturas y cuánto se espera tras un bloqueo.

- Con intervalos de pocas horas, una lectura adelantada por el horario de silencio podía repetirse muchas veces seguidas justo antes de que empezara. Ahora se adelanta una y la siguiente espera a que el silencio termine.
- Con el cambio de hora, la siguiente lectura podía calcularse con hasta una hora de error.
- Si una tienda bloqueaba y pedía una espera desmesurada, Rastro daba un error y no la ponía en pausa. Ahora la espera se recorta y la pausa se aplica.
- Un segundo bloqueo de la misma tienda, por ejemplo al añadir un artículo durante una lectura automática, podía acortar la pausa en curso.
- Tras una pausa larga pedida por la tienda, Rastro olvidaba antes de tiempo los bloqueos anteriores y volvía a la espera más corta.

## 1.0.0 — 2026-12-27
Primera versión pública.

- Vigilancia de precios en 16 tiendas, con histórico y avisos por umbral o ante cualquier cambio.
- Búsquedas guardadas en 9 mercados, con filtros y detección de anuncios resubidos.
- Notificaciones en la aplicación y por correo, Telegram, ntfy y webhook.
- Túnel SSH de salida, opcional.
