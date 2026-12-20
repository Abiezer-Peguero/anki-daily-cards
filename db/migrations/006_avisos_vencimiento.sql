-- P38 (DF3-49, DF3-50): aviso de vencimiento. Para bases ya creadas (db/init solo corre con el volumen vacio).
-- Se puede correr varias veces: no pisa ningun texto que ya se haya editado (sobre todo `datos_de_pago`).
CREATE TABLE IF NOT EXISTS avisos (
    id          integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cliente_id  integer     NOT NULL REFERENCES clientes (id),
    tipo        text        NOT NULL CHECK (tipo IN ('prueba', 'pago')),
    vence_el    date        NOT NULL,
    enviado_en  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cliente_id, tipo, vence_el)
);

INSERT INTO mensajes (clave, texto) VALUES
    ('datos_de_pago',
     'Escríbenos para recibir los datos de pago.'),
    ('aviso_prueba_asunto',
     'Vencimiento de capa gratuita Anki'),
    ('aviso_prueba_cuerpo',
     'Hola {nombre}. Tu prueba gratuita de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, haz tu pago antes de esa fecha. {datos_de_pago}'),
    ('aviso_pago_asunto',
     'Vencimiento de tu plan Anki'),
    ('aviso_pago_cuerpo',
     'Hola {nombre}. Tu plan de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, renueva tu pago antes de esa fecha. {datos_de_pago}')
ON CONFLICT (clave) DO NOTHING;
