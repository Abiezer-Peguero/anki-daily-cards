"""Reglas del envio semanal (DF3-14, DF3-75, DF3-76). Modulo puro: no toca la base de datos ni el disco.

Cada cliente recibe como mucho un envio propio por semana, con EXACTAMENTE `oraciones_por_lote` oraciones (60 por
defecto) de UN solo mazo, tomadas de sus contenidos en orden de llegada. Si no alcanzan, se espera: nada se manda
incompleto, y lo que sobra queda para mas adelante.
  contenidos de 100 y 30, envios de 60 -> 60 (del 1.o), 60 (40 del 1.o + 20 del 2.o), sobran 10
"""
from __future__ import annotations

from datetime import date, timedelta

SUNDAY = 6  # date.weekday(): lunes = 0 ... domingo = 6
VIERNES = 4
POR_ENVIO = 60  # oraciones de un envio semanal si el cliente no tiene otro numero


def repartir(pendientes: list[tuple[int, int, int]], tamano: int) -> list[tuple[int, int, int]]:
    """Las partes (contenido, desde, hasta) de un envio de `tamano` oraciones exactas, o [] si no alcanzan.

    `pendientes`: (contenido, ya entregadas, total) en orden de llegada. Las posiciones empiezan en 1.
    """
    if tamano <= 0:
        raise ValueError("El tamano debe ser mayor que 0.")
    partes, faltan = [], tamano
    for contenido, entregadas, total in pendientes:
        if entregadas < 0 or entregadas > total:
            raise ValueError("Cifras incoherentes: total y entregadas deben cumplir 0 <= entregadas <= total.")
        toma = min(faltan, total - entregadas)
        if toma:
            partes.append((contenido, entregadas + 1, entregadas + toma))
            faltan -= toma
        if not faltan:
            return partes
    return []


def lunes_de(dia: date) -> date:
    """El lunes de la semana de `dia`."""
    return dia - timedelta(days=dia.weekday())


def es_dia_de_envio(dia: date) -> bool:
    """De lunes a sabado (DF3-14); el domingo no se envia."""
    return dia.weekday() != SUNDAY
