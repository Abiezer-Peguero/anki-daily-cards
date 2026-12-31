-- Fase 3: esquema de la base de datos del negocio (PostgreSQL 16 o superior).
-- Convenciones: nombres y valores en minusculas; ids con IDENTITY; fechas con zona (timestamptz).

CREATE EXTENSION IF NOT EXISTS btree_gist;  -- viene con la imagen oficial de Postgres; la usa la restriccion de entregas

-- 1. planes (DF3-12): hoy una sola fila, el plan unico de RD$850
CREATE TABLE planes (
    id              integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nombre          text          NOT NULL UNIQUE CHECK (nombre = lower(nombre)),
    precio_mensual  numeric(10,2) NOT NULL CHECK (precio_mensual > 0),
    moneda          char(3)       NOT NULL DEFAULT 'DOP' CHECK (moneda = upper(moneda)),
    activo          boolean       NOT NULL DEFAULT true,
    creado_en       timestamptz   NOT NULL DEFAULT now()
);

INSERT INTO planes (nombre, precio_mensual) VALUES ('unico', 850.00);

-- 2. clientes (DF3-7, DF3-10): el id es la identidad real; el codigo es la etiqueta para archivos y comandos
CREATE TABLE clientes (
    id                  integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    codigo              text    NOT NULL UNIQUE CHECK (codigo ~ '^[a-z0-9_-]{1,64}$'),
    token               uuid    NOT NULL UNIQUE DEFAULT gen_random_uuid(),  -- el unico identificador que sale en enlaces
    nombre              text    NOT NULL CHECK (btrim(nombre) <> ''),
    email               text    NOT NULL UNIQUE CHECK (email = lower(email) AND email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
    cedula_hmac         text    NOT NULL UNIQUE CHECK (cedula_hmac ~ '^[0-9a-f]{64}$'),  -- HMAC-SHA256 en hex, nunca la cedula (C3)
    plan_id             integer NOT NULL REFERENCES planes (id),
    estado              text    NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo', 'inactivo', 'cancelado', 'bloqueado')),
    oraciones_por_lote  integer NOT NULL DEFAULT 60 CHECK (oraciones_por_lote > 0),  -- oraciones de cada envio semanal (DF3-75)
    prueba_hasta        date,                                              -- fin de la prueba gratis; NULL = sin prueba
    registrado_en       timestamptz NOT NULL DEFAULT now()
);

-- 3. pagos (DF3-5): el pago existe aunque todavia no se sepa de quien es (cliente_id vacio)
CREATE TABLE pagos (
    id                integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cliente_id        integer REFERENCES clientes (id),
    pagado_en         timestamptz   NOT NULL,
    monto             numeric(10,2) NOT NULL CHECK (monto > 0),
    nombre_en_correo  text,                  -- el nombre que trae el correo del banco, para enlazarlo a mano (P2)
    referencia        text,
    origen_id         text UNIQUE,           -- id del correo de origen: evita registrar dos veces el mismo pago
    registrado_en     timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX pagos_cliente_idx ON pagos (cliente_id, pagado_en DESC);

-- 4. contenidos (DF3-3, DF3-13): una fuente de oraciones. cliente_id vacio = contenido de clase (de todos)
CREATE TABLE contenidos (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cliente_id   integer REFERENCES clientes (id),
    titulo       text   NOT NULL CHECK (btrim(titulo) <> ''),
    origen       text   NOT NULL CHECK (origen IN ('audio', 'enlace', 'texto')),
    enlace       text,
    trabajo      text,   -- job_id de la descarga de una peticion por enlace (DF3-69); NULL en lo demas
    deck_alias   text   NOT NULL CHECK (btrim(deck_alias) <> ''),   -- primera linea del .txt: @deck: <alias> (P6 sigue abierto)
    estado       text   NOT NULL DEFAULT 'en_cola'
                 CHECK (estado IN ('en_cola', 'procesando', 'listo', 'completado', 'descartado')),
    recibido_en  timestamptz NOT NULL DEFAULT now(),                -- fija el orden de llegada (F2)
    CHECK (origen <> 'enlace' OR enlace IS NOT NULL),
    CHECK (cliente_id IS NOT NULL OR estado <> 'completado')        -- el contenido de clase nunca se "completa" para todos
);
CREATE INDEX contenidos_cola_idx ON contenidos (cliente_id, estado, recibido_en, id);

-- 5. oraciones: una fila por oracion; el .txt se arma desde aqui con el formato de siempre
CREATE TABLE oraciones (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    contenido_id  bigint  NOT NULL REFERENCES contenidos (id),
    posicion      integer NOT NULL CHECK (posicion > 0),
    ingles        text    NOT NULL CHECK (btrim(ingles) <> '' AND position('|' IN ingles) = 0),
    espanol       text    NOT NULL CHECK (btrim(espanol) <> '' AND position('|' IN espanol) = 0),
    UNIQUE (contenido_id, posicion)
);

-- 6. entregas (DF3-8, DF3-75): un envio (`numero_lote`) es una o varias filas, cada una un rango de oraciones de UN contenido,
--    todas del mismo mazo. No se cortan de antemano: se calculan al generar, con oraciones_por_lote del cliente.
CREATE TABLE entregas (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cliente_id        integer NOT NULL REFERENCES clientes (id),
    numero_lote       integer NOT NULL CHECK (numero_lote > 0),         -- el numero de `enviar <codigo> <lote>`
    contenido_id      bigint  NOT NULL,
    desde_pos         integer NOT NULL,
    hasta_pos         integer NOT NULL,
    n_oraciones       integer GENERATED ALWAYS AS (hasta_pos - desde_pos + 1) STORED,
    cierra_contenido  boolean NOT NULL DEFAULT false,                   -- ultimo lote de ese contenido para ese cliente
    estado            text    NOT NULL DEFAULT 'generado' CHECK (estado IN ('generado', 'enviado', 'descartado')),
    generado_en       timestamptz NOT NULL DEFAULT now(),
    enviado_en        timestamptz,
    job_id            text CHECK (job_id ~ '^job_[0-9a-f]{12}$'),        -- DF3-36: el trabajo `armar` que hace el .apkg de este lote
    CHECK (hasta_pos >= desde_pos),
    CHECK ((estado = 'enviado') = (enviado_en IS NOT NULL)),
    FOREIGN KEY (contenido_id, desde_pos) REFERENCES oraciones (contenido_id, posicion),
    FOREIGN KEY (contenido_id, hasta_pos) REFERENCES oraciones (contenido_id, posicion),
    -- una oracion no se entrega dos veces al mismo cliente, ni por un error del programa
    EXCLUDE USING gist (cliente_id WITH =, contenido_id WITH =, int4range(desde_pos, hasta_pos, '[]') WITH &&)
        WHERE (estado <> 'descartado')
);
-- el numero de lote es unico por cliente, y se puede reutilizar si el lote se descarta y se regenera
CREATE UNIQUE INDEX entregas_lote_parte_uq ON entregas (cliente_id, numero_lote, contenido_id) WHERE estado <> 'descartado';

-- 7. mensajes (DF3-11, G3): textos fijos que se editan con SQL, sin tocar codigo. {nombre} se reemplaza al enviar.
CREATE TABLE mensajes (
    clave           text PRIMARY KEY CHECK (clave ~ '^[a-z0-9_]+$'),
    texto           text NOT NULL CHECK (btrim(texto) <> ''),
    actualizado_en  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO mensajes (clave, texto) VALUES
    ('ultimo_lote',
     'Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace en un correo NUEVO a la dirección desde la que te llegó este (no uses «Responder») y escribe en el asunto el nombre del mazo: Blogs, Podcast, Movies, Shows, Comedy, Talks, News, Documentaries o Books (para Books, adjunta un .txt con el capítulo).'),
    ('contenido_asunto',
     'Recibimos tu contenido'),
    ('contenido_recibido',
     'Hola {nombre}. Recibimos tu contenido: con él prepararemos tus próximas tarjetas.'),
    ('contenido_audio_asunto',
     'Necesitamos el audio de tu contenido'),
    ('contenido_audio_cuerpo',
     'Hola {nombre}. El enlace que enviaste no es de un video de YouTube, y por ahora solo podemos procesar videos de YouTube. Descarga el audio y envíanoslo como archivo adjunto en un correo NUEVO a la dirección desde la que te llegó este (no uses «Responder») y escribe en el asunto el nombre del mazo. Si lo que querías enviar era un video de YouTube, manda el enlace del video.'),
    ('pedido_fallido_asunto',
     'No pudimos procesar tu contenido'),
    ('pedido_fallido_cuerpo',
     'Hola {nombre}. Por alguna razón no pudimos procesar el audio o video que nos enviaste: «{contenido}». Puede ser por derechos de autor u otra cosa.

Por favor, envíanos otro en un correo NUEVO a la dirección desde la que te llegan tus tarjetas (no uses «Responder») y escribe en el asunto el nombre del mazo.'),
    ('aviso_contenido_asunto',
     'Falta contenido para tus próximas tarjetas'),
    ('aviso_contenido_cuerpo',
     'Hola {nombre}. Para completar tus próximos envíos nos falta contenido:

{detalle}

Envíanos otro enlace en un correo NUEVO a la dirección desde la que te llegan tus tarjetas (no uses «Responder») y escribe en el asunto el nombre del mazo.'),
    ('contenido_en_cola',
     'Hola {nombre}. Recibimos tu contenido y quedó en tu cola: lo recibirás cuando termines de recibir el contenido anterior.'),
    ('correo_asunto',
     'Tus tarjetas Anki de la semana'),
    ('correo_cuerpo',
     'Hola {nombre}. Adjunto tus tarjetas de la semana: {cantidad} oraciones del mazo {mazo}. Ábrelo con Anki para importarlo. Te sugerimos estudiar 10 nuevas al día.'),
    ('clase_asunto',
     'Tus tarjetas Anki de clase'),
    ('clase_cuerpo',
     'Hola {nombre}. Adjunto las tarjetas del contenido de clase: {cantidad} oraciones. Ábrelo con Anki para importarlo.'),
    ('datos_de_pago',
     'Escríbenos para recibir los datos de pago.'),
    ('aviso_prueba_asunto',
     'Vencimiento de capa gratuita Anki'),
    ('aviso_prueba_cuerpo',
     'Hola {nombre}. Tu prueba gratuita de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, haz tu pago antes de esa fecha. {datos_de_pago}

Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo, e indica en el mensaje tu nombre completo y tu cédula. Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.'),
    ('aviso_pago_asunto',
     'Vencimiento de tu plan Anki'),
    ('aviso_pago_cuerpo',
     'Hola {nombre}. Tu plan de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, renueva tu pago antes de esa fecha. {datos_de_pago}

Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo, e indica en el mensaje tu nombre completo y tu cédula. Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.'),
    ('soporte_pie',
     'Si tienes algún problema o duda, escríbenos a {soporte}.'),
    ('bienvenida_asunto',
     'Bienvenido/a a tus tarjetas Anki'),
    ('bienvenida_cuerpo',
     'Hola {nombre}. Te damos la bienvenida a tus tarjetas Anki.

Cómo funciona: cada semana recibirás un correo con un archivo adjunto con {cantidad} oraciones en inglés, con traducción y audio, todas de un mismo mazo. Ábrelo con Anki para importarlo. Sale el lunes; si todavía no están completas, sale en cuanto lo estén (no enviamos los domingos). Si un video no alcanza, envíanos otro del mismo mazo (hasta 5 enlaces al día).

Para empezar a recibir contenido, envíanos un correo NUEVO a la misma dirección desde la que te llegó este (no uses «Responder») con el enlace del video de YouTube que quieras estudiar, y escribe en el asunto el nombre del mazo. Por ejemplo, asunto: Movies

Estos son los mazos. Guarda esta lista para saber a cuál pertenece tu contenido:
• Blogs (blogs y vlogs en video)
• Podcast (episodios de podcast)
• Movies (películas)
• Shows (series y programas de TV)
• Comedy (comedia y humor)
• Talks (conferencias y charlas)
• News (noticias)
• Documentaries (documentales)
• Books (libros: envía en un .txt el capítulo que estás leyendo)

Tu prueba gratuita cubre hasta el {fecha}. Cuando termine, para seguir recibiéndolas debes hacer tu pago y enviar el comprobante al correo de soporte que aparece al final de este correo, indicando tu nombre completo y tu cédula. Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.'),
    ('bienvenida_pago_cuerpo',
     'Hola {nombre}. Te damos la bienvenida a tus tarjetas Anki.

Cómo funciona: cada semana recibirás un correo con un archivo adjunto con {cantidad} oraciones en inglés, con traducción y audio, todas de un mismo mazo. Ábrelo con Anki para importarlo. Sale el lunes; si todavía no están completas, sale en cuanto lo estén (no enviamos los domingos). Si un video no alcanza, envíanos otro del mismo mazo (hasta 5 enlaces al día).

Para empezar a recibir contenido, envíanos un correo NUEVO a la misma dirección desde la que te llegó este (no uses «Responder») con el enlace del video de YouTube que quieras estudiar, y escribe en el asunto el nombre del mazo. Por ejemplo, asunto: Movies

Estos son los mazos. Guarda esta lista para saber a cuál pertenece tu contenido:
• Blogs (blogs y vlogs en video)
• Podcast (episodios de podcast)
• Movies (películas)
• Shows (series y programas de TV)
• Comedy (comedia y humor)
• Talks (conferencias y charlas)
• News (noticias)
• Documentaries (documentales)
• Books (libros: envía en un .txt el capítulo que estás leyendo)

Cuando se acerque el fin de tu mes pagado te avisaremos. Para renovar, haz tu pago y envía el comprobante al correo de soporte que aparece al final de este correo, indicando tu nombre completo y tu cédula. Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.'),
    ('pago_asunto',
     'Recibimos tu pago'),
    ('pago_cuerpo',
     'Hola {nombre}. Recibimos tu pago. Tu plan de tarjetas Anki cubre hasta el {fecha}. Seguirás recibiendo tus tarjetas cada semana. Gracias por tu confianza.');

-- 8. repartos (DF3-40): un renglon por dia en que el reparto diario ya empezo. n8n lo reclama con
--    POST /reparto/iniciar: el primero que inserta la fecha del dia hace el reparto; los demas no.
CREATE TABLE repartos (
    fecha        date PRIMARY KEY,                       -- el dia en la hora del negocio (America/Santo_Domingo)
    iniciado_en  timestamptz NOT NULL DEFAULT now()
);

-- 9. avisos (DF3-49, P38): aviso de vencimiento ya enviado. Una fila por cliente, tipo y fin de periodo (`vence_el` = primer dia
--    sin cobertura): asi el aviso sale UNA vez por periodo y, si el cliente paga, el periodo nuevo se puede avisar otra vez.
CREATE TABLE avisos (
    id          integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cliente_id  integer     NOT NULL REFERENCES clientes (id),
    tipo        text        NOT NULL CHECK (tipo IN ('prueba', 'pago', 'contenido')),
    vence_el    date        NOT NULL,
    enviado_en  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cliente_id, tipo, vence_el)
);
