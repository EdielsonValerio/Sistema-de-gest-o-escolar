from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Value
from django.db.models.functions import Replace
from django.utils import timezone

from apps.audit.services import registrar
from apps.core import numbering

from .models import Aluno, AlunoResponsavelFinanceiro as Vinculo, Responsavel
from .utils import formatar_documento, so_digitos


@transaction.atomic
def cadastrar_aluno(aluno, usuario):
    """Atribui o código único (seguro para concorrência) e grava o aluno."""
    aluno.codigo = numbering.gerar_codigo_aluno(aluno.instituicao)
    aluno.criado_por = usuario
    aluno.save()
    registrar(instituicao=aluno.instituicao, usuario=usuario, acao="ALUNO_CADASTRADO", entidade="Aluno",
              entidade_id=aluno.pk, aluno_id=aluno.pk, descricao="Aluno cadastrado",
              dados={"codigo": aluno.codigo})
    return aluno


def buscar_responsavel_por_documento(instituicao, documento):
    """Responsável da escola com este CPF/CNPJ, comparando só os DÍGITOS: "123.456.789-09" e "12345678909" são o mesmo
    documento. Evita cadastro duplicado quando o documento foi gravado com formatação diferente."""
    digitos = so_digitos(documento)
    if not digitos:
        return None
    qs = Responsavel.objects.filter(instituicao=instituicao)
    exato = qs.filter(documento__in={documento, digitos, formatar_documento(digitos)}).order_by("pk").first()
    if exato:
        return exato
    sem_formato = F("documento")
    for simbolo in (".", "-", "/", " "):
        sem_formato = Replace(sem_formato, Value(simbolo), Value(""))
    return qs.exclude(documento="").annotate(_digitos=sem_formato).filter(_digitos=digitos).order_by("pk").first()


@transaction.atomic
def responsavel_proprio_aluno(aluno):
    """Responsável financeiro = próprio aluno, copiando (snapshot) dados do cadastro, sem redigitar."""
    r = Responsavel.objects.filter(instituicao=aluno.instituicao, eh_proprio_aluno=True,
                                   vinculos_alunos__aluno=aluno).first()
    if r:
        return r
    return Responsavel.objects.create(
        instituicao=aluno.instituicao, nome=aluno.nome, documento=aluno.cpf, email_cobranca=aluno.email,
        telefone=aluno.celular or aluno.telefone, cep=aluno.cep, logradouro=aluno.logradouro, numero=aluno.numero,
        complemento=aluno.complemento, bairro=aluno.bairro, municipio=aluno.municipio, uf=aluno.uf,
        eh_proprio_aluno=True)


@transaction.atomic
def definir_responsavel_financeiro(aluno, responsavel, parentesco, usuario):
    """Encerra o vínculo vigente (se outro) e cria o novo, mantendo o histórico."""
    if responsavel.instituicao_id != aluno.instituicao_id:
        raise ValidationError("Responsável de outra instituição.")
    vigente = Vinculo.objects.select_for_update().filter(aluno=aluno, fim__isnull=True).first()
    if vigente and vigente.responsavel_id == responsavel.pk and vigente.parentesco == parentesco:
        return vigente
    hoje = timezone.localdate()
    if vigente:
        vigente.fim = max(hoje, vigente.inicio)
        vigente.save(update_fields=["fim"])
    novo = Vinculo.objects.create(aluno=aluno, responsavel=responsavel, parentesco=parentesco, inicio=hoje,
                                  criado_por=usuario)
    registrar(instituicao=aluno.instituicao, usuario=usuario, acao="RESPONSAVEL_FINANCEIRO_DEFINIDO",
              entidade="Aluno", entidade_id=aluno.pk, aluno_id=aluno.pk,
              descricao="Responsável financeiro definido",
              dados={"responsavel_id": responsavel.pk, "parentesco": parentesco,
                     "anterior_id": vigente.responsavel_id if vigente else None})
    return novo


def _responsavel_de_pessoa(aluno, nome, documento, telefone, usuario_email=""):
    """Reaproveita (por documento) ou cria um responsável a partir de dados de filiação do aluno."""
    if documento:
        r = buscar_responsavel_por_documento(aluno.instituicao, documento)
        if r:
            return r
    return Responsavel.objects.create(instituicao=aluno.instituicao, nome=nome, documento=documento,
                                      telefone=telefone, email_cobranca=usuario_email,
                                      cep=aluno.cep, logradouro=aluno.logradouro, numero=aluno.numero,
                                      complemento=aluno.complemento, bairro=aluno.bairro,
                                      municipio=aluno.municipio, uf=aluno.uf)


@transaction.atomic
def aplicar_responsavel_financeiro(aluno, dados, usuario):
    """Interpreta os campos `resp_*` do formulário do aluno e define o responsável financeiro vigente."""
    tipo = dados.get("resp_tipo")
    if not tipo:
        return None
    P = Vinculo.Parentesco
    if tipo == P.PROPRIO:
        r = responsavel_proprio_aluno(aluno)
    elif tipo == P.PAI:
        r = _responsavel_de_pessoa(aluno, aluno.nome_pai, aluno.cpf_pai, aluno.telefone_pai)
    elif tipo == P.MAE:
        r = _responsavel_de_pessoa(aluno, aluno.nome_mae, aluno.cpf_mae, aluno.telefone_mae)
    else:
        r = dados.get("resp_existente")
        if r is None:
            doc = dados.get("resp_documento") or ""
            r = buscar_responsavel_por_documento(aluno.instituicao, doc) if doc else None
            if r is None:
                r = Responsavel.objects.create(
                    instituicao=aluno.instituicao, nome=dados["resp_nome"], documento=doc,
                    tipo_pessoa=dados.get("resp_tipo_pessoa") or "PF", email_cobranca=dados.get("resp_email", ""),
                    telefone=dados.get("resp_telefone", ""), cep=dados.get("resp_cep", ""),
                    logradouro=dados.get("resp_logradouro", ""), numero=dados.get("resp_numero", ""),
                    complemento=dados.get("resp_complemento", ""), bairro=dados.get("resp_bairro", ""),
                    municipio=dados.get("resp_municipio", ""), uf=dados.get("resp_uf", ""))
    return definir_responsavel_financeiro(aluno, r, tipo, usuario)


@transaction.atomic
def cadastrar_pre_matricula(*, form, instituicao):
    """Cria o aluno a partir do formulário público, na situação "Pré-matrícula online" (sem usuário logado)."""
    d = form.cleaned_data
    aluno = form.save(commit=False)
    aluno.instituicao = instituicao
    aluno.ativo = True
    aluno.pre_matricula_online = True
    aluno.pre_matricula_em = timezone.now()
    aluno.ano_letivo_pretendido = d["ano_letivo"]
    aluno.serie_pretendida = d["serie"]
    cadastrar_aluno(aluno, None)
    aplicar_responsavel_financeiro(aluno, d, None)
    registrar(instituicao=instituicao, usuario=None, acao="PRE_MATRICULA_ONLINE", entidade="Aluno",
              entidade_id=aluno.pk, aluno_id=aluno.pk, descricao="Pré-matrícula online recebida",
              dados={"ano_letivo_id": d["ano_letivo"].pk, "serie_id": d["serie"].pk})
    return aluno


@transaction.atomic
def cadastrar_pre_matricula_com_cobranca(*, form, instituicao):
    """Pré-matrícula online: cadastra o aluno e, se o plano escolhido cobra a 1ª parcela, cria a matrícula pendente,
    o contrato e SÓ a 1ª parcela. Tudo ou nada. Retorna (aluno, parcela ou None)."""
    d = form.cleaned_data
    aluno = cadastrar_pre_matricula(form=form, instituicao=instituicao)
    plano, turma = d.get("plano"), d.get("turma")
    if plano is None:
        return aluno, None
    responsavel = aluno.responsavel_financeiro_atual
    if responsavel is None:
        raise ValidationError("Informe o responsável financeiro.")
    from apps.finance.services import iniciar_pre_matricula_com_cobranca
    _, _, parcela = iniciar_pre_matricula_com_cobranca(aluno=aluno, turma=turma, plano=plano,
                                                       responsavel=responsavel)
    return aluno, parcela
