-- DF3-40: un renglon por dia en que el reparto diario ya empezo. Para bases ya creadas (db/init solo corre con el volumen vacio).
-- Se puede correr varias veces: no borra ni cambia lo que ya haya.
CREATE TABLE IF NOT EXISTS repartos (
    fecha        date PRIMARY KEY,                       -- el dia en la hora del negocio (America/Santo_Domingo)
    iniciado_en  timestamptz NOT NULL DEFAULT now()
);
