-- DF3-57: bienvenida de quien paga desde el primer dia (sin prueba gratis). Para bases ya creadas.
-- Se puede correr varias veces: no pisa un texto ya editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('bienvenida_pago_cuerpo',
     'Hola {nombre}. Te damos la bienvenida a tus tarjetas Anki.

Cómo funciona: de lunes a sábado recibirás un correo con un archivo adjunto con tus tarjetas del día (oraciones en inglés con su traducción y audio). Ábrelo con Anki para importarlo.

Para empezar a recibir contenido para estudiar, envíanos el enlace del video de YouTube que quieras estudiar, respondiendo a este mismo correo.

Cuando se acerque el fin de tu mes pagado te avisaremos. Para renovar, haz tu pago y envía el comprobante al correo de soporte que aparece al final de este correo, indicando tu nombre completo y tu cédula.')
ON CONFLICT (clave) DO NOTHING;
