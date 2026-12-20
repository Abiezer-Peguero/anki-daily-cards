-- DF3-52: correo de soporte en todos los correos al cliente. Para bases ya creadas (db/init solo corre con el volumen vacio).
-- Solo agrega el texto de la linea final. La DIRECCION (clave `correo_soporte`) NO se siembra aqui: se carga con un SQL
-- local (db/local/correo_soporte.sql, ignorado por git). Mientras no exista esa clave, los correos salen sin pie y sin Reply-To.
-- Se puede correr varias veces: no pisa un texto ya editado.
INSERT INTO mensajes (clave, texto) VALUES
    ('soporte_pie',
     'Si tienes algún problema o duda, escríbenos a {soporte}.')
ON CONFLICT (clave) DO NOTHING;
