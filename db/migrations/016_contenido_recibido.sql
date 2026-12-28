-- DF3-73: textos del correo «Recibimos tu contenido» (cuando el cliente no tiene nada por delante; si lo tiene se usa
-- `contenido_en_cola`, que ya existe), y del que pide el audio cuando el enlace no es de YouTube. Para bases ya creadas. Se puede correr varias veces: no pisa lo editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('contenido_asunto',
     'Recibimos tu contenido'),
    ('contenido_recibido',
     'Hola {nombre}. Recibimos tu contenido: con él prepararemos tus próximas tarjetas.'),
    ('contenido_audio_asunto',
     'Necesitamos el audio de tu contenido'),
    ('contenido_audio_cuerpo',
     'Hola {nombre}. El enlace que enviaste no es de un video de YouTube, y por ahora solo podemos procesar videos de YouTube. Descarga el audio y envíanoslo como archivo adjunto en un correo NUEVO a la dirección desde la que te llegó este (no uses «Responder») y escribe en el asunto el nombre del mazo. Si lo que querías enviar era un video de YouTube, manda el enlace del video.')
ON CONFLICT (clave) DO NOTHING;
