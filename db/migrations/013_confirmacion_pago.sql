-- DF3-60: correo de confirmacion que recibe el cliente cuando se registra su pago. Para bases ya creadas.
-- Se puede correr varias veces: no pisa un texto ya editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('pago_asunto',
     'Recibimos tu pago'),
    ('pago_cuerpo',
     'Hola {nombre}. Recibimos tu pago. Tu plan de tarjetas Anki cubre hasta el {fecha}. Seguirás recibiendo tus tarjetas de lunes a sábado. Gracias por tu confianza.')
ON CONFLICT (clave) DO NOTHING;
