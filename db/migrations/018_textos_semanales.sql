-- DF3-78: textos del envio semanal (sin «de lunes a sábado»), correo de clase aparte y bienvenida sin el contenido de clase.
-- Para bases ya creadas. Se puede correr varias veces: solo cambia el texto original, no pisa uno editado a mano.
INSERT INTO mensajes (clave, texto) VALUES
    ('clase_asunto',
     'Tus tarjetas Anki de clase'),
    ('clase_cuerpo',
     'Hola {nombre}. Adjunto las tarjetas del contenido de clase: {cantidad} oraciones. Ábrelo con Anki para importarlo.')
ON CONFLICT (clave) DO NOTHING;

UPDATE mensajes SET texto = 'Tus tarjetas Anki de la semana', actualizado_en = now()
 WHERE clave = 'correo_asunto' AND texto = 'Tarjetas de Anki hoy';

UPDATE mensajes SET texto = 'Hola {nombre}. Adjunto tus tarjetas de la semana: {cantidad} oraciones del mazo {mazo}. Ábrelo con Anki para importarlo. Te sugerimos estudiar 10 nuevas al día.', actualizado_en = now()
 WHERE clave = 'correo_cuerpo'
   AND texto = 'Hola {nombre}. Adjunto tu paquete de tarjetas Anki de hoy: ábrelo con Anki para importarlo. Que lo disfrutes.';

UPDATE mensajes
   SET texto = replace(texto, 'Seguirás recibiendo tus tarjetas de lunes a sábado.', 'Seguirás recibiendo tus tarjetas cada semana.'),
       actualizado_en = now()
 WHERE clave = 'pago_cuerpo' AND position('Seguirás recibiendo tus tarjetas de lunes a sábado.' in texto) > 0;

UPDATE mensajes
   SET texto = replace(texto,
       'Cómo funciona: de lunes a sábado recibirás un correo con un archivo adjunto con tus tarjetas del día (oraciones en inglés con su traducción y audio). Ábrelo con Anki para importarlo.',
       'Cómo funciona: cada semana recibirás un correo con un archivo adjunto con {cantidad} oraciones en inglés, con traducción y audio, todas de un mismo mazo. Ábrelo con Anki para importarlo. Sale el lunes; si todavía no están completas, sale en cuanto lo estén (no enviamos los domingos). Si un video no alcanza, envíanos otro del mismo mazo (hasta 5 enlaces al día).'),
       actualizado_en = now()
 WHERE clave IN ('bienvenida_cuerpo', 'bienvenida_pago_cuerpo')
   AND position('Cómo funciona: de lunes a sábado recibirás un correo con un archivo adjunto con tus tarjetas del día (oraciones en inglés con su traducción y audio). Ábrelo con Anki para importarlo.' in texto) > 0;

UPDATE mensajes
   SET texto = replace(texto, '• English Immersion (lo que se ve en clase; ese lo cargamos nosotros)' || chr(10), ''),
       actualizado_en = now()
 WHERE clave IN ('bienvenida_cuerpo', 'bienvenida_pago_cuerpo')
   AND position('• English Immersion (lo que se ve en clase; ese lo cargamos nosotros)' || chr(10) in texto) > 0;
