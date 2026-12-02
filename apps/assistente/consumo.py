"""Consumo do assistente de IA por escola e por mês (só administrador do sistema): base para precificar o módulo."""
import csv
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.utils import timezone
from django.views.generic import TemplateView

from .models import ConfiguracaoIA, UsoMensal

MILHAO = Decimal(1_000_000)
LIMITE_PRECO = Decimal("100000")


def _decimal(texto, padrao=None):
    """Número digitado (aceita vírgula). Inválido, negativo ou gigante vira `padrao`."""
    try:
        v = Decimal(str(texto or "").strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return padrao
    return v if v.is_finite() and 0 <= v <= LIMITE_PRECO else padrao


def _mes(texto):
    try:
        ano, mes = str(texto or "").split("-")
        return date(int(ano), int(mes), 1)
    except (ValueError, TypeError):
        return timezone.localdate().replace(day=1)


def _custo(entrada, saida, preco_ent, preco_sai, cambio):
    if preco_ent is None or preco_sai is None:
        return None
    usd = Decimal(entrada) / MILHAO * preco_ent + Decimal(saida) / MILHAO * preco_sai
    return (usd * (cambio if cambio is not None else Decimal(1))).quantize(Decimal("0.01"))


def linhas_do_mes(mes, preco_ent=None, preco_sai=None, cambio=None):
    """Uma linha por escola com o assistente contratado ou com uso no mês."""
    usos = {u.instituicao_id: u for u in UsoMensal.objects.filter(mes=mes).select_related("instituicao")}
    cfgs = {c.instituicao_id: c for c in ConfiguracaoIA.objects.select_related("instituicao")}
    linhas = []
    for pk in set(usos) | {i for i, c in cfgs.items() if c.habilitada}:
        uso, cfg = usos.get(pk), cfgs.get(pk)
        escola = uso.instituicao if uso else cfg.instituicao
        ent, sai = (uso.tokens_entrada, uso.tokens_saida) if uso else (0, 0)
        limite = cfg.limite_mensal_tokens if cfg else 0
        linhas.append({
            "escola": escola, "habilitada": bool(cfg and cfg.habilitada), "ativa": bool(cfg and cfg.ativa),
            "modelo": cfg.get_modelo_display() if cfg else "—",
            "perguntas": uso.perguntas if uso else 0, "entrada": ent, "saida": sai, "total": ent + sai,
            "limite": limite, "percentual": round((ent + sai) * 100 / limite) if limite else None,
            "custo": _custo(ent, sai, preco_ent, preco_sai, cambio)})
    linhas.sort(key=lambda r: (-r["total"], r["escola"].nome.lower()))
    return linhas


def historico(preco_ent=None, preco_sai=None, cambio=None, meses=12):
    por_mes = {}
    for u in UsoMensal.objects.order_by("-mes"):
        m = por_mes.setdefault(u.mes, {"mes": u.mes, "escolas": 0, "perguntas": 0, "entrada": 0, "saida": 0})
        m["escolas"] += 1
        m["perguntas"] += u.perguntas
        m["entrada"] += u.tokens_entrada
        m["saida"] += u.tokens_saida
    lista = sorted(por_mes.values(), key=lambda m: m["mes"], reverse=True)[:meses]
    for m in lista:
        m["total"] = m["entrada"] + m["saida"]
        m["custo"] = _custo(m["entrada"], m["saida"], preco_ent, preco_sai, cambio)
    return lista


class ConsumoView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "assistente/consumo.html"

    def test_func(self):
        return self.request.user.is_superuser and self.request.user.is_active

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied
        return super().handle_no_permission()

    def _parametros(self):
        g = self.request.GET
        return (_mes(g.get("mes")), _decimal(g.get("preco_entrada")), _decimal(g.get("preco_saida")),
                _decimal(g.get("cambio")))

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        mes, pe, ps, cambio = self._parametros()
        linhas = linhas_do_mes(mes, pe, ps, cambio)
        soma = lambda k: sum(r[k] for r in linhas)  # noqa: E731
        ctx.update(
            mes=mes, mes_valor=mes.strftime("%Y-%m"), linhas=linhas, historico=historico(pe, ps, cambio),
            preco_entrada=self.request.GET.get("preco_entrada", ""), preco_saida=self.request.GET.get("preco_saida", ""),
            cambio=self.request.GET.get("cambio", ""), com_custo=pe is not None and ps is not None,
            totais={"perguntas": soma("perguntas"), "entrada": soma("entrada"), "saida": soma("saida"),
                    "total": soma("total"),
                    "custo": _custo(soma("entrada"), soma("saida"), pe, ps, cambio)})
        return ctx

    def render_to_response(self, context, **kw):
        if self.request.GET.get("formato") != "csv":
            return super().render_to_response(context, **kw)
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="consumo-ia-{context["mes_valor"]}.csv"'
        resp.write("﻿")
        w = csv.writer(resp, delimiter=";")
        w.writerow(["Escola", "Modelo", "Perguntas", "Tokens de entrada", "Tokens de saída", "Total de tokens",
                    "Limite mensal", "% do limite", "Custo estimado (R$)"])
        for r in context["linhas"]:
            w.writerow([_seguro_csv(r["escola"].nome), r["modelo"], r["perguntas"], r["entrada"], r["saida"], r["total"],
                        r["limite"] or "sem limite", r["percentual"] if r["percentual"] is not None else "",
                        str(r["custo"]).replace(".", ",") if r["custo"] is not None else ""])
        return resp


def _seguro_csv(texto):
    """Evita injeção de fórmula ao abrir o CSV no Excel."""
    t = str(texto)
    return "'" + t if t[:1] in ("=", "+", "-", "@", "\t", "\r") else t
