-- DF3-69: una peticion por enlace espera su turno en la cola del cliente; `trabajo` es el job_id de su descarga.
-- Para bases ya creadas. Se puede correr varias veces y no toca los datos que ya hay.
ALTER TABLE contenidos ADD COLUMN IF NOT EXISTS trabajo text;
