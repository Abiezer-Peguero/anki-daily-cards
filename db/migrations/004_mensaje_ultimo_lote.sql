-- DF3-42: el aviso de ultimo lote (segundo parrafo del correo) ya no saluda otra vez y solo pide un enlace, no un audio.
-- Para bases ya creadas (db/init solo corre con el volumen vacio). Se puede correr varias veces: solo cambia el texto
-- original; si ya se edito a mano, no lo pisa.
UPDATE mensajes
   SET texto = 'Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace.',
       actualizado_en = now()
 WHERE clave = 'ultimo_lote'
   AND texto = 'Hola {nombre}. Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace o, mejor, el audio de otro contenido.';
