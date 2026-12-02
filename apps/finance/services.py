"""Serviços financeiros: geração de parcelas, ajustes, recebimentos e estornos.

Regras críticas ficam aqui (e em constraints de banco), nunca em views/templates.
Valores monetários usam Decimal com arredondamento ROUND_HALF_UP; nunca float.
"""
import calendar
import logging
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.services import registrar
from apps.core.numbering import gerar_numero_recebimento
from apps.core.tenancy import login_do_usuario
from apps.core.tenant import verificar_escola

from .models import (ZERO, AjusteParcela, Desconto, DescontoAplicado, DescontoParcela, AlocacaoRecebimento, ContratoFinanceiro, Estorno, Parcela,
                     PlanoFinanceiro, Recebimento)

CENTAVO = Decimal("0.01")
log = logging.getLogger(__name__)


def q2(valor):
    try:
        return Decimal(valor).quantize(CENTAVO, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Valor monetário inválido.")


def parse_valor(valor):
    """Converte texto/Decimal para Decimal com no máximo 2 casas (sem arredondar silenciosamente)."""
    if isinstance(valor, str):
        valor = valor.strip().replace("R$", "").strip()
        if "," in valor:  # formato brasileiro 1.234,56
            valor = valor.replace(".", "").replace(",", ".")
    try:
        d = Decimal(valor)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Valor monetário inválido.")
    if not d.is_finite():
        raise ValidationError("Valor monetário inválido.")
    if d != d.quantize(CENTAVO):
        raise ValidationError("Use no máximo duas casas decimais.")
    return d.quantize(CENTAVO)


def somar_meses(base, meses, dia):
    """Data no mês (base + meses) com o dia pedido, limitado ao último dia do mês."""
    total = base.year * 12 + (base.month - 1) + meses
    ano, mes = divmod(total, 12)
    mes += 1
    return date(ano, mes, min(dia, calendar.monthrange(ano, mes)[1]))


def calcular_cronograma(*, valor_total, quantidade, data_primeira, dia_vencimento, desconto_percentual=ZERO):
    """Prévia/geração das parcelas. A diferença de centavos fica na última parcela."""
    valor_total = q2(valor_total)
    base = (valor_total / quantidade).quantize(CENTAVO, rounding=ROUND_DOWN)
    itens = []
    acumulado = ZERO
    for n in range(1, quantidade + 1):
        original = base if n < quantidade else valor_total - acumulado
        acumulado += original
        desconto = q2(original * Decimal(desconto_percentual) / Decimal(100))
        vencimento = data_primeira if n == 1 else somar_meses(data_primeira, n - 1, dia_vencimento)
        itens.append({"numero": n, "vencimento": vencimento, "valor_original": original,
                      "desconto": desconto, "valor_devido": original - desconto})
    return itens



def _aplicar_descontos_ao_cronograma(itens, descontos):
    """Acrescenta a cada item os descontos (qualquer objeto com tipo, valor e dia_limite): detalhe em `descontos`."""
    for it in itens:
        it["descontos"] = []
        restante = it["valor_original"] - it["desconto"]
        for d in descontos:
            v = min(valor_do_desconto(d, it["valor_original"]), restante)
            restante -= v
            it["descontos"].append({"desconto": d, "valor": v, "limite": limite_do_desconto(d.dia_limite, it["vencimento"])})
            it["desconto"] += v
        it["valor_devido"] = it["valor_original"] - it["desconto"]
    return itens


def cronograma_do_plano(plano, descontos=(), vencimento_primeira=None):
    """Parcelas do plano. `descontos` (catálogo) entram em cada parcela; cada item traz o detalhe em `descontos`.

    `vencimento_primeira` troca só o vencimento da 1ª parcela (pré-matrícula); as demais seguem o plano."""
    itens = calcular_cronograma(
        valor_total=plano.valor_total, quantidade=plano.quantidade_parcelas,
        data_primeira=plano.data_primeira_parcela, dia_vencimento=plano.dia_vencimento,
        desconto_percentual=plano.desconto_padrao_percentual)  # legado: planos antigos podem ter %, o formulário não oferece mais
    if vencimento_primeira:
        itens[0]["vencimento"] = vencimento_primeira
    return _aplicar_descontos_ao_cronograma(itens, descontos)


# --------------------------------------------------------------------------- catálogo de descontos
def valor_do_desconto(d, original):
    """Desconto sobre UMA parcela: percentual da parcela ou valor nominal fixo."""
    v = q2(original * d.valor / Decimal(100)) if d.tipo == Desconto.Tipo.PERCENTUAL else q2(d.valor)
    return min(v, original)


def limite_do_desconto(dia, vencimento):
    """Data limite no mês do vencimento (dia 31 em mês curto vira o último dia). Sem dia: None (vale até o vencimento)."""
    if not dia:
        return None
    return date(vencimento.year, vencimento.month, min(dia, calendar.monthrange(vencimento.year, vencimento.month)[1]))


def descontos_automaticos(instituicao):
    return list(Desconto.objects.filter(instituicao=instituicao, ativo=True, todos_os_planos=True).order_by("nome"))


def validar_combinacao(descontos):
    """Desconto não acumulativo só vale sozinho: com qualquer outro, a combinação é recusada."""
    lista = list(descontos)
    if len(lista) > 1:
        for d in lista:
            if not d.acumulativo:
                raise ValidationError(f"O desconto «{d.nome}» não é acumulativo e não pode ser usado junto com outro desconto.")


def descontos_da_cobranca(instituicao, escolhidos=()):
    """Automáticos (todos os planos) + escolhidos na cobrança, sem repetir, já validados."""
    auto = descontos_automaticos(instituicao)
    ids = {d.pk for d in auto}
    extras = []
    for d in escolhidos or ():
        if d.instituicao_id != instituicao.pk:
            raise ValidationError("Desconto de outra instituição.")
        if not d.ativo:
            raise ValidationError(f"O desconto «{d.nome}» está inativo.")
        if d.pk not in ids:
            ids.add(d.pk)
            extras.append(d)
    todos = auto + extras
    validar_combinacao(todos)
    return todos


def _soma_perdida(p, hoje, via_boleto=False):
    """Soma dos descontos condicionais que já não valem (data limite vencida ou, no boleto, não incluídos nele)."""
    total = ZERO
    for i in p.descontos_condicionais.all():
        if i.expirado:
            continue
        if i.limite_efetivo < hoje or (via_boleto and i.limite and i.limite < p.vencimento):
            total += i.valor
    return total


def desconto_vigente(p, hoje=None):
    """Desconto que vale na data (sem gravar nada)."""
    return p.desconto - _soma_perdida(p, hoje or timezone.localdate())


def desconto_do_boleto(p, hoje=None):
    """Desconto que o boleto leva. Boleto não aceita desconto com data anterior ao vencimento: esses ficam de fora."""
    hoje = hoje or timezone.localdate()
    if p.vencimento >= hoje:
        fora = sum((i.valor for i in p.descontos_condicionais.all() if not i.expirado and i.limite and i.limite < p.vencimento), ZERO)
        return p.desconto - fora
    return desconto_vigente(p, hoje)


def expirar_descontos(p, usuario, hoje, via_boleto=False):
    """Grava a perda dos descontos que já não valem (o valor devido sobe). Chamar com a parcela travada."""
    itens = [i for i in p.descontos_condicionais.all() if not i.expirado and (
        i.limite_efetivo < hoje or (via_boleto and i.limite and i.limite < p.vencimento))]
    if not itens:
        return False
    anterior, devido_antes = p.desconto, p.valor_devido
    for i in itens:
        i.expirado = True
        i.save(update_fields=["expirado"])
        p.desconto -= i.valor
    p.recalcular_valor_devido()
    p.save(update_fields=["desconto", "valor_devido"])
    nomes = ", ".join(sorted({i.nome for i in itens}))
    _registrar_ajuste(p, usuario, "DESC_EXPIRADO", anterior, p.desconto, devido_antes, f"Desconto fora do prazo: {nomes}")
    return True


# --------------------------------------------------------------------------- status

def recalcular_status(parcela):
    """Atualiza situação/quitação a partir de valor_pago e valor_devido."""
    if parcela.status == Parcela.Status.CANCELADA:
        return
    if parcela.valor_pago >= parcela.valor_devido:
        parcela.status = Parcela.Status.QUITADA
        parcela.quitacao = parcela.quitacao or timezone.localdate()
    elif parcela.valor_pago > 0:
        parcela.status = Parcela.Status.PARCIAL
        parcela.quitacao = None
    else:
        parcela.status = Parcela.Status.ABERTA
        parcela.quitacao = None


# --------------------------------------------------------------------------- contratação

@transaction.atomic
def contratar_plano(*, matricula, plano, responsavel, usuario, descontos=(), somente_primeira=False,
                    vencimento_primeira=None):
    """Gera as parcelas da matrícula a partir do plano. Idempotente: uma matrícula tem um único contrato.

    `somente_primeira` (pré-matrícula online): gera só a 1ª parcela; as demais saem depois, no mesmo contrato,
    por `gerar_parcelas_restantes`."""
    from apps.enrollments.models import Matricula

    mat = Matricula.objects.select_for_update().select_related("aluno", "instituicao").get(pk=matricula.pk)
    inst = mat.instituicao
    if plano.instituicao_id != inst.pk or responsavel.instituicao_id != inst.pk:
        raise ValidationError("Plano ou responsável de outra instituição.")
    if plano.situacao != PlanoFinanceiro.Situacao.ATIVO:
        raise ValidationError("O plano financeiro não está ativo.")
    if plano.turma_id != mat.turma_id:
        raise ValidationError("O plano não pertence à turma da matrícula.")
    if mat.status not in (Matricula.Status.PENDENTE, Matricula.Status.ATIVA):
        raise ValidationError("A matrícula não está vigente.")
    if not responsavel.ativo:
        raise ValidationError("O responsável financeiro está inativo.")
    if ContratoFinanceiro.objects.filter(matricula=mat).exists():
        raise ValidationError("Esta matrícula já possui cobranças geradas.")
    aplicar_descontos = descontos_da_cobranca(inst, descontos)
    auto_ids = {d.pk for d in descontos_automaticos(inst)}

    try:
        with transaction.atomic():
            contrato = ContratoFinanceiro.objects.create(
                instituicao=inst, matricula=mat, plano=plano, responsavel=responsavel, plano_nome=plano.nome,
                valor_total=plano.valor_total, quantidade_parcelas=plano.quantidade_parcelas,
                desconto_padrao_percentual=plano.desconto_padrao_percentual,
                data_primeira_parcela=plano.data_primeira_parcela, dia_vencimento=plano.dia_vencimento,
                aplicar_encargos=plano.aplicar_encargos, multa_percentual=plano.multa_percentual,
                juros_mensal_percentual=plano.juros_mensal_percentual, criado_por=usuario)
    except IntegrityError as exc:
        raise ValidationError("Esta matrícula já possui cobranças geradas.") from exc

    hoje = timezone.localdate()
    parcelas = []
    cronograma = cronograma_do_plano(plano, aplicar_descontos, vencimento_primeira if somente_primeira else None)
    if somente_primeira:
        cronograma = cronograma[:1]
    for it in cronograma:
        parcelas.append(Parcela(
            instituicao=inst, aluno=mat.aluno, matricula=mat, contrato=contrato, responsavel=responsavel,
            numero=it["numero"], descricao=f"{plano.nome} — parcela {it['numero']}/{plano.quantidade_parcelas}",
            valor_original=it["valor_original"], desconto=it["desconto"], acrescimo=ZERO,
            valor_devido=it["valor_devido"], emissao=hoje, vencimento=it["vencimento"]))
    for p in parcelas:  # bulk_create não dispara o gatilho de isolamento por escola
        verificar_escola(p)
    Parcela.objects.bulk_create(parcelas)
    if aplicar_descontos:
        salvas = {p.numero: p for p in Parcela.objects.filter(contrato=contrato)}
        for d in aplicar_descontos:
            ap = DescontoAplicado.objects.create(
                contrato=contrato, desconto=d, nome=d.nome, tipo=d.tipo, valor=d.valor, dia_limite=d.dia_limite,
                acumulativo=d.acumulativo, automatico=d.pk in auto_ids)
            for it in cronograma:
                det = next(x for x in it["descontos"] if x["desconto"].pk == d.pk)
                if det["valor"] > 0:
                    DescontoParcela.objects.create(parcela=salvas[it["numero"]], aplicado=ap, nome=d.nome,
                                                   valor=det["valor"], limite=det["limite"])
    registrar(instituicao=inst, usuario=usuario, acao="PARCELAS_GERADAS", entidade="ContratoFinanceiro",
              entidade_id=contrato.pk, aluno_id=mat.aluno_id, descricao=f"{len(parcelas)} parcelas geradas",
              dados={"plano_id": plano.pk, "matricula_id": mat.pk, "responsavel_id": responsavel.pk,
                     "quantidade": len(parcelas), "valor_total": plano.valor_total,
                     "somente_primeira": somente_primeira,
                     "descontos": [d.nome for d in aplicar_descontos]})
    from apps.billing import hooks  # registra os boletos no banco (somente se a cobrança bancária estiver ativa)
    hooks.parcelas_geradas(contrato, usuario)
    return contrato


@transaction.atomic
def matricular_com_cobranca(*, aluno, turma, usuario, plano=None, responsavel=None, data_ingresso=None,
                            sem_cobranca=False, descontos=()):
    """Fluxo completo: cria a matrícula e (se houver plano) as parcelas, em uma única transação."""
    from apps.enrollments.services import criar_matricula

    from apps.core.models import ConfiguracaoGeral

    planos = PlanoFinanceiro.objects.filter(turma=turma, situacao=PlanoFinanceiro.Situacao.ATIVO)
    if "financeiro" not in (turma.instituicao.modulos or []):
        planos = planos.none()  # escola sem o módulo financeiro matricula sem planos
    if plano is None and planos.exists():
        exigir = ConfiguracaoGeral.objects.filter(instituicao=turma.instituicao_id,
                                                  exigir_plano_na_matricula=True).exists()
        if exigir:
            raise ValidationError("A instituição exige a escolha de um plano financeiro nesta turma.")
        if not sem_cobranca:
            raise ValidationError("Esta turma possui planos financeiros ativos: escolha um plano ou "
                                  "conclua a matrícula sem cobranças (exige permissão).")
    if plano is not None and responsavel is None:
        raise ValidationError("Informe o responsável financeiro.")
    matricula = criar_matricula(aluno=aluno, turma=turma, usuario=usuario, data_ingresso=data_ingresso)
    contrato = None
    if plano is not None:
        contrato = contratar_plano(matricula=matricula, plano=plano, responsavel=responsavel, usuario=usuario,
                                   descontos=descontos)
    return matricula, contrato


# --------------------------------------------------------------------------- pré-matrícula online com cobrança da 1ª parcela
PRAZO_PRIMEIRA_PARCELA_DIAS = 3


def vencimento_da_primeira_pre_matricula(plano, hoje=None):
    """Vencimento da 1ª parcela cobrada na pré-matrícula: a data do plano, ou hoje + 3 dias se ela já passou
    (o boleto não pode nascer vencido). As demais parcelas mantêm as datas originais do plano."""
    hoje = hoje or timezone.localdate()
    if plano.data_primeira_parcela >= hoje:
        return plano.data_primeira_parcela
    return hoje + timedelta(days=PRAZO_PRIMEIRA_PARCELA_DIAS)


def planos_da_pre_matricula(instituicao):
    """Planos ativos que cobram a 1ª parcela na pré-matrícula (turmas oficiais ainda abertas; módulo financeiro ligado)."""
    if "financeiro" not in (instituicao.modulos or []):
        return PlanoFinanceiro.objects.none()
    return (PlanoFinanceiro.objects
            .filter(instituicao=instituicao, situacao=PlanoFinanceiro.Situacao.ATIVO,
                    cobrar_primeira_parcela_na_pre_matricula=True, turma__tipo="OFICIAL",
                    turma__situacao__in=["PLANEJADA", "ATIVA"], turma__ano_letivo__isnull=False,
                    turma__serie_ofertada__isnull=False)
            .select_related("turma__ano_letivo", "turma__serie_ofertada__serie_referencia")
            .order_by("turma__nome", "nome"))


@transaction.atomic
def iniciar_pre_matricula_com_cobranca(*, aluno, turma, plano, responsavel, hoje=None):
    """Pré-matrícula online com cobrança antecipada: matrícula PENDENTE na turma do plano, contrato e SÓ a 1ª parcela.

    Atômico: se algo falhar (p.ex. turma sem vagas), nada é gravado. A configuração "matricular automaticamente"
    é copiada para a matrícula agora; mudá-la depois não altera este processo."""
    from apps.core.models import ConfiguracaoGeral
    from apps.enrollments.services import criar_matricula

    inst = aluno.instituicao
    if not planos_da_pre_matricula(inst).filter(pk=plano.pk, turma=turma).exists():
        raise ValidationError("O plano escolhido não está disponível para pré-matrícula.")
    efetivar = ConfiguracaoGeral.objects.filter(instituicao=inst, matricular_apos_primeira_parcela=True).exists()
    matricula = criar_matricula(aluno=aluno, turma=turma, usuario=None, pendente=True, pre_matricula_online=True,
                                efetivar_ao_pagar=efetivar)
    contrato = contratar_plano(matricula=matricula, plano=plano, responsavel=responsavel, usuario=None,
                               somente_primeira=True,
                               vencimento_primeira=vencimento_da_primeira_pre_matricula(plano, hoje))
    parcela = contrato.parcelas.get(numero=1)
    registrar(instituicao=inst, usuario=None, acao="PRE_MATRICULA_COBRANCA_GERADA", entidade="Parcela",
              entidade_id=parcela.pk, aluno_id=aluno.pk, descricao="1ª parcela cobrada na pré-matrícula online",
              dados={"matricula_id": matricula.pk, "plano_id": plano.pk, "valor": parcela.valor_devido,
                     "vencimento": parcela.vencimento.isoformat(), "efetivar_ao_pagar": efetivar})
    return matricula, contrato, parcela


@transaction.atomic
def gerar_parcelas_restantes(contrato, usuario=None):
    """Gera as parcelas do contrato que ainda não existem (2ª em diante). Idempotente e sem tocar nas existentes.

    Usa o cronograma e os descontos guardados no CONTRATO, não o plano atual (que pode ter sido editado)."""
    c = (ContratoFinanceiro.objects.select_for_update()
         .select_related("instituicao", "matricula__aluno", "responsavel").get(pk=contrato.pk))
    if c.status != ContratoFinanceiro.Status.ATIVO:
        raise ValidationError("O contrato não está ativo.")
    if c.data_primeira_parcela is None or c.dia_vencimento is None:
        raise ValidationError("O contrato não guarda o cronograma do plano: não é possível gerar as parcelas restantes.")
    existentes = set(c.parcelas.values_list("numero", flat=True))
    faltam = [n for n in range(1, c.quantidade_parcelas + 1) if n not in existentes]
    if not faltam:
        return []
    base = calcular_cronograma(valor_total=c.valor_total, quantidade=c.quantidade_parcelas,
                               data_primeira=c.data_primeira_parcela, dia_vencimento=c.dia_vencimento,
                               desconto_percentual=c.desconto_padrao_percentual)
    itens = [it for it in _aplicar_descontos_ao_cronograma(base, list(c.descontos.all())) if it["numero"] in faltam]
    hoje, mat = timezone.localdate(), c.matricula
    novas = [Parcela(instituicao=c.instituicao, aluno=mat.aluno, matricula=mat, contrato=c, responsavel=c.responsavel,
                     numero=it["numero"], descricao=f"{c.plano_nome} — parcela {it['numero']}/{c.quantidade_parcelas}",
                     valor_original=it["valor_original"], desconto=it["desconto"], acrescimo=ZERO,
                     valor_devido=it["valor_devido"], emissao=hoje, vencimento=it["vencimento"]) for it in itens]
    for p in novas:  # bulk_create não dispara o gatilho de isolamento por escola
        verificar_escola(p)
    Parcela.objects.bulk_create(novas)
    salvas = {p.numero: p for p in Parcela.objects.filter(contrato=c, numero__in=faltam)}
    for it in itens:
        for det in it["descontos"]:
            if det["valor"] > 0:
                DescontoParcela.objects.create(parcela=salvas[it["numero"]], aplicado=det["desconto"],
                                               nome=det["desconto"].nome, valor=det["valor"], limite=det["limite"])
    registrar(instituicao=c.instituicao, usuario=usuario, acao="PARCELAS_GERADAS", entidade="ContratoFinanceiro",
              entidade_id=c.pk, aluno_id=mat.aluno_id, descricao=f"{len(novas)} parcelas restantes geradas",
              dados={"matricula_id": mat.pk, "numeros": sorted(salvas), "restantes": True})
    from apps.billing import hooks  # registra os boletos das parcelas novas (se a cobrança bancária estiver ativa)
    hooks.parcelas_geradas(c, usuario, ids=[p.pk for p in salvas.values()])
    return sorted(salvas.values(), key=lambda p: p.numero)


@transaction.atomic
def efetivar_pre_matricula(matricula, usuario=None, automatica=False):
    """Conclui a pré-matrícula paga: matrícula ATIVA + demais parcelas, em uma transação. Retorna (matrícula, efetivada).

    Idempotente: matrícula já ativa devolve (matrícula, False) sem gerar nada. Exige a 1ª parcela QUITADA."""
    from apps.enrollments import services as ens
    from apps.enrollments.models import Matricula

    m = Matricula.objects.select_for_update().select_related("aluno", "instituicao", "turma").get(pk=matricula.pk)
    if not m.pre_matricula_online:
        raise ValidationError("Esta matrícula não veio da pré-matrícula online com cobrança antecipada.")
    if m.status == Matricula.Status.ATIVA:
        return m, False
    if m.status != Matricula.Status.PENDENTE:
        raise ValidationError(f"A matrícula está {m.get_status_display().lower()} e não pode ser efetivada.")
    contrato = ContratoFinanceiro.objects.select_for_update().filter(matricula=m).first()
    if contrato is None or contrato.status != ContratoFinanceiro.Status.ATIVO:
        raise ValidationError("A matrícula não tem a cobrança da 1ª parcela.")
    primeira = Parcela.objects.select_for_update().filter(contrato=contrato, numero=1).first()
    if primeira is None or primeira.status != Parcela.Status.QUITADA:
        raise ValidationError("A 1ª parcela ainda não foi paga: a matrícula só pode ser efetivada depois do pagamento.")
    ens.ativar_pre_matricula(m, usuario, automatica=automatica)
    novas = gerar_parcelas_restantes(contrato, usuario)
    registrar(instituicao=m.instituicao, usuario=usuario, acao="PRE_MATRICULA_EFETIVADA", entidade="Matricula",
              entidade_id=m.pk, aluno_id=m.aluno_id,
              descricao="Matrícula efetivada automaticamente após o pagamento da 1ª parcela" if automatica
              else "Matrícula efetivada pela escola",
              dados={"automatica": automatica, "parcelas_geradas": len(novas), "contrato_id": contrato.pk})
    m.refresh_from_db()
    return m, True


def processar_pagamento_pre_matricula(parcela, usuario=None):
    """Chamado quando uma parcela é paga (banco, conciliação ou caixa). Só age na 1ª parcela de uma pré-matrícula online
    pendente. A confirmação é sempre o recebimento já registrado, nunca a criação ou abertura do boleto.

    Matrícula automática ligada: tenta efetivar. Se falhar, o pagamento continua registrado, a pré-matrícula fica
    "paga, aguardando efetivação" e pode ser concluída pelo botão ou pela conciliação."""
    from apps.enrollments.models import Matricula

    if parcela.numero != 1 or parcela.status != Parcela.Status.QUITADA:
        return None
    m = (Matricula.objects.select_related("aluno", "instituicao")
         .filter(pk=parcela.matricula_id, pre_matricula_online=True, status=Matricula.Status.PENDENTE).first())
    if m is None:
        return None
    registrar(instituicao=m.instituicao, usuario=usuario, acao="PRE_MATRICULA_PAGA", entidade="Matricula",
              entidade_id=m.pk, aluno_id=m.aluno_id, descricao="Pagamento da 1ª parcela confirmado",
              dados={"parcela_id": parcela.pk, "efetivar_ao_pagar": m.efetivar_ao_pagar})
    if not m.efetivar_ao_pagar:
        return "aguardando_efetivacao"
    try:
        with transaction.atomic():  # savepoint: a falha desfaz só a efetivação, nunca o pagamento
            efetivar_pre_matricula(m, usuario, automatica=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("Pré-matrícula %s: efetivação automática falhou (%s)", m.pk, type(exc).__name__)
        registrar(instituicao=m.instituicao, usuario=usuario, acao="PRE_MATRICULA_EFETIVACAO_FALHOU",
                  entidade="Matricula", entidade_id=m.pk, aluno_id=m.aluno_id,
                  descricao="Efetivação automática falhou; a escola pode efetivar manualmente.",
                  dados={"erro": type(exc).__name__})
        return "falhou"
    return "efetivada"


def efetivar_pre_matriculas_pagas(instituicao, usuario=None):
    """Recuperação: efetiva as pré-matrículas pagas com matrícula automática que ficaram pendentes (falha anterior)."""
    from django.db.models import Exists, OuterRef

    from apps.enrollments.models import Matricula

    qs = (Matricula.objects.filter(instituicao=instituicao, pre_matricula_online=True, efetivar_ao_pagar=True,
                                   status=Matricula.Status.PENDENTE)
          .filter(Exists(Parcela.objects.filter(matricula=OuterRef("pk"), numero=1, status=Parcela.Status.QUITADA))))
    feitas = 0
    for m in qs:
        try:
            with transaction.atomic():
                feitas += int(efetivar_pre_matricula(m, usuario, automatica=True)[1])
        except Exception as exc:  # noqa: BLE001
            log.warning("Pré-matrícula %s: nova tentativa falhou (%s)", m.pk, type(exc).__name__)
    return feitas


# --------------------------------------------------------------------------- ajustes

def _exigir_justificativa(texto):
    texto = (texto or "").strip()
    if not texto:
        raise ValidationError("Informe a justificativa.")
    return texto[:255]


def _travar(parcela):
    return Parcela.objects.select_for_update().select_related("instituicao").get(pk=parcela.pk)


def _registrar_ajuste(p, usuario, tipo, anterior, posterior, devido_antes, justificativa):
    AjusteParcela.objects.create(
        parcela=p, tipo=tipo, anterior=str(anterior), posterior=str(posterior),
        valor_devido_anterior=devido_antes, valor_devido_posterior=p.valor_devido,
        justificativa=justificativa, usuario=usuario)
    registrar(instituicao=p.instituicao, usuario=usuario, acao=f"PARCELA_{tipo}", entidade="Parcela",
              entidade_id=p.pk, aluno_id=p.aluno_id, descricao=justificativa,
              dados={"anterior": str(anterior), "posterior": str(posterior),
                     "valor_devido": p.valor_devido, "parcela": p.numero})
    if tipo not in ("ENCARGOS", "DESC_EXPIRADO"):  # mantém o boleto bancário (se houver) igual à parcela
        from apps.billing import hooks
        hooks.parcela_alterada(p, usuario)


def _exigir_editavel(p):
    if p.status in (Parcela.Status.QUITADA, Parcela.Status.CANCELADA):
        raise ValidationError("Parcela quitada ou cancelada não pode ser alterada.")


def _persistir_valores(p):
    p.recalcular_valor_devido()
    if p.valor_devido < p.valor_pago:
        raise ValidationError("O novo valor ficaria abaixo do que já foi pago. Estorne o recebimento antes.")
    recalcular_status(p)
    p.save()


@transaction.atomic
def aplicar_desconto(parcela, novo_desconto, usuario, justificativa):
    """Define o desconto total da parcela (valor absoluto)."""
    justificativa = _exigir_justificativa(justificativa)
    novo = parse_valor(novo_desconto)
    p = _travar(parcela)
    _exigir_editavel(p)
    if novo < 0 or novo > p.valor_original:
        raise ValidationError("O desconto deve estar entre zero e o valor original.")
    anterior, devido_antes = p.desconto, p.valor_devido
    p.desconto = novo
    _persistir_valores(p)
    p.descontos_condicionais.all().delete()  # o valor definido à mão passa a valer sem prazo
    _registrar_ajuste(p, usuario, "DESCONTO", anterior, novo, devido_antes, justificativa)
    return p


@transaction.atomic
def alterar_vencimento(parcela, nova_data, usuario, justificativa):
    justificativa = _exigir_justificativa(justificativa)
    p = _travar(parcela)
    _exigir_editavel(p)
    anterior = p.vencimento
    p.vencimento = nova_data
    p.save(update_fields=["vencimento"])
    _registrar_ajuste(p, usuario, "VENCIMENTO", anterior.isoformat(), nova_data.isoformat(), p.valor_devido,
                      justificativa)
    return p


@transaction.atomic
def corrigir_valor(parcela, novo_valor_original, usuario, justificativa):
    justificativa = _exigir_justificativa(justificativa)
    novo = parse_valor(novo_valor_original)
    p = _travar(parcela)
    _exigir_editavel(p)
    if novo <= 0:
        raise ValidationError("O valor deve ser maior que zero.")
    if novo < p.desconto:
        raise ValidationError("O valor não pode ser menor que o desconto concedido.")
    anterior, devido_antes = p.valor_original, p.valor_devido
    p.valor_original = novo
    _persistir_valores(p)
    _registrar_ajuste(p, usuario, "VALOR", anterior, novo, devido_antes, justificativa)
    return p


@transaction.atomic
def cancelar_parcela(parcela, usuario, justificativa):
    justificativa = _exigir_justificativa(justificativa)
    p = _travar(parcela)
    if p.status == Parcela.Status.CANCELADA:
        raise ValidationError("A parcela já está cancelada.")
    if p.valor_pago > 0 or p.alocacoes.filter(estornada=False).exists():
        raise ValidationError("Parcela com pagamento não pode ser cancelada. Estorne o recebimento primeiro.")
    anterior, devido_antes = p.get_status_display(), p.valor_devido
    p.status = Parcela.Status.CANCELADA
    p.save(update_fields=["status"])
    _registrar_ajuste(p, usuario, "CANCELAMENTO", anterior, "Cancelado", devido_antes, justificativa)
    return p


@transaction.atomic
def cancelar_parcelas_da_matricula(matricula, usuario, justificativa):
    n = 0
    for p in Parcela.objects.filter(matricula=matricula, status=Parcela.Status.ABERTA, valor_pago=0):
        cancelar_parcela(p, usuario, justificativa)
        n += 1
    return n


# --------------------------------------------------------------------------- encargos

def calcular_encargos(parcela, hoje=None):
    """Multa + juros simples por atraso sobre o principal (original − desconto). Zero se não aplicável."""
    hoje = hoje or timezone.localdate()
    c = parcela.contrato
    if not c.aplicar_encargos or parcela.status not in (Parcela.Status.ABERTA, Parcela.Status.PARCIAL):
        return ZERO
    if parcela.vencimento >= hoje:
        return ZERO
    principal = parcela.valor_original - desconto_vigente(parcela, hoje)
    dias = (hoje - parcela.vencimento).days
    multa = principal * c.multa_percentual / Decimal(100)
    juros = principal * c.juros_mensal_percentual / Decimal(100) * Decimal(dias) / Decimal(30)
    return q2(multa + juros)


def acrescimo_atual(parcela, hoje=None):
    """Acréscimo vigente = maior entre o já gravado e o calculado (nunca diminui sozinho)."""
    return max(parcela.acrescimo, calcular_encargos(parcela, hoje))


def _atualizar_encargos(p, usuario, hoje):
    novo = acrescimo_atual(p, hoje)
    if novo != p.acrescimo:
        anterior, devido_antes = p.acrescimo, p.valor_devido
        p.acrescimo = novo
        p.recalcular_valor_devido()
        p.save(update_fields=["acrescimo", "valor_devido"])
        _registrar_ajuste(p, usuario, "ENCARGOS", anterior, novo, devido_antes, "Multa/juros por atraso")


# --------------------------------------------------------------------------- recebimento

@transaction.atomic
def registrar_recebimento(*, aluno, itens, forma, valor_recebido, usuario, token, referencia="", hoje=None):
    """Registra um recebimento de forma atômica e idempotente.

    itens: lista de (parcela_id, valor_a_receber). Retorna (recebimento, criado).
    Reenviar o mesmo `token` devolve o recebimento já criado, sem duplicar nada.
    """
    hoje = hoje or timezone.localdate()
    inst = aluno.instituicao

    existente = Recebimento.objects.filter(token_idempotencia=token).first()
    if existente:
        return existente, False

    if forma not in Recebimento.Forma.values:
        raise ValidationError("Forma de pagamento inválida.")
    if not itens:
        raise ValidationError("Selecione ao menos uma parcela.")
    ids = [pid for pid, _ in itens]
    if len(set(ids)) != len(ids):
        raise ValidationError("Parcela selecionada mais de uma vez.")
    valores = {pid: parse_valor(v) for pid, v in itens}

    parcelas = list(Parcela.objects.select_for_update().select_related("instituicao", "contrato", "responsavel")
                    .filter(pk__in=ids, aluno=aluno, instituicao=inst).order_by("pk"))
    if len(parcelas) != len(ids):
        raise ValidationError("Há parcelas que não pertencem a este aluno.")

    # Reconsulta o token já com as linhas travadas (requisição concorrente idêntica).
    existente = Recebimento.objects.filter(token_idempotencia=token).first()
    if existente:
        return existente, False

    total = ZERO
    for p in parcelas:
        if p.status not in (Parcela.Status.ABERTA, Parcela.Status.PARCIAL):
            raise ValidationError(f"A parcela {p.numero} ({p.descricao}) não está em aberto.")
        expirar_descontos(p, usuario, hoje)
        _atualizar_encargos(p, usuario, hoje)
        v = valores[p.pk]
        if v <= 0:
            raise ValidationError("O valor de cada parcela deve ser maior que zero.")
        if v > p.saldo:
            raise ValidationError(f"O valor da parcela {p.numero} excede o saldo (R$ {p.saldo}).")
        total += v

    if forma == Recebimento.Forma.DINHEIRO:
        recebido = parse_valor(valor_recebido)
        if recebido < total:
            raise ValidationError("O valor recebido é menor que o total a receber.")
        troco = recebido - total
    else:
        recebido, troco = total, ZERO

    responsaveis = {p.responsavel_id for p in parcelas}
    try:
        with transaction.atomic():
            rec = Recebimento(
                instituicao=inst, numero=gerar_numero_recebimento(inst, hoje.year), aluno=aluno,
                responsavel=parcelas[0].responsavel if len(responsaveis) == 1 else None,
                forma=forma, valor_total=total, valor_recebido=recebido, troco=troco,
                referencia=(referencia or "").strip(), token_idempotencia=token, operador=usuario,
                operador_nome=login_do_usuario(usuario))
            rec.full_clean(exclude=["responsavel", "operador"], validate_unique=False, validate_constraints=False)
            rec.save()
    except IntegrityError:
        existente = Recebimento.objects.filter(token_idempotencia=token).first()
        if existente:
            return existente, False
        raise

    for p in parcelas:
        v = valores[p.pk]
        AlocacaoRecebimento.objects.create(recebimento=rec, parcela=p, valor=v)
        p.valor_pago += v
        recalcular_status(p)
        p.quitacao = hoje if p.status == Parcela.Status.QUITADA else None
        p.save(update_fields=["valor_pago", "status", "quitacao"])

    registrar(instituicao=inst, usuario=usuario, acao="RECEBIMENTO_REGISTRADO", entidade="Recebimento",
              entidade_id=rec.pk, aluno_id=aluno.pk, descricao=f"Recebimento {rec.numero}",
              dados={"numero": rec.numero, "forma": forma, "valor_total": total, "troco": troco,
                     "parcelas": ids})
    from apps.billing import hooks  # boleto pendente de parcela recebida no caixa é cancelado/atualizado no banco
    hooks.recebimento_registrado(parcelas, usuario)
    for p in parcelas:  # pré-matrícula online: pagamento da 1ª parcela (qualquer forma) pode efetivar a matrícula
        processar_pagamento_pre_matricula(p, usuario)
    return rec, True


@transaction.atomic
def estornar_recebimento(recebimento, usuario, justificativa):
    """Estorno administrativo: preserva o recebimento, reverte alocações e recalcula saldos."""
    justificativa = _exigir_justificativa(justificativa)
    rec = Recebimento.objects.select_for_update().select_related("instituicao", "aluno").get(pk=recebimento.pk)
    if rec.status == Recebimento.Status.ESTORNADO:
        raise ValidationError("Este recebimento já foi estornado.")

    aloc = list(rec.alocacoes.select_for_update().select_related("parcela").order_by("parcela_id"))
    parcelas = {a.parcela_id: a.parcela for a in aloc}
    Parcela.objects.select_for_update().filter(pk__in=parcelas).order_by("pk").count()  # trava as linhas

    rec.alocacoes.update(estornada=True)
    for pid in parcelas:
        p = Parcela.objects.get(pk=pid)
        p.valor_pago = (AlocacaoRecebimento.objects.filter(parcela=p, estornada=False)
                        .aggregate(s=Sum("valor"))["s"] or ZERO)
        if p.status != Parcela.Status.CANCELADA:
            p.status = Parcela.Status.ABERTA
            recalcular_status(p)
        p.save(update_fields=["valor_pago", "status", "quitacao"])

    rec.status = Recebimento.Status.ESTORNADO
    rec.save(update_fields=["status"])
    Estorno.objects.create(recebimento=rec, justificativa=justificativa, usuario=usuario,
                           usuario_nome=login_do_usuario(usuario))
    registrar(instituicao=rec.instituicao, usuario=usuario, acao="RECEBIMENTO_ESTORNADO", entidade="Recebimento",
              entidade_id=rec.pk, aluno_id=rec.aluno_id, descricao=justificativa,
              dados={"numero": rec.numero, "valor_total": rec.valor_total, "parcelas": list(parcelas)})
    return rec


# --------------------------------------------------------------------------- copiar plano para outras turmas
CAMPOS_COPIADOS_PLANO = ("nome", "valor_total", "quantidade_parcelas", "data_primeira_parcela", "dia_vencimento",
                         "desconto_padrao_percentual", "aplicar_encargos", "multa_percentual",
                         "juros_mensal_percentual", "situacao", "observacoes")


def copiar_plano(plano, turmas, usuario=None):
    """Cria uma cópia do plano em cada turma informada (da mesma escola). Não mexe em contratos nem parcelas.

    Turmas encerradas ou que já têm plano com o mesmo nome são ignoradas. Devolve (criados, ignorados[(turma, motivo)]).
    """
    criados, ignorados = [], []
    with transaction.atomic():
        for turma in turmas:
            if turma.instituicao_id != plano.instituicao_id:
                raise ValidationError("Turma de outra escola.")
            if turma.pk == plano.turma_id:
                continue
            if turma.situacao == "ENCERRADA":
                ignorados.append((turma, "turma encerrada"))
                continue
            if PlanoFinanceiro.objects.filter(instituicao=plano.instituicao, turma=turma, nome=plano.nome).exists():
                ignorados.append((turma, "já tem plano com este nome"))
                continue
            novo = PlanoFinanceiro.objects.create(
                instituicao=plano.instituicao, turma=turma, **{c: getattr(plano, c) for c in CAMPOS_COPIADOS_PLANO})
            criados.append(novo)
            registrar(instituicao=plano.instituicao, usuario=usuario, acao="PLANO_COPIADO", entidade="PlanoFinanceiro",
                      entidade_id=novo.pk, descricao=f"{novo.nome} copiado de {plano.turma.nome} para {turma.nome}",
                      dados={"origem_id": plano.pk, "turma_id": turma.pk})
    return criados, ignorados
