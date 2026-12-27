"""Pruebas de la lógica de `web/static/app.js` del paquete D."""

import shutil
import subprocess
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[2] / "src/rastro/web/static/app.js"


def _source() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_refresco_rapido_mira_badinput_antes_que_el_valor_vacio() -> None:
    source = _source()
    start = source.index("const quickValid =")
    block = source[start:source.index("};", start)]
    assert block.index("validity.badInput") < block.index("field.value === ''")


def test_pendientes_del_debounce_se_envian_con_keepalive_en_pagehide() -> None:
    source = _source()
    assert "const quickPending = new Map();" in source
    assert "const reorderPending = new Map();" in source
    assert "const pendingQuick = Array.from(quickPending);" in source
    assert "quickSend(field, box, true)" in source
    assert "const pendingReorder = Array.from(reorderPending);" in source
    assert "reorderCommit(list, pending.previous, pending.row, true)" in source
    quick_send = source[
        source.index("const quickSend") : source.index("document.addEventListener('change'")
    ]
    reorder_send = source[
        source.index("const reorderSend") : source.index("const reorderCommit")
    ]
    assert "keepalive" in quick_send
    assert "keepalive" in reorder_send


def test_etiqueta_de_carga_va_al_boton_pulsado_sin_tocar_otro() -> None:
    source = _source()
    start = source.index("document.addEventListener('submit'")
    block = source[start:source.index("window.addEventListener('pageshow'", start)]
    assert "event.submitter" in block
    assert "submitter.matches?.('[data-loading-label]') ? submitter : null" in block


def test_contrasena_repetida_se_revalida_al_escribir_en_cualquiera() -> None:
    source = _source()
    assert "validatePasswordMatch(field);" in source
    assert "other.dataset.match === field.id" in source


def test_atras_sin_ad_en_escritorio_recarga_la_pagina() -> None:
    source = _source()
    start = source.index("const syncFromLocation")
    block = source[start:source.index("document.addEventListener('click'", start)]
    tramo = block[block.index("if (!ad)") : block.index("const row =")]
    assert "isNarrow()" in tramo
    assert "window.location.reload()" in tramo


def test_app_js_tiene_sintaxis_valida() -> None:
    node = shutil.which("node")
    if node is None:
        return
    result = subprocess.run(
        [node, "--check", str(APP_JS)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
