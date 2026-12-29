-- DF3-75 y DF3-76: el envio pasa a ser semanal, de 60 oraciones exactas de un solo mazo. Para bases ya creadas.
-- Se puede correr varias veces y no borra datos.
ALTER TABLE clientes ALTER COLUMN oraciones_por_lote SET DEFAULT 60;

-- un envio puede juntar varios contenidos: una fila por contenido con el mismo numero de lote
DROP INDEX IF EXISTS entregas_numero_lote_uq;
CREATE UNIQUE INDEX IF NOT EXISTS entregas_lote_parte_uq ON entregas (cliente_id, numero_lote, contenido_id)
    WHERE estado <> 'descartado';

-- el aviso del viernes de contenido que falta se anota en la misma tabla (vence_el = el lunes siguiente)
ALTER TABLE avisos DROP CONSTRAINT IF EXISTS avisos_tipo_check;
ALTER TABLE avisos ADD CONSTRAINT avisos_tipo_check CHECK (tipo IN ('prueba', 'pago', 'contenido'));

INSERT INTO mensajes (clave, texto) VALUES
    ('aviso_contenido_asunto',
     'Falta contenido para tus próximas tarjetas'),
    ('aviso_contenido_cuerpo',
     'Hola {nombre}. Para completar tus próximos envíos nos falta contenido:

{detalle}

Envíanos otro enlace en un correo NUEVO a la dirección desde la que te llegan tus tarjetas (no uses «Responder») y escribe en el asunto el nombre del mazo.')
ON CONFLICT (clave) DO NOTHING;
