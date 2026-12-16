"""Reglas de los lotes de oraciones (DF3-10, DF3-14). Modulo puro: no toca la base de datos ni el disco.

Regla (DF3-10, E5): cada cliente recibe lotes de `por_lote` oraciones. Si lo que queda es MENOS DEL DOBLE de
`por_lote`, el lote se lleva todo lo que queda, asi el sobrante nunca forma un lote chico aparte.
  75 oraciones, lotes de 10 -> 10, 10, 10, 10, 10, 10, 15
  70 oraciones, lotes de 15 -> 15, 15, 15, 25
  7 oraciones, lotes de 10  -> 7 (menos de un lote completo: se envia como ultimo, E5 A)
"""
from __future__ import annotations

from datetime import date

SUNDAY = 6  # date.weekday(): lunes = 0 ... domingo = 6


def siguiente_rango(total: int, entregadas: int, por_lote: int) -> tuple[int, int] | None:
    """(desde, hasta) del siguiente lote, con posiciones desde 1; None si ya no queda nada por entregar."""
    if por_lote <= 0:
        raise ValueError("por_lote debe ser mayor que 0.")
    if total < 0 or entregadas < 0 or entregadas > total:
        raise ValueError("Cifras incoherentes: total y entregadas deben cumplir 0 <= entregadas <= total.")
    restantes = total - entregadas
    if restantes == 0:
        return None
    tamano = restantes if restantes < 2 * por_lote else por_lote
    return entregadas + 1, entregadas + tamano


def simular(total: int, entregadas: int, por_lote: int) -> list[tuple[int, int]]:
    """Todos los lotes que faltan para terminar, en orden. Sirve para decir 'lote i de k'."""
    lotes: list[tuple[int, int]] = []
    while (rango := siguiente_rango(total, entregadas, por_lote)) is not None:
        lotes.append(rango)
        entregadas = rango[1]
    return lotes


def es_dia_de_envio(dia: date) -> bool:
    """De lunes a sabado (DF3-14); el domingo no se envia."""
    return dia.weekday() != SUNDAY
