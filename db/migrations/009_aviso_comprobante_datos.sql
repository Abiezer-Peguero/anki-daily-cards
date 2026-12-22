-- DF3-54: el aviso pide, ademas del comprobante, el nombre completo y la cedula del alumno (para identificar el pago).
-- Para bases ya creadas. Solo reemplaza esa frase dentro de los dos avisos: el resto del texto (por ejemplo lo que editaste)
-- queda igual. Se puede correr varias veces: la segunda vez ya no encuentra la frase vieja.
UPDATE mensajes
   SET texto = replace(texto, 'Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo.', 'Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo, e indica en el mensaje tu nombre completo y tu cédula.'),
       actualizado_en = now()
 WHERE clave IN ('aviso_prueba_cuerpo', 'aviso_pago_cuerpo')
   AND position('Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo.' in texto) > 0;
