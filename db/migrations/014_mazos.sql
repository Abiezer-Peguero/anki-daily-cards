-- DF3-65 a DF3-67: lista de mazos en la bienvenida y en el aviso de ultimo lote; el contenido se pide en un correo nuevo con el
-- mazo en el asunto. Para bases ya creadas. Se puede correr varias veces: solo cambia el texto original, no pisa ediciones.
UPDATE mensajes
   SET texto = replace(texto,
       'Para empezar a recibir contenido para estudiar, envíanos el enlace del video de YouTube que quieras estudiar, respondiendo a este mismo correo.',
       'Para empezar a recibir contenido, envíanos un correo NUEVO a la misma dirección desde la que te llegó este (no uses «Responder») con el enlace del video de YouTube que quieras estudiar, y escribe en el asunto el nombre del mazo. Por ejemplo, asunto: Movies

Estos son los mazos. Guarda esta lista para saber a cuál pertenece tu contenido:
• English Immersion (lo que se ve en clase; ese lo cargamos nosotros)
• Blogs (blogs y vlogs en video)
• Podcast (episodios de podcast)
• Movies (películas)
• Shows (series y programas de TV)
• Comedy (comedia y humor)
• Talks (conferencias y charlas)
• News (noticias)
• Documentaries (documentales)
• Books (libros: envía en un .txt el capítulo que estás leyendo)'),
       actualizado_en = now()
 WHERE clave IN ('bienvenida_cuerpo', 'bienvenida_pago_cuerpo')
   AND position('Para empezar a recibir contenido para estudiar, envíanos el enlace del video de YouTube que quieras estudiar, respondiendo a este mismo correo.' in texto) > 0;

UPDATE mensajes
   SET texto = 'Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace en un correo NUEVO a la dirección desde la que te llegó este (no uses «Responder») y escribe en el asunto el nombre del mazo: Blogs, Podcast, Movies, Shows, Comedy, Talks, News, Documentaries o Books (para Books, adjunta un .txt con el capítulo).',
       actualizado_en = now()
 WHERE clave = 'ultimo_lote'
   AND texto = 'Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace.';

-- DF3-68: el mazo de clase pasa a llamarse English Immersion (para las bases que ya tenian la lista con el nombre anterior).
UPDATE mensajes
   SET texto = replace(texto, '• Inglés Inmersión (', '• English Immersion ('),
       actualizado_en = now()
 WHERE clave IN ('bienvenida_cuerpo', 'bienvenida_pago_cuerpo')
   AND position('• Inglés Inmersión (' in texto) > 0;
