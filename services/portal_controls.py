"""Leitura estrita dos controlos financeiros do SOMA, sem depender da ordem dos atributos."""
from html.parser import HTMLParser
import re

from domain.models import norm_basic


def checked_html(response):
    if not 200 <= response.status_code < 300 or getattr(response, "history", ()):
        raise ValueError(f"SOMA: HTTP {response.status_code} ou redirecionamento inesperado")
    body = response.text
    if not body.strip() or re.search(r"""type\s*=\s*['"]?password\b|acesso negado|sessão expirada""", body, re.I):
        raise ValueError("SOMA: resposta vazia ou sessão inválida")
    return body


class Controls(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.options = []
        self.select = None
        self.option = None
        self.payments = set()
        self.pending = set()
        self.settled = set()
        self.fields = {}
        self.zero_paid = False
        self.feed(source)
        self.close()
        if self.option is not None or self.select is not None:
            raise ValueError("Catálogo incompleto no SOMA")

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "select":
            self.select = values.get("name", "")
        if tag == "option" and "disabled" not in values:
            self.option = (values.get("value", ""), [])
        if tag == "input":
            self.fields.setdefault(values.get("name"), set()).add(values.get("value", ""))
        classes = set((values.get("class") or "").split())
        if classes & {"pagamentos_check", "exc_baixa", "inst_baixa"}:
            key = values.get("id") or ""
            if not key.isdecimal():
                raise ValueError("Identificador de pagamento inválido")
            if "inst_baixa" in classes:
                self.pending.add(key)
            if "exc_baixa" in classes:
                self.settled.add(key)
            if classes & {"pagamentos_check", "exc_baixa"}:
                self.payments.add(key)

    def handle_data(self, data):
        if self.option is not None:
            self.option[1].append(data)

    def handle_endtag(self, tag):
        if tag == "option" and self.option is not None:
            key, parts = self.option
            if key and key.isdecimal():
                self.options.append((self.select, norm_basic("".join(parts)), key))
            self.option = None
        if tag == "select":
            self.select = None

    def catalog(self, field):
        result = {}
        for name, label, key in self.options:
            if name != field or not label or label.startswith("selecione "):
                continue
            if result.setdefault(label, key) != key:
                raise ValueError(f"Opção ambígua em {field}: {label}")
        if not result:
            raise ValueError(f"Catálogo vazio: {field}")
        return result


def resolve(options, label, *, payment=False):
    target = norm_basic(label)
    if payment and target not in options:
        aliases = {"dinheiro": "dinheiro / pix", "pix": "dinheiro / pix",
                   "transferencia": "transferencia bancaria"}
        target = aliases.get(target, target)
    if target and target in options:
        return options[target]
    if not payment and target:
        # Só aceitar a qualificação de conta corrente quando for inequívoca.
        def current_account(name):
            return re.sub(r"\s*(?:\[conta corrente\]|-\s*(?:cc|conta corrente))$", "", name).strip()

        base = current_account(target)
        matches = {v for k, v in options.items() if base and current_account(k) == base}
        if len(matches) == 1:
            return matches.pop()
    raise ValueError(f"Opção SOMA ausente ou ambígua: {label!r}")


def payment_page(response, doc):
    body = checked_html(response)
    page = Controls(body)
    ids = {x.lstrip("0") for x in page.fields.get("id_fluxo", ()) if x}
    if ids != {doc.lstrip("0")} or not doc.isdecimal():
        raise ValueError("O formulário não confirma o DOC solicitado")
    totals = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, re.I | re.S):
        cells = [norm_basic(re.sub(r"<[^>]*>", " ", cell))
                 for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)]
        if "total pago" in cells:
            amounts = [c for c in cells if c and c != "total pago"]
            totals.append(amounts[0] if len(amounts) == 1 else None)
    page.zero_paid = totals in (["0,00"], ["€ 0,00"], ["0,00 €"])
    if page.pending & page.settled:
        raise ValueError("Baixa com estados contraditórios")
    return page


def rows_or_empty(body):
    """Só uma mensagem explícita do portal permite concluir que não há registos."""
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, re.I | re.S)
    if len(rows) != len(re.findall(r"<tr\b", body, re.I)):
        raise ValueError("Tabela SOMA truncada")
    if norm_basic(body) == "nenhum registro encontrado.":
        return []
    if not rows:
        raise ValueError("Pesquisa SOMA sem tabela ou indicação explícita de ausência")
    return rows
