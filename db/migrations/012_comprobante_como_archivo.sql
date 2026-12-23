-- DF3-58: se le pide al cliente mandar el comprobante como ARCHIVO ADJUNTO (con el clip), no como imagen insertada en el mensaje:
-- el aviso de correo de soporte solo detecta adjuntos reales. Agrega una frase al final de los dos avisos y las dos bienvenidas.
-- Para bases ya creadas. Se puede correr varias veces (no la agrega dos veces) y no pisa un texto editado que ya no termine asi.
UPDATE mensajes
   SET texto = texto || ' Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.',
       actualizado_en = now()
 WHERE clave IN ('aviso_prueba_cuerpo', 'aviso_pago_cuerpo', 'bienvenida_cuerpo', 'bienvenida_pago_cuerpo')
   AND texto LIKE '%tu nombre completo y tu cédula.'
   AND texto NOT LIKE '%Adjunta el comprobante%';
