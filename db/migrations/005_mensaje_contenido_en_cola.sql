-- P37 (DF3-18 revisado): desde DF3-33 el contenido nuevo del cliente nunca se rechaza, queda en su cola. El texto sembrado decia
-- lo contrario. Para bases ya creadas (db/init solo corre con el volumen vacio). Se puede correr varias veces: solo cambia el
-- texto original; si ya se edito a mano, no lo pisa.
UPDATE mensajes
   SET texto = 'Hola {nombre}. Recibimos tu contenido y quedó en tu cola: lo recibirás cuando termines de recibir el contenido anterior.',
       actualizado_en = now()
 WHERE clave = 'contenido_en_cola'
   AND texto = 'Hola {nombre}. Ya tienes contenido en cola: primero debes recibir todo ese contenido antes de solicitar uno nuevo.';
