-- DF3-89: el correo al cliente cuyo audio o enlace no se pudo procesar (`avisar <numero>`). Para bases ya creadas.
-- Se puede correr varias veces y no borra datos.
INSERT INTO mensajes (clave, texto) VALUES
    ('pedido_fallido_asunto',
     'No pudimos procesar tu contenido'),
    ('pedido_fallido_cuerpo',
     'Hola {nombre}. Por alguna razón no pudimos procesar el audio o video que nos enviaste: «{contenido}». Puede ser por derechos de autor u otra cosa.

Por favor, envíanos otro en un correo NUEVO a la dirección desde la que te llegan tus tarjetas (no uses «Responder») y escribe en el asunto el nombre del mazo.')
ON CONFLICT (clave) DO NOTHING;
