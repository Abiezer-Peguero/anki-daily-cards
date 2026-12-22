-- DF3-53: los avisos de vencimiento piden el comprobante de pago al correo de soporte. Para bases ya creadas.
-- Solo cambia el texto ORIGINAL: si lo editaste a mano, no lo pisa. Se puede correr varias veces.
UPDATE mensajes
   SET texto = 'Hola {nombre}. Tu prueba gratuita de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, haz tu pago antes de esa fecha. {datos_de_pago}

Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo.',
       actualizado_en = now()
 WHERE clave = 'aviso_prueba_cuerpo'
   AND texto = 'Hola {nombre}. Tu prueba gratuita de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, haz tu pago antes de esa fecha. {datos_de_pago}';

UPDATE mensajes
   SET texto = 'Hola {nombre}. Tu plan de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, renueva tu pago antes de esa fecha. {datos_de_pago}

Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo.',
       actualizado_en = now()
 WHERE clave = 'aviso_pago_cuerpo'
   AND texto = 'Hola {nombre}. Tu plan de tarjetas Anki cubre hasta el {fecha}. Para seguir recibiéndolas sin interrupción, renueva tu pago antes de esa fecha. {datos_de_pago}';
