"""Pruebas del periodo de pago (DF3-34). Modulo puro: no necesitan base de datos."""
from datetime import date

import pytest

from service.periodo import calcular_vencimiento, esta_cubierto, fecha_larga, sumar_meses


@pytest.mark.parametrize(
    ("dia", "meses", "esperado"),
    [
        (date(2026, 12, 1), 1, date(2027, 1, 1)),
        (date(2026, 12, 31), 1, date(2027, 1, 31)),  # cambio de ano
        (date(2026, 1, 31), 1, date(2026, 2, 28)),  # el mes de llegada es mas corto
        (date(2028, 1, 31), 1, date(2028, 2, 29)),  # ano bisiesto
        (date(2026, 3, 31), 1, date(2026, 4, 30)),
        (date(2026, 5, 15), 12, date(2027, 5, 15)),
    ],
)
def test_sumar_meses_ajusta_el_dia_al_ultimo_del_mes(dia, meses, esperado):
    assert sumar_meses(dia, meses) == esperado


def test_sin_prueba_y_sin_pagos_no_hay_cobertura():
    assert calcular_vencimiento(None, []) is None
    assert not esta_cubierto(None, date(2026, 12, 15))


def test_la_prueba_incluye_su_ultimo_dia():
    vence = calcular_vencimiento(date(2026, 12, 31), [])
    assert vence == date(2027, 1, 1)
    assert esta_cubierto(vence, date(2026, 12, 31))
    assert not esta_cubierto(vence, date(2027, 1, 1))


def test_un_pago_cubre_un_mes_desde_su_fecha():
    vence = calcular_vencimiento(None, [(date(2026, 12, 1), 1)])
    assert vence == date(2027, 1, 1)
    assert esta_cubierto(vence, date(2026, 12, 31)) and not esta_cubierto(vence, date(2027, 1, 1))


def test_el_pago_anticipado_se_suma_al_final_del_periodo_vigente():
    # paga el 1 dic y otra vez el 28 dic: el segundo mes empieza el 1 ene, no el 28 dic
    assert calcular_vencimiento(None, [(date(2026, 12, 1), 1), (date(2026, 12, 28), 1)]) == date(2027, 2, 1)


def test_el_pago_con_el_periodo_ya_vencido_cuenta_desde_su_fecha():
    assert calcular_vencimiento(None, [(date(2026, 12, 1), 1), (date(2027, 1, 10), 1)]) == date(2027, 2, 10)


def test_el_pago_el_mismo_dia_que_vence_no_deja_hueco_ni_pierde_dias():
    assert calcular_vencimiento(None, [(date(2026, 12, 1), 1), (date(2027, 1, 1), 1)]) == date(2027, 2, 1)


def test_pago_durante_la_prueba_empieza_cuando_la_prueba_termina():
    assert calcular_vencimiento(date(2026, 12, 15), [(date(2026, 12, 10), 1)]) == date(2027, 1, 16)


def test_pago_despues_de_la_prueba_cuenta_desde_su_fecha():
    assert calcular_vencimiento(date(2026, 12, 15), [(date(2026, 12, 20), 1)]) == date(2027, 1, 20)


def test_los_pagos_se_ordenan_solos():
    pagos = [(date(2027, 1, 10), 1), (date(2026, 12, 1), 1), (date(2026, 12, 28), 1)]
    assert calcular_vencimiento(None, pagos) == calcular_vencimiento(None, sorted(pagos)) == date(2027, 3, 1)


def test_un_pago_de_varios_meses_suma_todos_sus_meses():
    assert calcular_vencimiento(None, [(date(2026, 12, 1), 2)]) == date(2027, 2, 1)  # cubre dic y ene, no feb
    assert calcular_vencimiento(None, [(date(2026, 12, 1), 3)]) == date(2027, 3, 1)


def test_un_pago_de_varios_meses_tambien_se_suma_al_final_del_periodo_vigente():
    pagos = [(date(2026, 12, 1), 1), (date(2026, 12, 20), 2)]
    assert calcular_vencimiento(None, pagos) == date(2027, 3, 1)  # dic, luego ene y feb: cubierto hasta el 28 feb


@pytest.mark.parametrize(
    ("dia", "esperado"),
    [
        (date(2026, 12, 26), "26 de diciembre de 2026"),
        (date(2027, 1, 1), "1 de enero de 2027"),  # el dia sin cero a la izquierda
        (date(2028, 2, 29), "29 de febrero de 2028"),
        (date(2026, 9, 5), "5 de septiembre de 2026"),
    ],
)
def test_fecha_larga_en_espanol(dia, esperado):
    assert fecha_larga(dia) == esperado
