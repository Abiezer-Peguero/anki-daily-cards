"""Periodo de pago de un cliente (DF3-34). Modulo puro: no toca la base de datos ni el disco.

Cada pago cubre tantos meses como veces cabe el precio del plan (un pago de RD$850 es un mes; de RD$1,700, dos).
El mes nuevo se cuenta desde el fin del periodo vigente si el cliente paga antes de que
venza (no pierde dias) y desde la fecha del pago si ya estaba vencido:

    vence = max(vence_anterior, dia_del_pago) + 1 mes

La prueba gratis (`prueba_hasta`, ultimo dia INCLUIDO) es el primer periodo. `vence` es el primer dia SIN cobertura:

    pago el 1 dic                  -> vence el 1 ene (cubierto hasta el 31 dic)
    segundo pago el 28 dic         -> vence el 1 feb (el mes se cuenta desde el 1 ene, no desde el 28 dic)
    pago el 10 ene, ya vencido     -> vence el 10 feb
    pago de 2 meses el 1 dic       -> vence el 1 feb (cubierto dic y ene)
"""
from __future__ import annotations

import calendar
from collections.abc import Iterable
from datetime import date, timedelta

ZONA_NEGOCIO = "America/Santo_Domingo"  # el dia de un pago se cuenta en la hora del negocio, no en UTC


def sumar_meses(dia: date, meses: int = 1) -> date:
    """Suma meses calendario; si el mes de llegada es mas corto, usa su ultimo dia (31 ene + 1 mes = 28 o 29 feb)."""
    indice = dia.year * 12 + (dia.month - 1) + meses
    anio, mes = divmod(indice, 12)
    mes += 1
    return date(anio, mes, min(dia.day, calendar.monthrange(anio, mes)[1]))


def calcular_vencimiento(prueba_hasta: date | None, pagos: Iterable[tuple[date, int]]) -> date | None:
    """Primer dia sin cobertura, o None si nunca hubo cobertura (sin prueba y sin pagos).

    `pagos` son pares (dia del pago, meses que cubre) de los pagos que cuentan, en cualquier orden.
    Limite conocido: el dia del mes se arrastra de un periodo al siguiente, asi que despues de un ajuste de fin de
    mes (31 ene -> 28 feb) los periodos siguientes quedan anclados al 28.
    """
    vence = prueba_hasta + timedelta(days=1) if prueba_hasta is not None else None
    for dia, meses in sorted(pagos):
        inicio = dia if vence is None or dia > vence else vence
        vence = sumar_meses(inicio, meses)
    return vence


def esta_cubierto(vence: date | None, hoy: date) -> bool:
    """True si `hoy` cae antes del primer dia sin cobertura."""
    return vence is not None and hoy < vence


_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def fecha_larga(dia: date) -> str:
    """La fecha como se escribe en un correo al cliente: 26 de diciembre de 2026 (sin depender del idioma del sistema)."""
    return f"{dia.day} de {_MESES[dia.month - 1]} de {dia.year}"
