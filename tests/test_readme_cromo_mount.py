"""TCW-39 CA1: el README explica como se monta la app del cromo."""
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
MONTAJE = 'app.mount("", cromo_app)'


def _seccion_cromo() -> str:
    lineas = (RAIZ / "README.md").read_text(encoding="utf-8").splitlines()
    inicio = next(
        i for i, l in enumerate(lineas) if l.startswith("## Ascent como cromo")
    )
    fin = next(
        (i for i in range(inicio + 1, len(lineas)) if lineas[i].startswith("## ")),
        len(lineas),
    )
    return "\n".join(lineas[inicio:fin])


def test_tcw39_ca1_readme_cita_el_montaje_completo_de_la_app_del_cromo():
    assert MONTAJE in _seccion_cromo()


def test_tcw39_ca1_readme_menciona_main_py_mcp_y_middleware():
    seccion = _seccion_cromo()
    assert "main.py" in seccion
    assert "/mcp" in seccion
    assert "middleware" in seccion


def test_tcw39_ca1_main_py_contiene_la_linea_que_describe_el_readme():
    assert MONTAJE in (RAIZ / "main.py").read_text(encoding="utf-8")
