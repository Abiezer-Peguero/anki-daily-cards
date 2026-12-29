"""Reglas del envio semanal (DF3-75): pruebas puras, sin base de datos."""
from datetime import date, timedelta

import pytest

from service.lotes import es_dia_de_envio, lunes_de, repartir


@pytest.mark.parametrize(("pendientes", "tamano", "esperado"), [
    ([(1, 0, 100)], 60, [(1, 1, 60)]),
    ([(1, 60, 100), (2, 0, 30)], 60, [(1, 61, 100), (2, 1, 20)]),
    ([(1, 0, 60)], 60, [(1, 1, 60)]),
    ([(1, 0, 59)], 60, []),  # nada se manda incompleto
    ([(1, 0, 20), (2, 0, 20), (3, 0, 20)], 60, [(1, 1, 20), (2, 1, 20), (3, 1, 20)]),
    ([(1, 10, 10), (2, 0, 10)], 10, [(2, 1, 10)]),  # un contenido agotado no aporta
    ([], 60, []),
])
def test_repartir(pendientes, tamano, esperado):
    assert repartir(pendientes, tamano) == esperado


@pytest.mark.parametrize(("pendientes", "tamano"), [([(1, 0, 10)], 0), ([(1, 11, 10)], 5), ([(1, -1, 10)], 5)])
def test_cifras_incoherentes_fallan(pendientes, tamano):
    with pytest.raises(ValueError):
        repartir(pendientes, tamano)


def test_lunes_de_la_semana():
    lunes = date(2026, 12, 28)
    assert {lunes_de(lunes + timedelta(days=i)) for i in range(7)} == {lunes}
    assert lunes_de(date(2027, 1, 4)) == date(2027, 1, 4)


def test_se_envia_de_lunes_a_sabado():
    semana = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
    assert [es_dia_de_envio(d) for d in semana] == [True] * 6 + [False]
