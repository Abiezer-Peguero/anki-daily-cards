-- DF3-56: correo de bienvenida que sale al registrar un cliente con `registrar`. Para bases ya creadas.
-- Se puede correr varias veces: no pisa un texto ya editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('bienvenida_asunto',
     'Bienvenido/a a tus tarjetas Anki'),
    ('bienvenida_cuerpo',
     'Hola {nombre}. Te damos la bienvenida a tus tarjetas Anki.

Cómo funciona: de lunes a sábado recibirás un correo con un archivo adjunto con tus tarjetas del día (oraciones en inglés con su traducción y audio). Ábrelo con Anki para importarlo.

Para empezar a recibir contenido para estudiar, envíanos el enlace del video de YouTube que quieras estudiar, respondiendo a este mismo correo.

Tu prueba gratuita cubre hasta el {fecha}. Cuando termine, para seguir recibiéndolas debes hacer tu pago y enviar el comprobante al correo de soporte que aparece al final de este correo, indicando tu nombre completo y tu cédula.')
ON CONFLICT (clave) DO NOTHING;
