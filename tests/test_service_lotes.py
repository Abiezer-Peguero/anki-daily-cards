"""Pruebas de la regla de lotes (DF3-10, DF3-14). Sin base de datos, sin red ni disco."""
from datetime import date
from itertools import pairwise

import pytest

from service import lotes


def tamanos(total, por_lote):
    return [hasta - desde + 1 for desde, hasta in lotes.simular(total, 0, por_lote)]


# ------------------------------------------------------------------ los ejemplos del usuario
def test_75_oraciones_en_lotes_de_10():
    assert tamanos(75, 10) == [10, 10, 10, 10, 10, 10, 15]


def test_70_oraciones_en_lotes_de_15():
    assert tamanos(70, 15) == [15, 15, 15, 25]


def test_menos_de_un_lote_se_envia_como_ultimo():
    assert tamanos(7, 10) == [7]  # E5 A


@pytest.mark.parametrize("total, por_lote, esperado", [
    (10, 10, [10]),         # justo un lote
    (19, 10, [19]),         # menos del doble: todo en uno
    (20, 10, [10, 10]),     # justo el doble: ya se parte
    (21, 10, [10, 11]),
    (5, 1, [1, 1, 1, 1, 1]),
    (1, 1, [1]),
    (3, 1, [1, 1, 1]),
])
def test_bordes(total, por_lote, esperado):
    assert tamanos(total, por_lote) == esperado


@pytest.mark.parametrize("por_lote", [1, 3, 10, 15, 25])
def test_siempre_cubre_todo_sin_huecos_ni_repetidos(por_lote):
    for total in range(1, 201):
        rangos = lotes.simular(total, 0, por_lote)
        assert rangos[0][0] == 1 and rangos[-1][1] == total
        for (_, hasta), (desde, _) in pairwise(rangos):
            assert desde == hasta + 1  # contiguos
        sizes = [h - d + 1 for d, h in rangos]
        assert all(s == por_lote for s in sizes[:-1])  # todos son de n menos el ultimo
        if total >= por_lote:
            assert por_lote <= sizes[-1] <= 2 * por_lote - 1  # el ultimo se lleva el sobrante
        else:
            assert sizes == [total]


# ------------------------------------------------------------------ siguiente_rango
def test_continua_desde_lo_entregado():
    assert lotes.siguiente_rango(75, 10, 10) == (11, 20)
    assert lotes.siguiente_rango(75, 60, 10) == (61, 75)


def test_sin_nada_por_entregar_devuelve_none():
    assert lotes.siguiente_rango(75, 75, 10) is None
    assert lotes.simular(75, 75, 10) == []


@pytest.mark.parametrize("total, entregadas, por_lote", [(10, 0, 0), (10, 0, -1), (10, 11, 5), (-1, 0, 5), (10, -1, 5)])
def test_cifras_incoherentes_fallan(total, entregadas, por_lote):
    with pytest.raises(ValueError):
        lotes.siguiente_rango(total, entregadas, por_lote)


# ------------------------------------------------------------------ DF3-14
def test_lunes_a_sabado_si_domingo_no():
    lunes = date(2026, 12, 14)
    assert [lotes.es_dia_de_envio(date.fromordinal(lunes.toordinal() + i)) for i in range(7)] == [
        True, True, True, True, True, True, False,
    ]
