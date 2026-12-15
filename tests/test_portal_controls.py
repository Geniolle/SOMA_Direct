from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.audit_service import AuditService
from services.portal_controls import Controls, resolve
from tests.test_closed_period_payment import PaymentHttp, page, result, service


def response(text, status=200, history=()):
    return SimpleNamespace(text=text, status_code=status, history=history)


def row(doc="101"):
    values = ["", "", doc, "SAÍDA", "TESTE &amp; CIA", "0,01", "15/12/2026", "PAGO", "SIM", ""]
    return "<tr>" + "".join(f"<td>{value}</td>" for value in values) + "</tr>"


def search_service(reply):
    http = Mock()
    http.post_ajax.return_value = reply
    return AuditService(SimpleNamespace(institution_id="270", site_base_url="https://example.invalid"), http)


def test_empty_requires_explicit_marker():
    audit = search_service(response('<tr><td colspan="20">Nenhum registro encontrado.</td></tr>'))
    assert audit.search_by_descricao("TESTE") == []


@pytest.mark.parametrize("reply", [
    response(""), response("<html>login</html>"), response("<table></table>"),
    response(row(), 503), response(row(), history=[302]),
    response(row() + "<tr>"), response(row() + "<tr><td>erro</td></tr>"),
    response(row() + "<tr><td>Nenhum registro encontrado.</td></tr>"),
])
def test_bad_lookup_never_becomes_no_matches(reply):
    with pytest.raises(ValueError):
        search_service(reply).search_by_descricao("TESTE")


def test_exact_code_and_decoded_description():
    audit = search_service(response(row()))
    assert audit.search_by_codigo("101").descricao == "TESTE & CIA"
    with pytest.raises(ValueError):
        audit.search_by_codigo("102")


def test_payment_catalog_uses_live_ids_and_scoped_select():
    html = """<select name="forma_pagamento"></select>
    <select name="forma_pagamento"><option value="91">DINHEIRO / PIX</option></select>
    <select name="id_caixa"><option value="1">Banco</option></select>"""
    forms = Controls(html).catalog("forma_pagamento")
    assert resolve(forms, "PIX", payment=True) == "91"
    with pytest.raises(ValueError):
        resolve(forms, "TPA", payment=True)


def test_duplicate_labels_rejected():
    with pytest.raises(ValueError):
        Controls('<option value="1">CAFÉ</option><option value="2">cafe</option>').catalog(None)


@pytest.mark.parametrize("box,method", [("", "PIX"), ("OUTRA", "TRANSFERÊNCIA"),
                                         ("MONTEPIO", "INEXISTENTE"), ("MONTE", "TRANSFERÊNCIA")])
def test_unmapped_payment_never_posts(monkeypatch, box, method):
    http = PaymentHttp([page()])
    audit = service(http, monkeypatch, [result()])
    assert not audit.create_soma_payment("5629124", "26/10/2026", "244,42", box, method)
    assert not http.posts


def test_nonzero_total_blocks_payment_even_without_controls(monkeypatch):
    http = PaymentHttp([page().replace("0,00", "1,00")])
    audit = service(http, monkeypatch, [result()])
    assert not audit.create_soma_payment("5629124", "26/10/2026", "244,42", "MONTEPIO", "TRANSFERÊNCIA")
    assert not http.posts


def test_settled_between_reads_does_not_repeat_baixa(monkeypatch):
    settled = page([41]) + '<button class="btn exc_baixa" id="41">Cancelar Baixa</button>'
    http = PaymentHttp([page([41], [41]), settled])
    audit = service(http, monkeypatch, [result(), result("PAGO", "SIM"), result("PAGO", "SIM")])
    assert audit.insert_soma_payment("5629124", "26/10/2026", "244,42", "MONTEPIO", "TRANSFERÊNCIA")
    assert not http.posts


@pytest.mark.parametrize("code,history", [(503, ()), (200, [302])])
def test_failure_overrides_success_body(monkeypatch, code, history):
    from services.soma_api_service import SomaApiService

    reply = response('{"status":1,"pago":1}', code, history)
    reply.json = lambda: {"status": 1, "pago": 1}
    http = PaymentHttp([page()])
    http.post = http.post_ajax = Mock(return_value=reply)
    audit = service(http, monkeypatch, [result()])
    assert not audit.create_soma_payment("5629124", "26/10/2026", "244,42", "MONTEPIO", "TRANSFERÊNCIA")
    assert audit._response_status(reply) is None
    api = SomaApiService(audit.settings, http)
    assert api._submit_app(api.ENTRADAS_SAIDAS_ENDPOINT, {})[1] is None
