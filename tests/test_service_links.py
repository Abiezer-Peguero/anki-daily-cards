"""Pruebas de la validacion del enlace y del nombre del audio descargado (service/links.py)."""
import socket

import pytest

from service import links
from service.links import LinkError, build_source_name, validate_url


def resolver_to(*addresses):
    def fake(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]
    return fake


PUBLIC = resolver_to("142.250.80.46")


@pytest.mark.parametrize("url", [
    "https://youtu.be/sLaoFiVnJJc",
    "https://www.youtube.com/watch?v=sLaoFiVnJJc&t=30s",
    "HTTPS://Example.com/audio.mp3",
    "https://example.com:443/a",
])
def test_accepts_a_normal_https_link(url):
    assert validate_url(url, resolver=PUBLIC) == url


@pytest.mark.parametrize("url", [
    "", "   ", "no es un enlace",
    "http://youtu.be/abc",                       # sin https
    "ftp://example.com/a.mp3",
    "file:///C:/Windows/win.ini",
    "//example.com/a",
    "https://youtu.be/a https://youtu.be/b",     # dos enlaces
    "https://youtu.be/a\nhttps://youtu.be/b",
    "https://www.youtube.com/watch?v=https://youtu.be/sLaoFiVnJJc",
    "https://user:clave@example.com/a",           # credenciales dentro del enlace
    "https://example.com:8000/a",                 # otro puerto
    "https://example.com:abc/a",
    "https://localhost/a",
    "https://miservicio.local/a",
    "https://router.lan/a",
    "https://127.0.0.1/a",
    "https://192.168.1.10/a",
    "https://[::1]/a",
    "https://8.8.8.8/a",                          # ninguna IP, ni siquiera publica
    "https://2130706433/a",                       # 127.0.0.1 disfrazado
    "https://0x7f.0.0.1/a",
    "https://sinpunto/a",
    "https://-malo.com/a",
    "https://ejemplo.cóm/a",                      # no ASCII
    "https://" + "a" * 2100 + ".com",
])
def test_rejects_what_is_not_a_single_public_https_link(url):
    with pytest.raises(LinkError):
        validate_url(url, resolver=PUBLIC)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.0.20", "169.254.169.254", "::1", "fd00::1"])
def test_rejects_a_domain_that_points_to_a_private_network(address):
    with pytest.raises(LinkError, match="local o privada"):
        validate_url("https://parece-normal.com/a", resolver=resolver_to(address))


def test_rejects_if_any_of_the_addresses_is_private():
    with pytest.raises(LinkError):
        validate_url("https://mixto.com/a", resolver=resolver_to("142.250.80.46", "10.0.0.5"))


def test_a_domain_that_does_not_resolve_is_rejected():
    def failing(host, port, type=0):
        raise socket.gaierror("sin DNS")
    with pytest.raises(LinkError, match="No se pudo resolver"):
        validate_url("https://no-existe.example/a", resolver=failing)


def test_resolve_false_only_checks_the_text():
    def boom(*a, **k):
        raise AssertionError("no debe consultar DNS")
    assert validate_url("https://youtu.be/x", resolve=False, resolver=boom) == "https://youtu.be/x"
    with pytest.raises(LinkError):
        validate_url("http://youtu.be/x", resolve=False, resolver=boom)


@pytest.mark.parametrize("title, client, expected", [
    ("Bank Loan Basics", "a014", "a014__Bank_Loan_Basics.mp3"),
    ("Bank Loan Basics", None, "Bank_Loan_Basics.mp3"),
    ("Cómo pedir un préstamo: ¡fácil!", "a014", "a014__Como_pedir_un_prestamo_facil.mp3"),
    ("  --a///b\\c..d--  ", None, "a_b_c_d.mp3"),
    ("日本語のタイトル", "a014", "a014__audio.mp3"),
    ("", None, "audio.mp3"),
    (None, "x", "x__audio.mp3"),
    ("a__b___c", None, "a_b_c.mp3"),
])
def test_source_name_is_safe_and_matches_the_naming_convention(title, client, expected):
    assert build_source_name(title, client) == expected


def test_source_name_truncates_the_title():
    name = build_source_name("palabra " * 40, "a014")
    stem = name[len("a014__"):-len(".mp3")]
    assert len(stem) <= links.MAX_TITLE_CHARS and not stem.endswith("_")
