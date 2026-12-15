from __future__ import annotations

from html import unescape
from services.portal_controls import Controls, checked_html, payment_page, resolve, rows_or_empty
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from config.settings import Settings
from core.http_session import ResilientSession
from domain.models import (
    AuditOutcome,
    CascadeAuditOutcome,
    ContaOrdemRow,
    SomaSearchResult,
    clean_amount_for_comparison,
    extract_suffix_n,
    is_entrada_ou_saida,
    norm_basic,
    normalize_date_str,
    normalize_document_value,
    strip_suffix_n,
    validate_dados_doc,
)
from services.sheets_service import GoogleSheetsService

logger = logging.getLogger("soma_direct.audit")


class AuditService:
    """Serviço de alta performance para conciliação e auditoria de lançamentos SOMA via HTTP direto."""

    def __init__(self, settings: Optional[Settings] = None, http: Optional[ResilientSession] = None, sheets: Optional[GoogleSheetsService] = None):
        self.settings = settings
        self.http = http
        self.sheets = sheets
        self.base_url = (settings.site_base_url.rstrip("/") + "/") if settings else ""
        self.used_docs_in_run: set[str] = set()

    def _parse_search_table(self, html: str) -> List[SomaSearchResult]:
        results: List[SomaSearchResult] = []
        rows = rows_or_empty(html)
        empty = not rows
        for rw in rows:
            cells = [
                " ".join(unescape(re.sub(r"<[^>]+>", " ", c)).split())
                for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", rw, re.I | re.S)
            ]
            labels = [norm_basic(c) for c in cells]
            if labels[2:9] == ["codigo", "tipo", "descricao", "valor",
                               "vencimento / entrada", "status", "baixa"]:
                continue
            if labels == ["nenhum registro encontrado."]:
                empty = True
                continue
            if (len(cells) < 9 or not cells[2].isdecimal()
                    or norm_basic(cells[3]) not in ("entrada", "saida")
                    or not cells[4] or not re.fullmatch(r"-?\d+,\d{2}", clean_amount_for_comparison(cells[5]))
                    or not re.fullmatch(r"\d{2}/\d{2}/\d{4}", normalize_date_str(cells[6]))
                    or norm_basic(cells[7]) not in ("pago", "em aberto", "incompleto")
                    or norm_basic(cells[8]) not in ("sim", "nao")):
                raise ValueError("Estrutura de Entradas/Saídas inválida; lançamento bloqueado")
            results.append(SomaSearchResult(
                codigo=cells[2], tipo=cells[3], descricao=cells[4], valor=cells[5],
                data=cells[6], status=cells[7], baixa=cells[8],
            ))
        if bool(results) == empty:
            raise ValueError("Pesquisa sem resultado inequívoco")
        return results

    def search_by_codigo(self, doc_soma: str) -> Optional[SomaSearchResult]:
        doc_clean = normalize_document_value(doc_soma)
        if not doc_clean:
            return None

        payload = {
            "pesquisa": doc_clean,
            "filtro": "codigo",
            "id_inst": self.settings.institution_id,
            "tipo": "2",
            "v": "0",
            "s": "2",
            "t_d": "1",
            "cc": "-1",
            "c": "",
        }
        resp = self.http.post_ajax(f"{self.base_url}sys/post/buscarEntradasSaidas.php", data=payload)
        items = self._parse_search_table(checked_html(resp))
        matches = [it for it in items if normalize_document_value(it.codigo) == doc_clean]
        if items and len(matches) != 1:
            raise ValueError("Pesquisa por código sem DOC inequívoco")
        return matches[0] if matches else None

    def search_by_descricao(self, descricao: str, data_mov: str = "") -> List[SomaSearchResult]:
        desc_clean = str(descricao or "").strip()
        if not desc_clean:
            raise ValueError("Descrição vazia na pesquisa preventiva")

        payload = {
            "pesquisa": desc_clean,
            "filtro": "descricao",
            "id_inst": self.settings.institution_id,
            "tipo": "2",
            "v": "0",
            "s": "2",
            "t_d": "1",
            "cc": "-1",
            "c": "",
        }
        if data_mov:
            d_norm = normalize_date_str(data_mov)
            payload["i"] = d_norm
            payload["f"] = d_norm
            payload["v"] = "1"

        resp = self.http.post_ajax(f"{self.base_url}sys/post/buscarEntradasSaidas.php", data=payload)
        items = self._parse_search_table(checked_html(resp))
        if not items and data_mov:
            payload["t_d"] = "0"
            resp0 = self.http.post_ajax(f"{self.base_url}sys/post/buscarEntradasSaidas.php", data=payload)
            items = self._parse_search_table(checked_html(resp0))
        return items

    def search_by_periodo(self, data_mov: str) -> List[SomaSearchResult]:
        d_norm = normalize_date_str(data_mov)
        if not d_norm:
            return []

        payload = {
            "pesquisa": "",
            "filtro": "descricao",
            "id_inst": self.settings.institution_id,
            "tipo": "2",
            "v": "1",
            "s": "2",
            "t_d": "1",
            "cc": "-1",
            "c": "",
            "i": d_norm,
            "f": d_norm,
        }
        resp = self.http.post_ajax(f"{self.base_url}sys/post/buscarEntradasSaidas.php", data=payload)
        items = self._parse_search_table(checked_html(resp))
        payload["t_d"] = "0"
        resp0 = self.http.post_ajax(f"{self.base_url}sys/post/buscarEntradasSaidas.php", data=payload)
        items0 = self._parse_search_table(checked_html(resp0))
        seen = set()
        unified = []
        for it in items + items0:
            if it.codigo not in seen:
                seen.add(it.codigo)
                unified.append(it)
        return unified

    def fetch_dados_doc(self, doc_id: str) -> str:
        doc_clean = normalize_document_value(doc_id)
        if not doc_clean:
            return ""

        url = f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc_clean}"
        try:
            resp = self.http.get(url)
            rows = re.findall(r'<tr\b[^>]*>(.*?)</tr>', resp.text, re.DOTALL)
            for r in rows:
                tds = [re.sub(r'<[^>]+>', ' ', c).strip() for c in re.findall(r'<td\b[^>]*>(.*?)</td>', r, re.DOTALL)]
                if len(tds) >= 4 and "Registrado" in tds[3]:
                    return tds[3]
            for r in rows:
                tds = [re.sub(r'<[^>]+>', ' ', c).strip() for c in re.findall(r'<td\b[^>]*>(.*?)</td>', r, re.DOTALL)]
                if len(tds) >= 4 and ("Baixa realizada" in tds[3] or "Caixa" in tds[3]):
                    return tds[3]
            return ""
        except Exception as e:
            logger.warning(f"Falha ao buscar DADOS DOC para {doc_clean}: {e}")
            return ""

    @staticmethod
    def _payment_ids(html: str) -> List[str]:
        return sorted(Controls(html).payments)

    @staticmethod
    def _pending_baixa_ids(html: str) -> List[str]:
        return sorted(Controls(html).pending)

    def inspect_payment_controls(self, doc_id: str) -> Tuple[List[str], List[str]]:
        """Consulta pagamentos e baixas pendentes sem executar mutações."""
        doc_clean = normalize_document_value(doc_id)
        if not doc_clean:
            return [], []
        url = f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc_clean}"
        response = self.http.get(url)
        response.raise_for_status()
        page = payment_page(response, normalize_document_value(doc_id))
        return sorted(page.payments), sorted(page.pending)

    def update_soma_date(self, doc_id: str, data_mov: str) -> bool:
        """Atualiza somente as datas do documento e confirma o resultado por nova consulta."""
        doc_clean = normalize_document_value(doc_id)
        target_date = normalize_date_str(data_mov)
        if len(doc_clean) != 7 or not doc_clean.isdigit() or not target_date:
            return False

        try:
            url_get = f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc_clean}"
            response = self.http.get(url_get)
            if response.status_code != 200:
                return False
            forms = re.findall(
                r'<form\b[^>]*name=["\']frmDados["\'][^>]*>(.*?)</form>',
                response.text,
                re.DOTALL | re.IGNORECASE,
            )
            if not forms:
                forms = re.findall(
                    r'<form\b[^>]*id=["\']exampleStandardForm["\'][^>]*>(.*?)</form>',
                    response.text,
                    re.DOTALL | re.IGNORECASE,
                )
            if not forms:
                logger.error("Formulário não encontrado para atualizar a data do DOC %s.", doc_clean)
                return False

            form = forms[0]
            payload: Dict[str, str] = {}
            for input_tag in re.findall(r'<input\b[^>]*>', form, re.IGNORECASE):
                name_match = re.search(r'name=["\'](.*?)["\']', input_tag, re.IGNORECASE)
                if not name_match:
                    continue
                type_match = re.search(r'type=["\'](.*?)["\']', input_tag, re.IGNORECASE)
                input_type = type_match.group(1).lower() if type_match else "text"
                if input_type in ("radio", "checkbox") and "checked" not in input_tag.lower():
                    continue
                value_match = re.search(r'value=["\'](.*?)["\']', input_tag, re.IGNORECASE)
                payload[name_match.group(1)] = value_match.group(1) if value_match else ""

            for select_name, select_body in re.findall(
                r'<select\b[^>]*name=["\'](.*?)["\'][^>]*>(.*?)</select>',
                form,
                re.DOTALL | re.IGNORECASE,
            ):
                selected = re.search(
                    r'<option\b([^>]*selected[^>]*)>',
                    select_body,
                    re.DOTALL | re.IGNORECASE,
                )
                value_match = re.search(r'value=["\'](.*?)["\']', selected.group(1), re.IGNORECASE) if selected else None
                payload[select_name] = value_match.group(1) if value_match else ""

            payload["data_vencimento"] = target_date
            payload["data_entrada"] = target_date
            url_post = f"{self.base_url}?mod=app&exec=entradas_saidas&faz=dados"
            posted = self.http.post(url_post, data=payload)
            if posted.status_code != 200 or self._response_status(posted) == 5:
                return False
            time.sleep(0.4)
            verified = self.search_by_codigo(doc_clean)
            return bool(
                verified
                and normalize_document_value(verified.codigo) == doc_clean
                and normalize_date_str(verified.data) == target_date
            )
        except Exception as exc:
            logger.exception("Erro ao atualizar a data do DOC %s: %s", doc_clean, exc)
            return False

    @staticmethod
    def _response_status(response: Any) -> Optional[int]:
        if not 200 <= response.status_code < 300 or getattr(response, "history", ()):
            return None
        try:
            payload = response.json()
            if isinstance(payload, dict) and "status" in payload:
                return int(payload["status"])
        except Exception:
            pass
        match = re.search(r'"status"\s*:\s*(\d+)', response.text)
        return int(match.group(1)) if match else None

    def create_soma_payment(
        self,
        doc_id: str,
        data_pagamento: str,
        valor: str,
        caixa_str: str = "",
        forma_str: str = "",
    ) -> bool:
        """Cria um pagamento único, sem executar baixa nem alterar a data solicitada."""
        doc_clean = normalize_document_value(doc_id)
        if not doc_clean:
            return False

        try:
            url_get = f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc_clean}"
            r_get = self.http.get(url_get)
            page = payment_page(r_get, doc_clean)
            if page.payments or page.pending or page.settled or not page.zero_paid:
                return False
            current = self.search_by_codigo(doc_clean)
            if (not current or norm_basic(current.status) != "em aberto"
                    or norm_basic(current.baixa) != "nao"
                    or clean_amount_for_comparison(current.valor) != clean_amount_for_comparison(valor)):
                return False
            values = page.fields.get("fluxo_valor", set())
            if len(values) != 1:
                return False
            fluxo_valor = next(iter(values))
            if not fluxo_valor or clean_amount_for_comparison(fluxo_valor) != clean_amount_for_comparison(valor):
                return False
            id_caixa = resolve(page.catalog("id_caixa"), caixa_str)
            forma_val = resolve(page.catalog("forma_pagamento"), forma_str, payment=True)

            d_norm = normalize_date_str(data_pagamento)
            id_fluxo = f"{int(doc_clean):010d}"

            payload = {
                "fluxo_desconto": "0,00",
                "fluxo_valor": fluxo_valor,
                "data_pagamento": d_norm,
                "forma_pagamento": forma_val,
                "aplicar_desconto": "0",
                "num_cheque": "",
                "num_documento": "",
                "tipo_pagamento": "0",
                "valor_pagamento": fluxo_valor,
                "id_caixa": id_caixa,
                "id_fluxo": id_fluxo,
                "add": "1",
                "aceitar_caixa_negativo": "1",
            }

            url_post = f"{self.base_url}sys/app/pagamentos.php"
            resp = self.http.post(url_post, data=payload)
            if not 200 <= resp.status_code < 300 or getattr(resp, "history", ()):
                return False
            status = self._response_status(resp)
            if status == 5:
                logger.warning("Período de %s fechado para pagamento do DOC %s.", d_norm, doc_clean)
                return False
            try:
                pago = resp.json().get("pago") == 1
            except Exception:
                pago = '"pago":1' in resp.text
            if status in (1, 4, 8) or pago:
                logger.info("Pagamento para DOC %s criado na data %s.", doc_clean, d_norm)
                return True
            logger.warning("Resposta ao registrar pagamento do DOC %s: %s", doc_clean, resp.text[:150])
            return False
        except Exception as e:
            logger.exception("Erro ao criar pagamento para DOC %s: %s", doc_clean, e)
            return False

    def insert_soma_baixa(self, doc_id: str, payment_id: str, data_baixa: str) -> bool:
        """Executa uma única baixa para um pagamento inequivocamente identificado."""
        doc = normalize_document_value(doc_id)
        current = self.search_by_codigo(doc)
        if not current:
            return False
        page = payment_page(self.http.get(
            f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc}"
        ), doc)
        expected = {str(payment_id)}
        if page.payments != expected:
            return False
        if norm_basic(current.baixa) == "sim":
            return norm_basic(current.status) == "pago" and not page.pending
        if norm_basic(current.baixa) != "nao" or page.settled or page.pending != expected:
            return False
        payload = {
            "id_pagamento_baixa": payment_id,
            "data_baixa": normalize_date_str(data_baixa),
            "add": "1",
            "aceitar_caixa_negativo": "1",
            "num_doc_baixa": "",
        }
        response = self.http.post(f"{self.base_url}sys/app/baixas.php", data=payload)
        if self._response_status(response) in (1, 4):
            logger.info("Baixa do pagamento do DOC %s concluída.", normalize_document_value(doc_id))
            return True
        logger.warning("Baixa do DOC %s rejeitada: %s", normalize_document_value(doc_id), response.text[:150])
        return False

    def insert_soma_payment(
        self,
        doc_id: str,
        data_pagamento: str,
        valor: str,
        caixa_str: str = "",
        forma_str: str = "",
    ) -> bool:
        """Regulariza pagamento e baixa sem duplicar operações já existentes."""
        doc_clean = normalize_document_value(doc_id)
        if not doc_clean:
            return False

        current = self.search_by_codigo(doc_clean)
        if current is None:
            return False
        page_url = f"{self.base_url}?mod=ivv&exec=entradas_saidas_dados&ID={doc_clean}"
        page = self.http.get(page_url)
        controls = payment_page(page, doc_clean)
        payment_ids = sorted(controls.payments)
        pending_ids = sorted(controls.pending)

        if norm_basic(current.status) == "pago" and norm_basic(current.baixa) == "sim":
            return len(payment_ids) == 1 and not pending_ids

        if len(payment_ids) > 1 or len(pending_ids) > 1:
            logger.error("DOC %s ambíguo: pagamentos=%d baixas_pendentes=%d", doc_clean, len(payment_ids), len(pending_ids))
            return False

        if not payment_ids:
            if pending_ids or not self.create_soma_payment(
                doc_clean, data_pagamento, valor, caixa_str, forma_str
            ):
                return False
            time.sleep(0.3)
            page = self.http.get(page_url)
            controls = payment_page(page, doc_clean)
            payment_ids = sorted(controls.payments)
            pending_ids = sorted(controls.pending)
            refreshed = self.search_by_codigo(doc_clean)
            if refreshed is None:
                return False
            if norm_basic(refreshed.status) == "pago" and norm_basic(refreshed.baixa) == "sim":
                return len(payment_ids) == 1 and not pending_ids

        if len(payment_ids) != 1 or pending_ids != payment_ids:
            logger.error("DOC %s sem associação única entre pagamento e baixa.", doc_clean)
            return False
        if not self.insert_soma_baixa(doc_clean, payment_ids[0], data_pagamento):
            return False

        time.sleep(0.5)
        verified = self.search_by_codigo(doc_clean)
        return bool(
            verified
            and norm_basic(verified.status) == "pago"
            and norm_basic(verified.baixa) == "sim"
        )

    def validate_soma_financial_fields(
        self,
        row: ContaOrdemRow,
        result: Optional[SomaSearchResult],
    ) -> List[str]:
        """Valida os cinco campos financeiros sem considerar pagamento ou baixa."""
        if result is None:
            return ["Registo não encontrado no portal SOMA"]

        inconsistencias: List[str] = []
        doc_esperado = normalize_document_value(row.doc_soma)
        doc_site = normalize_document_value(result.codigo)
        if not doc_esperado or doc_esperado != doc_site:
            inconsistencias.append(f"CÓDIGO (col 3): site='{doc_site}' != sheet='{doc_esperado}'")

        if norm_basic(row.tipo.value) != norm_basic(result.tipo):
            inconsistencias.append(f"TIPO (col 4): site='{result.tipo}' != sheet='{row.tipo.value}'")

        if not row.descricao_soma.strip():
            inconsistencias.append("DESCRIÇÃO SOMA vazia na CONTAORDEM")
        elif norm_basic(row.descricao_soma) != norm_basic(result.descricao):
            inconsistencias.append(f"DESCRIÇÃO (col 5): site='{result.descricao}' != sheet='{norm_basic(row.descricao_soma)}'")

        valor_esperado = clean_amount_for_comparison(row.importancia)
        valor_site = clean_amount_for_comparison(result.valor)
        if valor_esperado != valor_site:
            inconsistencias.append(f"VALOR (col 6): site='{valor_site}' != sheet='{valor_esperado}'")

        data_esperada = normalize_date_str(row.data_mov)
        data_site = normalize_date_str(result.data)
        if data_esperada != data_site:
            inconsistencias.append(f"DATA (col 7): site='{data_site}' != sheet='{data_esperada}'")
        return inconsistencias

    def validate_soma_record(
        self,
        row: ContaOrdemRow,
        result: Optional[SomaSearchResult],
    ) -> Tuple[str, List[str]]:
        """
        Valida as colunas do site SOMA contra os valores da folha:
        - Coluna 3: Código vs DOC. SOMA
        - Coluna 4: Tipo vs TIPO
        - Coluna 5: Descrição vs DESCRIÇÃO SOMA
        - Coluna 6: Valor vs IMPORTÂNCIA
        - Coluna 7: Vencimento / Entrada vs DATA MOV.
        - Coluna 8: Status (fixo esperado: PAGO)
        - Coluna 9: Baixa (fixo esperado: SIM)
        """
        if result is None:
            return "Inconsistente", ["Registo não encontrado no portal SOMA"]

        inconsistencias = self.validate_soma_financial_fields(row, result)

        if norm_basic(result.status) != "pago":
            inconsistencias.append(f"STATUS (col 8): site='{result.status}' != esperado='PAGO'")

        if norm_basic(result.baixa) != "sim":
            inconsistencias.append(f"BAIXA (col 9): site='{result.baixa}' != esperado='SIM'")

        if inconsistencias:
            return "Inconsistente", inconsistencias

        return "Confirmado", []

    def matches_ignoring_code_and_suffix(
        self,
        row: ContaOrdemRow,
        result: Optional[SomaSearchResult],
    ) -> Tuple[bool, bool]:
        """
        Verifica se o registro bate nos campos essenciais:
        - Tipo, Valor, Data, Status==PAGO, Baixa==SIM
        - Descrição base (sem sufixo Nxxx)
        Retorna (matches: bool, desc_differs: bool)
        """
        if result is None:
            return False, False

        if norm_basic(row.tipo.value) != norm_basic(result.tipo):
            return False, False

        if clean_amount_for_comparison(row.importancia) != clean_amount_for_comparison(result.valor):
            return False, False

        if normalize_date_str(row.data_mov) != normalize_date_str(result.data):
            return False, False

        if norm_basic(result.status) != "pago":
            return False, False

        if norm_basic(result.baixa) != "sim":
            return False, False

        base_esperada = norm_basic(strip_suffix_n(row.descricao_soma or row.descricao))
        base_site = norm_basic(strip_suffix_n(result.descricao))
        if base_esperada != base_site:
            return False, False

        desc_differs = norm_basic(row.descricao_soma or row.descricao) != norm_basic(result.descricao)
        return True, desc_differs

    def _process_dados_doc_and_finalize(
        self,
        row: ContaOrdemRow,
        matched_doc: str,
        new_desc: Optional[str] = None,
        is_correction: bool = False,
    ) -> AuditOutcome:
        doc_clean = normalize_document_value(matched_doc)
        if doc_clean:
            self.used_docs_in_run.add(doc_clean)

        sheet_dados = str(row.dados_doc or "").strip()
        dados_doc_site = ""

        # Se já temos DADOS DOC na sheet e ele valida com Caixa e Forma, usamos diretamente (hiper-rápido)
        dados_valido = False
        dados_err = None
        if sheet_dados and not is_correction:
            dados_valido, dados_err = validate_dados_doc(
                dados_doc=sheet_dados,
                sheet_caixa=row.caixa,
                sheet_forma=row.forma_pagamento,
            )

        # Se não temos ou a validação local falhou/era correção, consulta a página de detalhes no portal
        if not dados_valido:
            dados_doc_site = self.fetch_dados_doc(matched_doc)
            dados_valido, dados_err = validate_dados_doc(
                dados_doc=dados_doc_site or sheet_dados,
                sheet_caixa=row.caixa,
                sheet_forma=row.forma_pagamento,
            )

        if not dados_valido:
            logger.warning(f"Linha {row.row_number}: Falha Caixa/Forma em DADOS DOC ({dados_err})")
            return AuditOutcome(
                analyzed=True,
                inconsistent=True,
                inconsistencies=[dados_err or "DADOS DOC inválido"],
                dados_doc=dados_doc_site or sheet_dados,
            )

        if is_correction:
            logger.info(
                f"Linha {row.row_number}: Corrigido! DOC '{row.doc_soma}' -> '{matched_doc}', "
                f"DESC '{row.descricao_soma}' -> '{new_desc or row.descricao_soma}'"
            )
            return AuditOutcome(
                analyzed=True,
                corrected=True,
                new_doc=matched_doc,
                new_desc=new_desc,
                dados_doc=dados_doc_site or sheet_dados,
            )

        logger.info(f"Linha {row.row_number}: Confirmado com sucesso! (DOC {matched_doc})")
        return AuditOutcome(
            analyzed=True,
            confirmed=True,
            dados_doc=dados_doc_site or sheet_dados,
        )


    def audit_row(self, row: ContaOrdemRow, allow_soma_mutation: bool = True) -> AuditOutcome:
        """Audita uma única linha seguindo a sequência estrita:
        1. Pesquisa por DOC. SOMA.
        2. Pesquisa por Descrição + Data.
        3. Pesquisa por Lote de Data.
        
        Avança para o próximo registo assim que encontrar/corrigir,
        só passando à fase seguinte no mesmo registo se a anterior falhar.
        """
        if not is_entrada_ou_saida(row.tipo):
            logger.info("Linha %s ignorada: TIPO '%s' não é Entrada ou Saída", row.row_number, row.tipo.value if row.tipo else "")
            return AuditOutcome(analyzed=False, confirmed=True)

        doc_soma = normalize_document_value(row.doc_soma)
        target_val = clean_amount_for_comparison(row.importancia)
        target_desc = norm_basic(row.descricao_soma or row.descricao)
        inconsistencias: List[str] = []

        # FASE 1: o DOC numérico é sempre a primeira evidência consultada.
        if doc_soma and doc_soma.isdigit():
            direct = self.search_by_codigo(doc_soma)
            if direct is not None:
                if (
                    allow_soma_mutation
                    and "EM ABERTO" in (direct.status or "").upper()
                    and not self.validate_soma_financial_fields(row, direct)
                ):
                    self.insert_soma_payment(
                        doc_id=doc_soma,
                        data_pagamento=row.data_mov,
                        valor=row.importancia,
                        caixa_str=row.caixa,
                        forma_str=row.forma_pagamento,
                    )
                    direct = self.search_by_codigo(doc_soma) or direct
                direct_status, direct_errors = self.validate_soma_record(row, direct)
                if direct_status == "Confirmado":
                    return self._process_dados_doc_and_finalize(row=row, matched_doc=doc_soma)
                matched, desc_differs = self.matches_ignoring_code_and_suffix(row, direct)
                if matched and desc_differs:
                    return self._process_dados_doc_and_finalize(
                        row=row,
                        matched_doc=doc_soma,
                        new_desc=direct.descricao,
                        is_correction=True,
                    )
                inconsistencias = direct_errors
            else:
                inconsistencias = [f"Código {doc_soma} não existe no SOMA"]

        # =========================================================================
        # FASE 1: Pesquisa por Descrição + Data (Modo C - Início da Pesquisa)
        # =========================================================================
        desc_search_term = row.descricao_soma or row.descricao
        if desc_search_term:
            terms_to_try = [desc_search_term]
            stripped = strip_suffix_n(desc_search_term)
            if stripped != desc_search_term:
                terms_to_try.append(stripped)

            for term in terms_to_try:
                desc_candidates = self.search_by_descricao(term, data_mov=row.data_mov)
                if desc_candidates:
                    for cand in desc_candidates:
                        cand_code = normalize_document_value(cand.codigo)
                        if cand_code in self.used_docs_in_run and cand_code != doc_soma:
                            continue

                        if "EM ABERTO" in (cand.status or "").upper():
                            cand_val = clean_amount_for_comparison(cand.valor)
                            if cand_val == target_val and norm_basic(cand.tipo) == norm_basic(row.tipo.value):
                                logger.info(
                                    "Linha %s: Lançamento DOC %s em aberto no SOMA. Inserindo pagamento com data %s...",
                                    row.row_number, cand.codigo, row.data_mov,
                                )
                                if allow_soma_mutation and not self.validate_soma_financial_fields(row, cand):
                                    self.insert_soma_payment(
                                    doc_id=cand.codigo,
                                    data_pagamento=row.data_mov,
                                    valor=row.importancia,
                                    caixa_str=row.caixa,
                                    forma_str=row.forma_pagamento,
                                )
                                refreshed = self.search_by_codigo(cand.codigo)
                                if refreshed:
                                    cand = refreshed

                        cand_audit, _ = self.validate_soma_record(row, cand)
                        if cand_audit == "Confirmado":
                            is_corr = bool(doc_soma and doc_soma != normalize_document_value(cand.codigo))
                            return self._process_dados_doc_and_finalize(
                                row=row,
                                matched_doc=normalize_document_value(cand.codigo),
                                is_correction=is_corr,
                            )
                        matched, desc_differs = self.matches_ignoring_code_and_suffix(row, cand)
                        if matched:
                            row_seq = extract_suffix_n(row.descricao_soma or row.descricao)
                            cand_seq = extract_suffix_n(cand.descricao)
                            if row_seq is not None and cand_seq is not None and row_seq != cand_seq:
                                if doc_soma and cand_code == doc_soma:
                                    return self._process_dados_doc_and_finalize(
                                        row=row,
                                        matched_doc=cand_code,
                                        new_desc=cand.descricao if desc_differs else None,
                                        is_correction=True,
                                    )
                                continue
                            return self._process_dados_doc_and_finalize(
                                row=row,
                                matched_doc=normalize_document_value(cand.codigo),
                                new_desc=cand.descricao if desc_differs else None,
                                is_correction=True,
                            )

        # =========================================================================
        # FASE 2: Pesquisa por Lote de Data (Modo B - se Fase 1 não encontrou)
        # =========================================================================
        if row.data_mov:
            periodo_candidates = self.search_by_periodo(row.data_mov)
            if periodo_candidates:
                # 1. Match de valor, tipo e descrição exata
                for cand in periodo_candidates:
                    cand_code = normalize_document_value(cand.codigo)
                    if cand_code in self.used_docs_in_run and cand_code != doc_soma:
                        continue

                    if "EM ABERTO" in (cand.status or "").upper():
                        cand_val = clean_amount_for_comparison(cand.valor)
                        if cand_val == target_val and norm_basic(cand.tipo) == norm_basic(row.tipo.value):
                            if allow_soma_mutation and not self.validate_soma_financial_fields(row, cand):
                                self.insert_soma_payment(
                                doc_id=cand.codigo,
                                data_pagamento=row.data_mov,
                                valor=row.importancia,
                                caixa_str=row.caixa,
                                forma_str=row.forma_pagamento,
                            )
                            refreshed = self.search_by_codigo(cand.codigo)
                            if refreshed:
                                cand = refreshed

                    cand_audit, _ = self.validate_soma_record(row, cand)
                    if cand_audit == "Confirmado":
                        is_corr = bool(doc_soma and doc_soma != normalize_document_value(cand.codigo))
                        return self._process_dados_doc_and_finalize(
                            row=row,
                            matched_doc=normalize_document_value(cand.codigo),
                            is_correction=is_corr,
                        )
                    matched, desc_differs = self.matches_ignoring_code_and_suffix(row, cand)
                    if matched and norm_basic(cand.descricao) == target_desc:
                        return self._process_dados_doc_and_finalize(
                            row=row,
                            matched_doc=normalize_document_value(cand.codigo),
                            new_desc=cand.descricao if desc_differs else None,
                            is_correction=True,
                        )

                # 2. Match semântico no lote de data (avaliando lote por valor, tipo e descrição base)
                semantic_candidates = []
                for cand in periodo_candidates:
                    cand_code = normalize_document_value(cand.codigo)
                    if cand_code in self.used_docs_in_run and cand_code != doc_soma:
                        continue

                    matched, desc_differs = self.matches_ignoring_code_and_suffix(row, cand)
                    if matched:
                        semantic_candidates.append((cand, desc_differs))

                if semantic_candidates:
                    row_seq = extract_suffix_n(row.descricao_soma or row.descricao)

                    # Prioridade A: DOC. SOMA coincide com um dos candidatos
                    if doc_soma:
                        for cand, desc_differs in semantic_candidates:
                            if normalize_document_value(cand.codigo) == doc_soma:
                                return self._process_dados_doc_and_finalize(
                                    row=row,
                                    matched_doc=doc_soma,
                                    new_desc=cand.descricao if desc_differs else None,
                                    is_correction=True,
                                )

                    # Prioridade B: Sequencial Nxxx coincide exatamente
                    for cand, desc_differs in semantic_candidates:
                        cand_seq = extract_suffix_n(cand.descricao)
                        if row_seq is not None and cand_seq is not None and row_seq == cand_seq:
                            return self._process_dados_doc_and_finalize(
                                row=row,
                                matched_doc=normalize_document_value(cand.codigo),
                                new_desc=cand.descricao if desc_differs else None,
                                is_correction=True,
                            )

                    # Prioridade C: Candidato único no lote de data com mesmo valor e descrição base
                    if len(semantic_candidates) == 1:
                        cand, desc_differs = semantic_candidates[0]
                        return self._process_dados_doc_and_finalize(
                            row=row,
                            matched_doc=normalize_document_value(cand.codigo),
                            new_desc=cand.descricao if desc_differs else None,
                            is_correction=True,
                        )

        # =========================================================================
        # FASE 3: Pesquisa por DOC. SOMA (Modo A - última fase)
        # =========================================================================
        if doc_soma and doc_soma.isdigit():
            search_result = self.search_by_codigo(doc_soma)
            if search_result is not None:
                if "EM ABERTO" in (search_result.status or "").upper():
                    logger.info(
                        "Linha %s: Lançamento DOC %s em aberto no SOMA. Inserindo pagamento com data %s...",
                        row.row_number, doc_soma, row.data_mov,
                    )
                    if allow_soma_mutation and not self.validate_soma_financial_fields(row, search_result):
                        self.insert_soma_payment(
                        doc_id=doc_soma,
                        data_pagamento=row.data_mov,
                        valor=row.importancia,
                        caixa_str=row.caixa,
                        forma_str=row.forma_pagamento,
                    )
                    search_result = self.search_by_codigo(doc_soma)

                auditoria, inconsistencias = self.validate_soma_record(row, search_result)
                if auditoria == "Confirmado":
                    return self._process_dados_doc_and_finalize(
                        row=row,
                        matched_doc=normalize_document_value(search_result.codigo),
                    )

                # Se falhou por divergência no sequencial/descrição na folha,
                # mas o DOC existe e Tipo, Valor, Data, Status PAGO e Baixa SIM batem 100%:
                matched, desc_differs = self.matches_ignoring_code_and_suffix(row, search_result)
                if matched and desc_differs:
                    logger.info(
                        "Linha %s: DOC %s bate Tipo, Valor e Data, mas sequencial difere ('%s' vs '%s'). "
                        "Atualizando descrição na folha conforme SOMA.",
                        row.row_number,
                        doc_soma,
                        row.descricao_soma or row.descricao,
                        search_result.descricao,
                    )
                    return self._process_dados_doc_and_finalize(
                        row=row,
                        matched_doc=normalize_document_value(search_result.codigo),
                        new_desc=search_result.descricao,
                        is_correction=True,
                    )
            else:
                inconsistencias = [f"Código {doc_soma} não existe no SOMA"]
        else:
            if not doc_soma:
                inconsistencias = ["DOC. SOMA não preenchido e não localizado por descrição nem lote de data"]
            else:
                inconsistencias = [f"DOC não numérico ('{doc_soma}')"]

        # =========================================================================
        # Se falhar as 3 fases: registra inconsistência e avança para o próximo registo
        # =========================================================================
        return AuditOutcome(
            analyzed=True,
            inconsistent=True,
            inconsistencies=inconsistencias or ["Registo não localizado no portal SOMA nas 3 fases de pesquisa"],
        )

    def audit_all(
        self,
        limit: Optional[int] = None,
        batch_size: int = 25,
        update_sheet: bool = True,
    ) -> Dict[str, Any]:
        """Executa auditoria em lote com atualização periódica e métricas de performance."""
        t0 = time.perf_counter()
        logger.info("Carregando linhas pendentes de auditoria da planilha...")
        rows = self.sheets.get_auditable_rows()

        if limit and limit > 0:
            rows = rows[:limit]

        total_rows = len(rows)
        logger.info(f"Total de linhas a auditar: {total_rows}")
        print(f"\n[AUDITORIA SOMA] Total de linhas selecionadas: {total_rows}\n", flush=True)

        stats = {
            "total": total_rows,
            "confirmed": 0,
            "corrected": 0,
            "inconsistent": 0,
            "errors": 0,
        }

        updates_buffer: List[Dict[str, Any]] = []

        for idx, row in enumerate(rows, start=1):
            t_row = time.perf_counter()
            try:
                outcome = self.audit_row(row)
                if outcome.confirmed:
                    stats["confirmed"] += 1
                    status_str = None
                    aud_str = "Confirmado"
                elif outcome.corrected:
                    stats["corrected"] += 1
                    status_str = None
                    aud_str = "Confirmado"
                else:
                    stats["inconsistent"] += 1
                    aud_str = "; ".join(outcome.inconsistencies) or "Registo não confirmado no SOMA"

                updates_buffer.append({
                    "row_idx": row.row_number,
                    "auditoria": aud_str,
                    "new_doc": outcome.new_doc,
                    "new_desc": outcome.new_desc,
                    "dados_doc": outcome.dados_doc if outcome.dados_doc != row.dados_doc else None,
                })

                elapsed_ms = int((time.perf_counter() - t_row) * 1000)
                logger.debug(f"Linha {row.row_number} auditada em {elapsed_ms}ms -> {aud_str}")

            except Exception as e:
                stats["errors"] += 1
                logger.exception(f"Erro na auditoria da linha {row.row_number}: {e}")
                updates_buffer.append({
                    "row_idx": row.row_number,
                    "auditoria": f"Erro técnico: {type(e).__name__}: {e}"[:450],
                })

            # Batch update a cada batch_size linhas
            if update_sheet and len(updates_buffer) >= batch_size:
                self.sheets.batch_update_audit_records(updates_buffer)
                updates_buffer.clear()

            # Feedback no console
            if idx % 10 == 0 or idx == total_rows:
                pct = (idx / total_rows) * 100 if total_rows > 0 else 100
                print(
                    f"Progresso: {idx}/{total_rows} ({pct:.1f}%) | "
                    f"Confirmados: {stats['confirmed']} | Corrigidos: {stats['corrected']} | "
                    f"Inconsistentes: {stats['inconsistent']} | Erros: {stats['errors']}",
                    flush=True,
                )

        # Atualiza o buffer restante
        if update_sheet and updates_buffer:
            self.sheets.batch_update_audit_records(updates_buffer)
            updates_buffer.clear()

        total_elapsed = time.perf_counter() - t0
        stats["total_elapsed_sec"] = round(total_elapsed, 2)
        stats["avg_per_row_sec"] = round(total_elapsed / total_rows, 3) if total_rows > 0 else 0

        print("\n" + "=" * 70)
        print("RESUMO DA AUDITORIA SOMA_DIRECT")
        print("=" * 70)
        print(f"Total analisado:   {stats['total']}")
        print(f"Confirmados:       {stats['confirmed']}")
        print(f"Corrigidos:        {stats['corrected']}")
        print(f"Inconsistentes:    {stats['inconsistent']}")
        print(f"Erros técnicos:    {stats['errors']}")
        print(f"Tempo total:       {stats['total_elapsed_sec']} segundos")
        print(f"Média por linha:   {stats['avg_per_row_sec']} segundos")
        print("=" * 70 + "\n")

        return stats

    def get_detailed_inconsistency_message(self, row: ContaOrdemRow) -> str:
        """Gera mensagem explicativa e concisa para a coluna AUDITORIA em vez de apenas 'Inconsistente'."""
        doc = normalize_document_value(row.doc_soma)

        # 1. Não numérico ou vazio
        if not doc:
            return "DOC. SOMA vazio na folha"
        if not doc.isdigit():
            return f"DOC não numérico ('{doc}')"

        # 2. Busca por código
        search_res = self.search_by_codigo(doc)
        if search_res is None:
            return f"Código {doc} não existe no SOMA"

        # 3. Validação das 7 colunas
        val_status, incs = self.validate_soma_record(row, search_res)
        if not incs:
            dados_site = self.fetch_dados_doc(doc)
            _, err = validate_dados_doc(dados_site or row.dados_doc, row.caixa, row.forma_pagamento)
            if err:
                return err[:85]
            return "DADOS DOC inválido ou ausente"

        has_val = any("VALOR" in i for i in incs)
        has_desc = any("DESCRIÇÃO" in i for i in incs)
        has_tipo = any("TIPO" in i for i in incs)
        has_data = any("DATA" in i for i in incs)
        has_status = any("STATUS" in i for i in incs)
        has_baixa = any("BAIXA" in i for i in incs)

        if has_status or has_baixa:
            return f"Não quitado no SOMA (Status={search_res.status} / Baixa={search_res.baixa})"

        if has_val and has_desc:
            desc_abbrev = search_res.descricao[:25].strip()
            return f"DOC cruzado (SOMA: {desc_abbrev} | {search_res.valor} €)"

        if has_tipo:
            return f"Tipo divergente: site={search_res.tipo} != sheet={row.tipo.value}"

        if has_val:
            return f"Valor divergente: site={search_res.valor} € != sheet={row.importancia} €"

        if has_desc:
            desc_abbrev = search_res.descricao[:30].strip()
            return f"Descrição divergente: site='{desc_abbrev}'"

        if has_data:
            return f"Data divergente: site={search_res.data} != sheet={row.data_mov}"

        return "; ".join(incs)[:75]

    def revalidate_inconsistencies(
        self,
        batch_size: int = 50,
        update_sheet: bool = True,
    ) -> Dict[str, Any]:
        """Revalida todas as linhas marcadas como 'Inconsistente' e substitui pelo motivo detalhado do erro."""
        t0 = time.perf_counter()
        logger.info("Carregando registros inconsistentes para revalidação detalhada...")

        all_rows = self.sheets.get_all_rows(only_entrada_saida=True)
        inconsistent_rows = [
            r for r in all_rows 
            if r.auditoria.strip() == "Inconsistente" and is_entrada_ou_saida(r.tipo)
        ]
        total_rows = len(inconsistent_rows)

        print(f"\n[REVALIDAÇÃO DE INCONSISTÊNCIAS] Total de linhas: {total_rows}\n", flush=True)

        stats = {
            "total": total_rows,
            "confirmed_now": 0,
            "corrected_now": 0,
            "detailed_errors": 0,
            "errors": 0,
        }

        updates_buffer: List[Dict[str, Any]] = []

        for idx, row in enumerate(inconsistent_rows, start=1):
            t_row = time.perf_counter()
            try:
                # 1. Tenta auditoria completa primeiro (caso agora passe como Confirmado ou Corrigido)
                outcome = self.audit_row(row)
                if outcome.confirmed:
                    stats["confirmed_now"] += 1
                    aud_text = "Confirmado"
                    new_doc = None
                    new_desc = None
                    status_str = None
                elif outcome.corrected:
                    stats["corrected_now"] += 1
                    aud_text = "Confirmado"
                    new_doc = outcome.new_doc
                    new_desc = outcome.new_desc
                    status_str = None
                else:
                    stats["detailed_errors"] += 1
                    aud_text = self.get_detailed_inconsistency_message(row)
                    new_doc = None
                    new_desc = None

                updates_buffer.append({
                    "row_idx": row.row_number,
                    "auditoria": aud_text,
                    "new_doc": new_doc,
                    "new_desc": new_desc,
                    "dados_doc": outcome.dados_doc if outcome.dados_doc and outcome.dados_doc != row.dados_doc else None,
                })

                elapsed_ms = int((time.perf_counter() - t_row) * 1000)
                logger.debug(f"Linha {row.row_number} revalidada em {elapsed_ms}ms -> {aud_text}")

            except Exception as e:
                stats["errors"] += 1
                logger.exception(f"Erro na revalidação da linha {row.row_number}: {e}")
                updates_buffer.append({
                    "row_idx": row.row_number,
                    "auditoria": f"Erro técnico: {type(e).__name__}: {e}"[:450],
                })

            if update_sheet and len(updates_buffer) >= batch_size:
                self.sheets.batch_update_audit_records(updates_buffer)
                updates_buffer.clear()

            if idx % 10 == 0 or idx == total_rows:
                pct = (idx / total_rows) * 100 if total_rows > 0 else 100
                print(
                    f"Progresso: {idx}/{total_rows} ({pct:.1f}%) | "
                    f"Confirmados: {stats['confirmed_now']} | Corrigidos: {stats['corrected_now']} | "
                    f"Erros detalhados: {stats['detailed_errors']}",
                    flush=True,
                )

        if update_sheet and updates_buffer:
            self.sheets.batch_update_audit_records(updates_buffer)
            updates_buffer.clear()

        total_elapsed = time.perf_counter() - t0
        stats["total_elapsed_sec"] = round(total_elapsed, 2)

        print("\n" + "=" * 70)
        print("RESUMO DA REVALIDAÇÃO DE INCONSISTÊNCIAS")
        print("=" * 70)
        print(f"Total revalidado:           {stats['total']}")
        print(f"Passaram para Confirmado:   {stats['confirmed_now']}")
        print(f"Passaram para Corrigido:    {stats['corrected_now']}")
        print(f"Atualizados com Erro Real:  {stats['detailed_errors']}")
        print(f"Tempo total:                {stats['total_elapsed_sec']} segundos")
        print("=" * 70 + "\n")

        return stats

    def audit_row_cascade(
        self,
        row: ContaOrdemRow,
        date_batch_items: Optional[List[SomaSearchResult]] = None,
        used_soma_codes: Optional[set[str]] = None,
        origin_doc: Optional[str] = None,
    ) -> CascadeAuditOutcome:
        """
        Hierarquia de Auditoria e Reconciliação em 4 Níveis:
        Nível 1: Validação Direta por Código (DOC. SOMA)
        Nível 2: Reconciliação por Lote de Datas (Date-Batch Allocation 1-para-1)
        Nível 3: Reconciliação Semântica e Descritiva (Normalização textual & sufixos Nxxx)
        Nível 4: Confronto com a Fonte de Origem (ID_INTERNO em T_EXTRATO, VC_VENDAS, etc.)
        """
        if used_soma_codes is None:
            used_soma_codes = set()

        tipo_str = norm_basic(row.tipo.value if row.tipo else "")
        doc_str = normalize_document_value(row.doc_soma)
        clean_val = clean_amount_for_comparison(row.importancia)
        desc_str = norm_basic(row.descricao_soma or row.descricao)

        # Fast-path: Movimentações Internas (Transferências, MVV e Cartão Consolidado)
        if tipo_str in ("transferencia", "mvv") or doc_str.lower() in ("transferido", "mvv"):
            return CascadeAuditOutcome(
                confirmed=True,
                level_resolved=1,
                auditoria="Confirmado",
                notes="Transferência Interna / MVV",
            )

        if doc_str.upper() == "PAGTO CARTAO" or tipo_str == "cartao" or "pag.cartao" in desc_str:
            return CascadeAuditOutcome(
                confirmed=True,
                level_resolved=1,
                auditoria="Confirmado",
                notes="Pagamento de Cartão Consolidado",
            )

        # Mapear itens da data
        soma_items_on_date = date_batch_items or []
        soma_codes_on_date = {it.codigo: it for it in soma_items_on_date}

        # -------------------------------------------------------------
        # NÍVEL 1: Checagem Direta por Código (DOC. SOMA)
        # -------------------------------------------------------------
        divergent_val_found = None
        if doc_str.isdigit():
            target_item: Optional[SomaSearchResult] = None
            if doc_str in soma_codes_on_date:
                target_item = soma_codes_on_date[doc_str]
            elif self.settings and self.http:
                target_item = self.search_by_codigo(doc_str)

            if target_item:
                site_val = clean_amount_for_comparison(target_item.valor)
                if site_val == clean_val:
                    used_soma_codes.add(doc_str)
                    return CascadeAuditOutcome(
                        confirmed=True,
                        level_resolved=1,
                        auditoria="Confirmado",
                        new_doc=doc_str,
                        new_desc=target_item.descricao,
                        notes="DOC direto conferido com sucesso",
                    )
                else:
                    divergent_val_found = target_item.valor

        # -------------------------------------------------------------
        # NÍVEL 2: Reconciliação por Lote de Datas (Date-Batch Matching)
        # -------------------------------------------------------------
        available_matches = [
            it for it in soma_items_on_date
            if it.codigo not in used_soma_codes and clean_amount_for_comparison(it.valor) == clean_val
        ]

        if len(available_matches) == 1:
            matched = available_matches[0]
            used_soma_codes.add(matched.codigo)
            is_corrigido = (doc_str != matched.codigo)
            return CascadeAuditOutcome(
                confirmed=True,
                corrected=is_corrigido,
                level_resolved=2,
                auditoria="Confirmado",
                new_doc=matched.codigo,
                new_desc=matched.descricao,
                notes="DOC alocado 1-para-1 por Lote de Data",
            )

        # Se múltiplos matches de mesmo valor, desempata pelo Nível 3 (Semântica)
        if len(available_matches) > 1:
            # -------------------------------------------------------------
            # NÍVEL 3: Análise Semântica e Descritiva
            # -------------------------------------------------------------
            base_sheet = norm_basic(strip_suffix_n(row.descricao))
            best_cand = None
            for cand in available_matches:
                base_cand = norm_basic(strip_suffix_n(cand.descricao))
                if base_sheet in base_cand or base_cand in base_sheet:
                    best_cand = cand
                    break
            if not best_cand:
                best_cand = available_matches[0]

            used_soma_codes.add(best_cand.codigo)
            is_corrigido = (doc_str != best_cand.codigo)
            return CascadeAuditOutcome(
                confirmed=True,
                corrected=is_corrigido,
                level_resolved=3,
                auditoria="Confirmado",
                new_doc=best_cand.codigo,
                new_desc=best_cand.descricao,
                notes="DOC alocado por proximidade semântica no lote",
            )

        # -------------------------------------------------------------
        # NÍVEL 4: Confronto com a Fonte de Origem (ID_INTERNO)
        # -------------------------------------------------------------
        if origin_doc is not None and not origin_doc.strip():
            return CascadeAuditOutcome(
                confirmed=False,
                level_resolved=4,
                auditoria="Pendente lançamento SOMA",
                notes="Origem sem DOC cadastrado",
            )

        if divergent_val_found:
            return CascadeAuditOutcome(
                confirmed=False,
                level_resolved=1,
                auditoria=f"Valor divergente: site={divergent_val_found} != sheet={row.importancia}",
                notes="DOC existe mas com valor diferente e sem match no lote",
            )

        if doc_str.isdigit():
            return CascadeAuditOutcome(
                confirmed=False,
                level_resolved=1,
                auditoria=f"Código {doc_str} não existe no SOMA",
                notes="DOC não encontrado no SOMA e sem substituto na data",
            )

        return CascadeAuditOutcome(
            confirmed=False,
            level_resolved=4,
            auditoria="Pendente lançamento SOMA",
            notes="Sem DOC e sem correspondência na data",
        )

