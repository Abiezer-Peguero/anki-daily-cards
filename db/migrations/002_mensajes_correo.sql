-- DF3-38: textos del correo diario al cliente. Para bases ya creadas (db/init solo corre con el volumen vacio).
-- Se puede correr varias veces: no pisa un texto que ya se haya editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('correo_asunto',
     'Tarjetas de Anki hoy'),
    ('correo_cuerpo',
     'Hola {nombre}. Adjunto tu paquete de tarjetas Anki de hoy: ábrelo con Anki para importarlo. Que lo disfrutes.')
ON CONFLICT (clave) DO NOTHING;
