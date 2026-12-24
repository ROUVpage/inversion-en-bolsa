# Recolector automático de indicadores

## 1. Configuración

La web y toda su API requieren inicio de sesión. Configura como variables privadas `WEB_AUTH_USERNAME`, `WEB_AUTH_PASSWORD` y `WEB_SESSION_SECRET` (aleatorio, de al menos 32 caracteres); no publiques estos valores ni los introduzcas en `.env.example`. Sin las tres variables el acceso responde 503. Usa una contraseña larga y única. Railway debe usar HTTPS y `WEB_COOKIE_SECURE=true` (por defecto); solo para pruebas locales mediante HTTP puede configurarse `WEB_COOKIE_SECURE=false`. La sesión dura ocho horas; cambiar la contraseña o el secreto invalida las sesiones. El límite de cinco intentos por cinco minutos es por proceso, no un sustituto de protección de acceso o rate limiting en el proveedor. En Railway, el `.env` local no se copia automáticamente.

Instala las dependencias con `pip install -r requirements.txt` y configura `FRED_API_KEY` en `.env`. El calendario Finnhub está desactivado por defecto; para solicitarlo, configura `FINNHUB_ECONOMIC_ENABLED=true` y `MACRO_API_KEY` con acceso al calendario económico. Mantén `ALPACA_PAPER=true` y `AUTO_TRADE_ENABLED=false`.

El estudio consulta automáticamente FRED; no requiere un JSON prellenado. Guarda en `fred_series` los últimos dos valores, su diferencia y las fechas de observación. En `indicators` convierte CPIAUCSL a variación mensual porcentual, PAYEMS a variación en miles, UNRATE a puntos porcentuales, CES0500000003 y RSAFS a variación mensual porcentual, GDPC1 a variación trimestral anualizada, BAMLH0A0HYM2 a puntos básicos e ICSA a miles. Las variaciones mensuales y trimestrales requieren periodos consecutivos. `DCOILWTICO` aporta el último cambio diario disponible del WTI, no un precio intradía. `indicator_observation_dates` identifica el periodo de cada dato; estas fechas no son fechas de publicación. `FEDFUNDS` es una media mensual efectiva, no la decisión actual del FOMC.

El calendario Finnhub aporta eventos estadounidenses de inflación, empleo y tipos en `consensus`, con el nombre, la unidad y `actual`/`consensus` de cada evento. Desactivado o ante un 403, `consensus` queda en `null` sin añadir un error a `sources_failed`; `consensus_status` indica `disabled` o `blocked_403`. Tras un 403 no se vuelve a consultar hasta el día siguiente ET, incluso entre subprocesos. Otros errores de consulta y la falta de clave con el calendario habilitado sí se notifican. Si no hay eventos de una categoría, solo esa categoría queda en `null`. Las horas sin zona horaria se señalan como no verificadas y no se usan para acreditar el dato actual. Un dato con publicación futura tampoco se presenta como actual. A las 07:45 ET no se conocen todavía los datos publicados a las 08:30, y el radar no vuelve a consultar FRED ni el calendario durante la sesión.

## 2. Seguridad del estudio

Los ocho indicadores FRED anteriores y los campos en vivo de QLD, KRE y USO son obligatorios; los consensos y eventos externos no disponibles permanecen en `null`. Los filtros de rendimientos y WTI intradía también son opcionales si faltan, pero se aplican si se dispone de ellos. Los vetos sin datos se indican como no evaluados; el radar de noticias **no garantiza** cubrir todos esos riesgos. Las sorpresas requieren un consenso de la misma publicación y periodo: FRED no proporciona esos consensos. El estudio se marca incompleto cuando falta un indicador FRED obligatorio; no se atribuye al dato histórico una publicación en la sesión actual.

La puntuación experimental aprobada sustituye las antiguas reglas de puntuación: suma 35 puntos por impulso del ETF frente al cierre previo, 35 si supera su propio VWAP y 30 por el contexto FRED. Los umbrales de impulso son >0,15 % para QLD, >0,20 % para KRE y >0 % para USO/TLT. El contexto es CPI mensual ≤0,3 % para QLD/TLT, cambio High Yield ≤0 pb para KRE y último cambio WTI FRED >0 % para USO. Un dato ausente no aporta puntos. Las reglas anteriores `assets.*.score_rules` permanecen en la configuración como referencia, pero no se utilizan para puntuar; las activas están en `experimental_score_rules`. Se conservan los umbrales de 80 para premercado y 60 para ORB y los vetos y filtros evaluables. Esta puntuación es experimental, no está validada y no garantiza rentabilidad; mantén desactivada la operativa automática mientras no se verifique independientemente.

El archivo `auto_indicators.json` contiene `fred_series`, `consensus`, `indicators`, marcas ET/Madrid, `sources_ok` y `sources_failed`. Cada serie FRED se consulta por separado con un timeout de 10 segundos; un error no impide guardar las demás. El estado del estudio queda como `error` en `daily_state.json` si el informe está incompleto. El radar conserva los resultados y errores macro al actualizar noticias.

## 3. Recolección integrada en FastAPI

Al iniciar la web, FastAPI arranca el planificador y el radar y los detiene al cerrar. A partir de las 07:45 ET, tras confirmar el día bursátil en el calendario de Alpaca, el planificador ejecuta una vez el estudio en un subproceso. Si la web arranca más tarde, ejecuta el estudio pendiente de ese día. El estado, incluidos los errores, se registra en `daily_state.json`; un fallo no se reintenta automáticamente ese día.

El radar consulta los feeds RSS configurados y Alpaca News cada 30 segundos entre las 08:28 (inclusive) y las 08:35 (exclusiva) ET, y cada 60 segundos durante el resto de la sesión hasta ocho minutos antes del cierre oficial. La validación del calendario requiere credenciales Paper de Alpaca; si falla, el radar se pausa e informa del error. El radar puede consultar noticias sin una fuente macro válida, pero no convierte indicadores antiguos en actuales. El planificador impide arrancar otra instancia sobre el mismo directorio; tampoco ejecutes simultáneamente el script manual.

Las peticiones RSS usan `RSS_USER_AGENT` o, si no está configurado, `SEC_USER_AGENT`. Si ambos están vacíos, se identifican como `MacroPaperDashboard/1.0 (personal-research@localhost)`. Un servidor puede seguir rechazando la petición con 403: se registra la advertencia y el radar continúa con las fuentes disponibles; las cabeceras no garantizan el acceso.

El botón «Ejecutar estudio macro ahora» lanza el mismo estudio en segundo plano cualquier día y permite repetirlo, sin modificar la reserva del estudio diario. Los estudios manuales y programados se serializan con el radar. Su estado y errores aparecen por separado; solo se admite un estudio manual pendiente o en curso.

El botón de modo automático requiere confirmación. Desactivarlo impide enviar nuevas compras automáticas y, si `AUTO_TRADE_ENABLED=true`, solicita cancelar las compras pendientes gestionadas por el worker, sin desactivar la protección de posiciones existentes. Una solicitud de cancelación puede fallar o llegar después de una ejecución: revisa las órdenes en Alpaca. El estado del botón se reinicia según `AUTO_ENABLED` al arrancar el servidor; no modifica el bloqueo global.

`AUTO_TRADE_ENABLED` está desactivado por defecto: mientras sea `false`, el worker no envía órdenes automáticas, incluidos cierres y stops. Esto no sustituye la supervisión de posiciones ya abiertas ni desactiva órdenes que ya existan en Alpaca.

El Nivel 2 consulta Alpaca para QLD, USO, KRE y TLT con un intervalo objetivo de cuatro segundos, de 08:28 ET hasta ocho minutos antes del cierre oficial (como máximo 15:52 ET). Valida la sesión y el día bursátil previo con el calendario de Alpaca. El snapshot compartido proporciona último precio, bid, ask, spread y máximos/mínimos de apertura de 09:30 a 09:45 ET; antes de las 09:45 el rango es parcial. El VWAP para puntuación usa barras completas desde las 04:00 ET en premercado y se reinicia a las 09:30 ET. El VWAP regular usado para ORB permanece separado. El cierre previo permite calcular las variaciones de los cuatro ETF y el spread de USO sustituye el valor local. La regla USO usa el VWAP del ETF como proxy explícito, no el del futuro WTI.

Las lecturas ausentes o de más de 30 segundos se muestran como no disponibles; el precio o spread no verificable, o un spread superior al 0,08 %, impide seleccionar el activo. Los errores se exponen por símbolo en `/api/live-analysis`. Si faltan datos requeridos, noticias válidas o indicadores macro del día ET, la recomendación permanece en LIQUIDEZ. El bucle no consulta webs externas: usa solo Alpaca y el archivo local. No solapa ciclos; si Alpaca tarda más de cuatro segundos, la frecuencia real será menor. El feed IEX por defecto puede no ofrecer algunas operaciones o cotizaciones; ajusta `ALPACA_DATA_FEED` según los permisos de datos de la cuenta.

El dashboard solicita los resultados cada 30 segundos y muestra por separado la puntuación de cada ETF cuyos datos de puntuación estén disponibles. Si falta un dato, ese ETF aparece como pendiente, sin asignarle cero. Una puntuación se oculta cuando la operación o el snapshot cumplen 30 segundos, incluso antes de la siguiente consulta. Las puntuaciones parciales son informativas: si falta algún dato necesario para la evaluación completa, no hay recomendación ni se relajan las validaciones de entrada. El bucle de mercado y las protecciones operativas conservan su frecuencia y límites.

Siguen pendientes las fuentes y verificaciones necesarias para poblar los campos de la estrategia, la detección automática de FOMC y la reconciliación de órdenes tras reinicios.

El dashboard y `/api/collector` muestran si la última recolección fue válida, la hora de lectura del archivo y los titulares nuevos de la última recolección por fuente. Los titulares se deduplican desde el inicio del servidor; la primera lectura cuenta los titulares encontrados como nuevos. Si Alpaca no está disponible, su contador aparece como no disponible. Los errores se muestran y se vuelve a intentar en el siguiente intervalo.

Si falla algún RSS, el recuento refleja solo los feeds disponibles y se muestra el error. Por precaución, el veto permanece activo durante esa sesión incluso si el feed se recupera.

## 4. Comprobar la web

- No hace falta reiniciar Uvicorn para leer una actualización del archivo.
- `/api/live-analysis` muestra LIQUIDEZ mientras falten indicadores requeridos.
- `/api/automatic/run-now` solo inicia Paper si Alpaca está autenticado y la fuente es válida.
- Live permanece bloqueado.

`auto_indicators.json` y `automatic_state.json` están ignorados por Git. No ejecutes simultáneamente el actualizador manual legado: podría sobrescribir el informe automático.
