"""Regras do portal: autenticação própria, sessão, convite e escopo de dados do responsável."""
import logging

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts import seguranca
from apps.audit.services import registrar
from apps.students.models import Aluno
from apps.students.utils import cpf_valido, so_digitos

from .models import AcessoAluno, AcessoResponsavel, ConfiguracaoPortal

log = logging.getLogger(__name__)
S_ACESSO, S_ESCOLA, S_MARCA, S_SLUG = "portal_acesso", "portal_escola", "portal_marca", "portal_slug"
ERRO_LOGIN = "CPF ou senha incorretos, ou acesso não liberado. Em caso de dúvida, procure a secretaria da escola."
_HASH_FALSO = None


class _UsuarioFalso:
    """Para os validadores de senha de similaridade (nome/CPF do responsável)."""

    class _meta:  # o validador de similaridade lê o rótulo do campo em user._meta
        @staticmethod
        def get_field(nome):
            from types import SimpleNamespace
            return SimpleNamespace(verbose_name={"username": "CPF", "first_name": "nome"}.get(nome, nome))

    def __init__(self, nome, cpf):
        self.username, self.first_name, self.last_name, self.email = cpf, nome, "", ""


def validar_senha(senha, acesso):
    validate_password(senha, _UsuarioFalso(acesso.responsavel.nome, acesso.login))  # mínimo 12, comuns, similares


# --------------------------------------------------------------------------- gestão (equipe da escola)
def criar_acesso(responsavel, por):
    """Cria o acesso (ainda NÃO liberado e sem senha). Exige CPF válido e escola com o portal configurado."""
    from django.core.exceptions import ValidationError
    cpf = so_digitos(responsavel.documento)
    if len(cpf) != 11 or not cpf_valido(cpf):
        raise ValidationError("O login do portal é o CPF: cadastre um CPF válido para este responsável.")
    if AcessoResponsavel.objects.filter(instituicao=responsavel.instituicao, login=cpf).exists():
        raise ValidationError("Já existe um acesso ao portal com este CPF nesta escola.")
    a = AcessoResponsavel.objects.create(instituicao=responsavel.instituicao, responsavel=responsavel, login=cpf,
                                         criado_por=por)
    sincronizar_alunos(a)
    return a


def sincronizar_alunos(acesso):
    """Inclui os alunos vinculados HOJE ao responsável (financeiro sim, pedagógico não, até a escola decidir).
    Nunca remove nem altera o que a escola já ajustou."""
    for v in acesso.responsavel.vinculos_alunos.filter(fim__isnull=True).select_related("aluno"):
        AcessoAluno.objects.get_or_create(acesso=acesso, aluno=v.aluno, instituicao=acesso.instituicao,
                                          defaults={"financeiro": True, "pedagogico": False})


def url_convite(token, request=None):
    base = settings.SITE_URL or (request.build_absolute_uri("/").rstrip("/") if request is not None else "")
    return f"{base}{reverse('portal:convite', args=[token])}"


def url_login(config, request=None):
    """Endereço público de entrada do portal da escola (o mesmo que a escola divulga)."""
    base = settings.SITE_URL or (request.build_absolute_uri("/").rstrip("/") if request is not None else "")
    return f"{base}{reverse('portal:login', args=[config.slug])}"


def _email_valido(endereco):
    try:
        validate_email((endereco or "").strip())
    except ValidationError:
        return False
    return True


def _enviar_email(assunto, corpo, destino, acesso_pk):
    """Falha de e-mail nunca derruba a operação e nunca vai para o log com link ou credencial."""
    try:
        return bool(send_mail(assunto, corpo, settings.DEFAULT_FROM_EMAIL, [destino], fail_silently=False))
    except Exception:  # noqa: BLE001
        log.warning("Falha ao enviar e-mail de acesso do portal (acesso %s).", acesso_pk)
        return False


def _registrar_envio(acesso, tipo, situacao, *, auditar=False):
    """Guarda só o RESULTADO do último e-mail (para a escola ver a falha e reenviar). Nunca o link."""
    acesso.email_acesso_em, acesso.email_acesso_tipo, acesso.email_acesso_situacao = timezone.now(), tipo, situacao
    acesso.save(update_fields=["email_acesso_em", "email_acesso_tipo", "email_acesso_situacao"])
    if auditar:
        registrar(instituicao=acesso.instituicao, usuario=None, acao="PORTAL_EMAIL_ACESSO", entidade="AcessoResponsavel",
                  entidade_id=acesso.pk,
                  descricao=f"E-mail de acesso ao portal: {AcessoResponsavel.EmailSituacao(situacao).label.lower()}",
                  dados={"tipo": tipo, "situacao": situacao})


def _corpo_novo_acesso(acesso, url_do_convite, url_do_portal, aluno=None):
    """Responsável SEM senha: login (CPF) e link seguro de ativação. A senha nunca é enviada: ele mesmo a cria."""
    escola, nome = acesso.instituicao.nome, acesso.responsavel.nome
    abertura = (f"O cadastro de {aluno.nome} foi realizado com sucesso em {escola}.\n\n"
                "Para acompanhar as informações disponibilizadas pela escola, como dados do aluno e financeiros, e "
                "realizar pagamentos, disponibilizamos o acesso ao Portal do Responsável."
                if aluno else f"{escola} liberou seu acesso ao portal do responsável.")
    return (f"Olá, {nome}!\n\n{abertura}\n\n"
            "Dados de acesso:\n"
            f"- Instituição: {escola}\n"
            f"- Login: {acesso.login} (seu CPF, somente números)\n"
            "- Senha: crie a sua pelo link seguro de ativação abaixo (vale por 3 dias e só pode ser usado uma vez):\n"
            f"  {url_do_convite}\n"
            f"- Portal do Responsável: {url_do_portal}\n\n"
            "No primeiro acesso, abra o link de ativação e defina sua senha pessoal (mínimo de 12 caracteres). "
            "Depois, entre no Portal com seu CPF e essa senha.\n"
            "Se o link vencer, procure a secretaria da escola para receber um novo.\n"
            "Se você não esperava este e-mail, ignore-o. Nunca compartilhe o link de ativação.\n\n"
            f"Atenciosamente,\n{escola}\n")


def _corpo_novo_aluno(acesso, aluno, url_do_portal):
    """Responsável que JÁ tem senha: avisa do novo aluno e manda o link. Nenhuma credencial é criada ou alterada."""
    escola = acesso.instituicao.nome
    return (f"Olá, {acesso.responsavel.nome}!\n\n"
            f"O cadastro de {aluno.nome} foi realizado com sucesso em {escola}.\n\n"
            "O aluno foi vinculado ao seu cadastro e estará disponível no Portal do Responsável.\n\n"
            "Acesse o ambiente com seu CPF (somente números) e a senha que você já utiliza:\n"
            f"{url_do_portal}\n\n"
            "Caso tenha esquecido sua senha, procure a secretaria da escola: ela gera um novo link para você criar "
            "outra senha.\n\n"
            f"Atenciosamente,\n{escola}\n")


def enviar_convite(acesso, request=None):
    """Gera o convite (uso único, 3 dias). Devolve (url, enviado_por_email). A senha nunca vai por e-mail."""
    token = acesso.gerar_convite()
    url = url_convite(token, request)
    email = (acesso.responsavel.email_cobranca or "").strip()
    enviado = False
    if _email_valido(email):
        cfg = ConfiguracaoPortal.objects.filter(instituicao=acesso.instituicao).first()
        corpo = _corpo_novo_acesso(acesso, url, url_login(cfg, request) if cfg else "")
        enviado = _enviar_email(f"Acesso ao portal - {acesso.instituicao.nome}", corpo, email, acesso.pk)
        _registrar_envio(acesso, AcessoResponsavel.EmailTipo.ACESSO,
                         AcessoResponsavel.EmailSituacao.ENVIADO if enviado else AcessoResponsavel.EmailSituacao.FALHA)
    else:
        _registrar_envio(acesso, AcessoResponsavel.EmailTipo.ACESSO, AcessoResponsavel.EmailSituacao.SEM_EMAIL)
    return url, enviado


# --------------------------------------------------------------------------- pré-matrícula online
def acesso_na_pre_matricula(aluno, *, email_informado="", request=None):
    """Ao concluir a pré-matrícula online: garante o acesso do responsável financeiro ao portal e envia o e-mail.

    Reaproveita o mecanismo existente (AcessoResponsavel: login = CPF só com dígitos; senha criada pelo próprio
    responsável por link de uso único; nunca há senha em texto). Devolve um código de resultado; NUNCA levanta erro
    para o cadastro: o chamador só registra se algo inesperado acontecer.

    - Responsável novo: cria o acesso, libera e envia o link de ativação (e-mail informado na pré-matrícula).
    - Responsável já cadastrado sem acesso: cria só o acesso e envia o link para o e-mail JÁ CADASTRADO. O e-mail
      digitado no formulário público nunca é usado nesse caso: o CPF não é verificado e isso permitiria a qualquer
      pessoa receber o acesso de outra família.
    - Responsável com acesso: só vincula o aluno e avisa; senha e credenciais ficam intactas.
    - Acesso revogado ou ainda não liberado pela escola: não é reativado (decisão da escola prevalece), sem e-mail."""
    inst = aluno.instituicao
    cfg = ConfiguracaoPortal.objects.filter(instituicao=inst, ativo=True).first()
    if cfg is None or "portal" not in (inst.modulos or []):
        return "PORTAL_INATIVO"
    resp = aluno.responsavel_financeiro_atual
    if resp is None:
        return "SEM_RESPONSAVEL"
    cpf = so_digitos(resp.documento)  # o login do portal é o CPF; CNPJ ou CPF inválido não gera acesso
    if len(cpf) != 11 or not cpf_valido(cpf):
        return "SEM_CPF_VALIDO"
    responsavel_novo = bool(aluno.pre_matricula_em and resp.criado_em >= aluno.pre_matricula_em)

    E = AcessoResponsavel
    criado = False
    with transaction.atomic():
        if responsavel_novo and not (resp.email_cobranca or "").strip() and email_informado:
            resp.email_cobranca = email_informado  # só em cadastro NOVO, criado agora a partir deste formulário
            resp.save(update_fields=["email_cobranca"])
        acesso = (E.objects.select_for_update().filter(instituicao=inst, login=cpf).first()
                  or E.objects.select_for_update().filter(responsavel=resp).first())
        if acesso is None:
            try:
                with transaction.atomic():
                    acesso = criar_acesso(resp, None)
                    acesso.liberado = True
                    acesso.save(update_fields=["liberado"])
                    criado = True
            except (IntegrityError, ValidationError):  # outro envio simultâneo criou o acesso: reaproveita
                acesso = E.objects.filter(instituicao=inst, login=cpf).first()
                if acesso is None:
                    return "FALHA_ACESSO"
        _, vinculo_novo = AcessoAluno.objects.get_or_create(
            acesso=acesso, aluno=aluno, instituicao=inst, defaults={"financeiro": True, "pedagogico": False})
        vinculo_novo = vinculo_novo or criado  # criar_acesso já incluiu os alunos vinculados hoje
        if criado:
            registrar(instituicao=inst, usuario=None, acao="PORTAL_ACESSO_CRIADO", entidade="AcessoResponsavel",
                      entidade_id=acesso.pk, aluno_id=aluno.pk,
                      descricao="Acesso ao portal criado e liberado automaticamente (pré-matrícula online)")

    if not acesso.liberado:
        return "ACESSO_NAO_LIBERADO"
    T = E.EmailTipo
    if acesso.tem_senha:
        if not vinculo_novo:
            return "JA_VINCULADO"  # reprocessamento: o aviso deste aluno já foi enviado
        tipo = T.ALUNO
    else:
        if not criado and acesso.convite_expira and acesso.convite_expira > timezone.now():
            return "CONVITE_PENDENTE"  # já existe um link válido no e-mail do responsável
        tipo = T.ACESSO
    destinatario = acesso.responsavel
    if not _email_valido(destinatario.email_cobranca):
        _registrar_envio(acesso, tipo, E.EmailSituacao.SEM_EMAIL, auditar=True)
        return "SEM_EMAIL"
    if tipo == T.ACESSO:
        corpo = _corpo_novo_acesso(acesso, url_convite(acesso.gerar_convite(), request), url_login(cfg, request), aluno)
        assunto = "Acesso ao Portal do Responsável – Cadastro realizado com sucesso"
    else:
        corpo = _corpo_novo_aluno(acesso, aluno, url_login(cfg, request))
        assunto = "Novo aluno vinculado ao seu Portal do Responsável"
    enviado = _enviar_email(assunto, corpo, destinatario.email_cobranca.strip(), acesso.pk)
    _registrar_envio(acesso, tipo, E.EmailSituacao.ENVIADO if enviado else E.EmailSituacao.FALHA, auditar=True)
    return "ENVIADO" if enviado else "FALHA"


# --------------------------------------------------------------------------- autenticação
def _chaves(config, cpf, request):
    T = seguranca.Tipo
    return (T.LOGIN_CONTA, seguranca.chave_conta(f"portal{config.instituicao_id}", cpf),
            T.LOGIN_IP, seguranca.chave_ip(seguranca.ip_do_pedido(request)))


def autenticar(request, config, cpf, senha):
    """(acesso|None, bloqueado). Mesma resposta para qualquer falha; limite por CPF e por IP; espera progressiva."""
    global _HASH_FALSO
    cpf = so_digitos(cpf)
    t_c, k_c, t_i, k_i = _chaves(config, cpf, request)
    if seguranca.bloqueado(t_c, k_c, t_i, k_i):
        seguranca.evento("LOGIN_BLOQUEADO", request, escola=config.instituicao, detalhe="Portal: bloqueio temporário")
        return None, True
    a = (AcessoResponsavel.objects.select_related("responsavel", "instituicao")
         .filter(instituicao=config.instituicao, login=cpf).first())
    if _HASH_FALSO is None:
        _HASH_FALSO = make_password("senha-inexistente")
    ok = False
    if a is not None:
        ok = a.conferir_senha(senha)
    else:
        from django.contrib.auth.hashers import check_password
        check_password(senha, _HASH_FALSO)  # gasta o mesmo tempo: não revela se o CPF existe
    if not ok or not pode_entrar(a):
        seguranca.registrar_falha(t_c, k_c)
        seguranca.registrar_falha(t_i, k_i)
        seguranca.evento("LOGIN_FALHA", request, escola=config.instituicao, detalhe="Portal: credenciais/acesso")
        return None, False
    seguranca.limpar_falhas(t_c, k_c)
    return a, False


def pode_entrar(acesso):
    """Vale para o login E para cada requisição: revogar/desativar tem efeito imediato."""
    if acesso is None or not acesso.liberado or not acesso.tem_senha:
        return False
    cfg = ConfiguracaoPortal.objects.filter(instituicao_id=acesso.instituicao_id).first()
    return bool(cfg and cfg.ativo and acesso.instituicao.ativa and acesso.responsavel.ativo
                and "portal" in (acesso.instituicao.modulos or []))


def entrar(request, acesso, slug):
    request.session.cycle_key()  # contra session fixation
    request.session[S_ACESSO], request.session[S_ESCOLA] = acesso.pk, acesso.instituicao_id
    request.session[S_MARCA], request.session[S_SLUG] = acesso.marca_de_sessao, slug
    acesso.ultimo_acesso = timezone.now()
    acesso.save(update_fields=["ultimo_acesso"])
    registrar(instituicao=acesso.instituicao, usuario=None, acao="PORTAL_LOGIN", entidade="AcessoResponsavel",
              entidade_id=acesso.pk, descricao=f"Responsável {acesso.responsavel.nome} entrou no portal")


def sair(request):
    for k in (S_ACESSO, S_ESCOLA, S_MARCA):
        request.session.pop(k, None)
    request.session.cycle_key()


def acesso_da_sessao(request):
    """O acesso válido desta requisição ou None (revalida tudo no banco a cada chamada)."""
    pk = request.session.get(S_ACESSO)
    if not pk:
        return None
    a = AcessoResponsavel.objects.select_related("responsavel", "instituicao").filter(pk=pk).first()
    if (a is None or a.instituicao_id != request.session.get(S_ESCOLA) or not pode_entrar(a)
            or request.session.get(S_MARCA) != a.marca_de_sessao):
        sair(request)
        return None
    return a


# --------------------------------------------------------------------------- escopo de dados (ÚNICO caminho)
def alunos_do_acesso(acesso, *, financeiro=False, pedagogico=False):
    """Alunos que o responsável pode ver. Sem filtro de flag = qualquer um dos dois. Todas as telas do portal
    obtêm o aluno por aqui; nenhum ID vindo do navegador é aceito sem passar por este filtro."""
    qs = AcessoAluno.objects.filter(acesso=acesso, instituicao=acesso.instituicao, aluno__instituicao=acesso.instituicao)
    mods = acesso.instituicao.modulos or []
    if (financeiro and "financeiro" not in mods) or (pedagogico and "diario" not in mods):
        return Aluno.objects.none()  # a seção depende de um módulo que a escola não contratou
    if financeiro:
        qs = qs.filter(financeiro=True)
    if pedagogico:
        qs = qs.filter(pedagogico=True)
    if not financeiro and not pedagogico:
        from django.db.models import Q
        qs = qs.filter(Q(pedagogico=True) | (Q(financeiro=True) if "financeiro" in mods else Q(pk__in=[])))
    return Aluno.objects.filter(pk__in=qs.values("aluno_id"), instituicao=acesso.instituicao).order_by("nome")
