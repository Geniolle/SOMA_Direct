import os
import sys
import pytest
from pathlib import Path
root = Path(__file__).resolve().parents[1]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))

from config.settings import Settings
from core.http_session import ResilientSession
from core.auth import SomaAuthenticator
from services.soma_api_service import SomaApiService
from services.audit_service import AuditService
from services.portal_controls import payment_page
from uuid import uuid4

def test_connection():
    if os.getenv("RUN_SOMA_LIVE_TESTS") != "1":
        pytest.skip("teste de integração real; defina RUN_SOMA_LIVE_TESTS=1 para executar")
    settings = Settings.from_env()
    if not settings.site_user or not settings.site_password:
        pytest.skip("credenciais do SOMA não configuradas")
    http = ResilientSession(timeout=settings.timeout_seconds, verify_tls=settings.verify_tls)
    auth = SomaAuthenticator(settings, http)
    assert auth.login() is True
    api = SomaApiService(settings, http)
    api.load_catalogs()
    assert len(api._plano_contas_map) > 0
    assert api._caixas_map and api._formas_pagamento_map
    audit = AuditService(settings, http)
    assert audit.search_by_descricao("SOMACHECK" + uuid4().hex[:18]) == []

    # Consulta opcional de um DOC de saída conhecido, sem operações de escrita.
    doc = os.getenv("SOMA_CHECK_DOC", "").strip()
    if doc:
        assert doc.isdecimal()
        assert audit.search_by_codigo(doc) is not None
        response = http.get(f"{audit.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc}")
        controls = payment_page(response, doc)
        assert controls.catalog("id_caixa")
        assert controls.catalog("forma_pagamento")
        assert controls.fields.get("fluxo_valor")
        assert controls.zero_paid or controls.payments
    print("Health check OK! Autenticação, catálogos e pesquisa verificados.")

if __name__ == "__main__":
    test_connection()
