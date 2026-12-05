"""Pré-matrícula online: link público por escola (configuração) e formulário aberto ao responsável."""
import logging

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import TemplateView

from apps.audit.services import registrar
from apps.core.mixins import AcessoMixin

from .forms import PreMatriculaForm
from .models import LinkPreMatricula
from .services import cadastrar_pre_matricula_com_cobranca

log = logging.getLogger(__name__)

LIMITE_ENVIOS = 5          # pré-matrículas por endereço (IP) ...
JANELA_SEGUNDOS = 60 * 60  # ... por hora
SESSAO_CONCLUIDA = "pre_matricula_concluida"


def url_publica(request, link):
    caminho = reverse("students:pre_matricula_publica", args=[link.token])
    return f"{settings.SITE_URL}{caminho}" if settings.SITE_URL else request.build_absolute_uri(caminho)


class PreMatriculaConfigView(AcessoMixin, TemplateView):
    """Configurações > Pré-matrícula online: copiar, ativar/desativar e renovar o link."""

    permission_required = "students.change_linkprematricula"
    template_name = "students/pre_matricula_config.html"

    def _link(self):
        link, _ = LinkPreMatricula.objects.get_or_create(instituicao=self.instituicao)
        return link

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        link = self._link()
        from .models import Aluno
        ctx.update(link=link, url=url_publica(self.request, link), titulo_padrao=LinkPreMatricula.TITULO_PADRAO,
                   mensagem_padrao=LinkPreMatricula.MENSAGEM_PADRAO,
                   total_pre=Aluno.objects.filter(instituicao=self.instituicao, pre_matricula_online=True).count())
        return ctx

    def post(self, request, *args, **kwargs):
        link = self._link()
        acao = request.POST.get("acao")
        if acao in ("ativar", "desativar"):
            link.ativo = acao == "ativar"
            link.save(update_fields=["ativo", "atualizado_em"])
            texto = "Link ativado." if link.ativo else "Link desativado: o formulário público deixou de funcionar."
            audit = "PRE_MATRICULA_LINK_ATIVADO" if link.ativo else "PRE_MATRICULA_LINK_DESATIVADO"
        elif acao == "mensagem":
            titulo = " ".join(request.POST.get("titulo_conclusao", "").split())
            mensagem = request.POST.get("mensagem_conclusao", "").replace("\r\n", "\n").strip()
            if len(titulo) > 80 or len(mensagem) > 1000:
                messages.error(request, "Título (até 80 caracteres) ou mensagem (até 1000) acima do limite.")
                return redirect("students:pre_matricula_config")
            link.titulo_conclusao, link.mensagem_conclusao = titulo, mensagem
            link.save(update_fields=["titulo_conclusao", "mensagem_conclusao", "atualizado_em"])
            texto = "Mensagem final da pré-matrícula salva." if (titulo or mensagem) else \
                "Mensagem final restaurada para o texto padrão."
            audit = "PRE_MATRICULA_MENSAGEM_ALTERADA"
        elif acao == "renovar":
            link.token = LinkPreMatricula.novo_token()
            link.save(update_fields=["token", "atualizado_em"])
            texto = "Novo link gerado. O endereço anterior deixou de funcionar; divulgue o novo."
            audit = "PRE_MATRICULA_LINK_RENOVADO"
        else:
            return redirect("students:pre_matricula_config")
        registrar(instituicao=self.instituicao, usuario=request.user, acao=audit, entidade="LinkPreMatricula",
                  entidade_id=link.pk, descricao=texto)
        messages.success(request, texto)
        return redirect("students:pre_matricula_config")


def _link_publico(token):
    link = get_object_or_404(LinkPreMatricula.objects.select_related("instituicao"), token=token, ativo=True,
                             instituicao__ativa=True)
    if not link.instituicao.tem_modulo("prematricula"):  # módulo não contratado: o link público deixa de existir
        raise Http404
    return link


def _ip(request):
    """IP do visitante. Atrás de proxy reverso (nginx etc.), ligue DJANGO_CONFIAR_PROXY: usa o último endereço
    de X-Forwarded-For (o que o seu proxy acrescentou), que o visitante não consegue forjar."""
    if getattr(settings, "PRE_MATRICULA_CONFIAR_PROXY", False):
        encaminhado = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if encaminhado:
            return encaminhado.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR", "")


class PreMatriculaPublicaView(View):
    """Formulário aberto (sem login). Cria o aluno como "Pré-matrícula online" na escola dona do link."""

    template = "students/pre_matricula_publica.html"

    def _render(self, request, link, form, status=200):
        cpf_dup = PreMatriculaForm.MSG_CPF_DUPLICADO in form.errors.get("cpf", [])
        opcoes = form.opcoes_turma_plano() if form.tem_cobranca_na_pre_matricula else None
        resp = render(request, self.template, {"escola": link.instituicao, "form": form, "cpf_duplicado": cpf_dup,
                                               "opcoes_turma_plano": opcoes}, status=status)
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    def get(self, request, token):
        link = _link_publico(token)
        return self._render(request, link, PreMatriculaForm(instituicao=link.instituicao))

    def post(self, request, token):
        link = _link_publico(token)
        escola = link.instituicao
        form = PreMatriculaForm(request.POST, instituicao=escola)
        if request.POST.get("contato_alternativo"):  # robô preencheu a isca: finge sucesso e não grava nada
            return redirect("students:pre_matricula_concluida", token=token)
        chave = f"premat:{_ip(request)}"
        if cache.get(chave, 0) >= LIMITE_ENVIOS:
            form.add_error(None, "Muitos envios deste endereço em pouco tempo. Tente novamente mais tarde "
                                 "ou procure o colégio.")
            return self._render(request, link, form, status=429)
        if not form.is_valid():
            return self._render(request, link, form)
        try:
            aluno, parcela = cadastrar_pre_matricula_com_cobranca(form=form, instituicao=escola)
        except IntegrityError:  # CPF cadastrado por outra requisição ao mesmo tempo
            form.add_error("cpf", PreMatriculaForm.MSG_CPF_DUPLICADO)
            return self._render(request, link, form)
        except ValidationError as exc:  # p.ex. turma sem vagas: nada foi gravado
            form.add_error("turma" if "turma" in form.fields else None, exc.messages[0])
            return self._render(request, link, form)
        _liberar_acesso_ao_portal(request, aluno, form)
        try:
            cache.add(chave, 0, JANELA_SEGUNDOS)
            cache.incr(chave)
        except ValueError:
            cache.set(chave, 1, JANELA_SEGUNDOS)
        dados = {"codigo": aluno.codigo, "nome": aluno.nome}
        if parcela is not None:
            cob = _cobranca_da_parcela(parcela)
            dados.update(parcela_id=parcela.pk, cobranca_token=str(cob.token) if cob else "")
        request.session[SESSAO_CONCLUIDA] = dados
        return redirect("students:pre_matricula_concluida", token=token)


def _liberar_acesso_ao_portal(request, aluno, form):
    """Depois do cadastro concluído: acesso ao Portal do Responsável + e-mail. Qualquer falha aqui é registrada e
    ignorada: o cadastro da família nunca é desfeito nem exige novo preenchimento."""
    try:
        from apps.portal.services import acesso_na_pre_matricula
        acesso_na_pre_matricula(aluno, email_informado=form.cleaned_data.get("resp_email") or "", request=request)
    except Exception as exc:  # noqa: BLE001
        log.warning("Pré-matrícula %s: acesso ao portal não preparado (%s)", aluno.pk, type(exc).__name__)


def _cobranca_da_parcela(parcela):
    """Boleto vigente da parcela para mostrar ao responsável (cobrança com erro ou cancelada não é exibida)."""
    from apps.billing.models import Cobranca
    return (Cobranca.objects.filter(parcela=parcela, status__in=[Cobranca.Status.PENDENTE, Cobranca.Status.PAGA])
            .order_by("-criado_em").first())


def _painel_de_pagamento(parcela, cobranca):
    """Dados da 1ª parcela da pré-matrícula para a página pública: valor, vencimento, situação e como pagar."""
    from apps.enrollments.models import Matricula
    from apps.finance.models import Parcela

    m = parcela.matricula
    if parcela.status == Parcela.Status.QUITADA:
        estado = "MATRICULADO" if m.status == Matricula.Status.ATIVA else "PAGO"
    elif parcela.status == Parcela.Status.CANCELADA or m.status == Matricula.Status.CANCELADA:
        estado = "CANCELADO"
    else:
        estado = "AGUARDANDO"
    return {"parcela": parcela, "cobranca": cobranca, "estado": estado,
            "valor": parcela.valor_devido - parcela.valor_pago if estado == "AGUARDANDO" else parcela.valor_devido}


def _resposta_publica(request, template, contexto):
    resp = render(request, template, contexto)
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


class PreMatriculaConcluidaView(View):
    def get(self, request, token):
        from apps.finance.models import Parcela

        link = _link_publico(token)
        dados = request.session.get(SESSAO_CONCLUIDA)
        pagamento = None
        if dados and dados.get("parcela_id"):  # mantém na sessão: o responsável pode atualizar a página para acompanhar
            parcela = (Parcela.objects.select_related("matricula")
                       .filter(pk=dados["parcela_id"], instituicao=link.instituicao).first())
            if parcela is not None:
                pagamento = _painel_de_pagamento(parcela, _cobranca_da_parcela(parcela))
        else:
            request.session.pop(SESSAO_CONCLUIDA, None)
        titulo, mensagem = link.textos_conclusao(dados)
        return _resposta_publica(request, "students/pre_matricula_concluida.html",
                                 {"escola": link.instituicao, "dados": dados, "titulo": titulo, "mensagem": mensagem,
                                  "pagamento": pagamento, "token": token})


class PreMatriculaPagamentoView(View):
    """Acompanhamento da cobrança da 1ª parcela, sem login: o endereço leva o código aleatório do boleto."""

    def get(self, request, token, cobranca):
        from apps.billing.models import Cobranca

        link = _link_publico(token)
        cob = get_object_or_404(Cobranca.objects.select_related("parcela__matricula", "parcela__aluno"),
                                token=cobranca, instituicao=link.instituicao, eh_teste=False,
                                parcela__matricula__pre_matricula_online=True)
        return _resposta_publica(request, "students/pre_matricula_pagamento.html",
                                 {"escola": link.instituicao, "aluno": cob.parcela.aluno,
                                  "pagamento": _painel_de_pagamento(cob.parcela, cob)})
