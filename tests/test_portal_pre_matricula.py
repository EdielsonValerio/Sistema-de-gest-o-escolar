"""Acesso automático ao Portal do Responsável na pré-matrícula online (login = CPF, link de ativação por e-mail).

Cenários: responsável novo / já cadastrado sem acesso / já com acesso / outro filho / CPF com e-mail diferente / e-mail
repetido / falha de envio / reenvio / duplicidade / acesso indevido / isolamento entre escolas."""
import re
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import RegistroAuditoria
from apps.portal import services as sv
from apps.portal.models import AcessoAluno, AcessoResponsavel, ConfiguracaoPortal
from apps.students.models import Aluno, AlunoResponsavelFinanceiro, LinkPreMatricula, Responsavel
from apps.students.services import buscar_responsavel_por_documento

from .helpers import criar_aluno, criar_instituicao, criar_turma_oficial, criar_usuario

CPF = "529.982.247-25"
DIG = "52998224725"
CPF_B = "111.444.777-35"
SENHA = "Uma-senha-bem-forte-2027!"
HASH = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(PASSWORD_HASHERS=HASH)
class Base(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        self.inst = criar_instituicao("Colégio Aurora")
        self.sec = criar_usuario(self.inst, "Secretaria")
        self.turma = criar_turma_oficial(self.inst, nome="1º Ano A")
        self.ano = self.turma.ano_letivo
        self.serie = self.turma.serie_ofertada.serie_referencia
        self.link = LinkPreMatricula.objects.create(instituicao=self.inst)
        self.url = reverse("students:pre_matricula_publica", args=[self.link.token])
        self.cfg = ConfiguracaoPortal.obter(self.inst)
        self.cfg.ativo = True
        self.cfg.save()
        self.anon = Client()

    def enviar(self, nome="Pedro Souza", **kw):
        d = {"ano_letivo": self.ano.pk, "serie": self.serie.pk, "nome": nome, "data_nascimento": "2015-05-10",
             "sexo": "M", "nacionalidade": "Brasileira", "nome_mae": "Ana Souza", "cpf_mae": CPF,
             "responsavel_legal": "PAIS", "resp_tipo": "MAE", "resp_email": "ana@exemplo.com", "aceite": "on"}
        d.update(kw)
        return self.anon.post(self.url, d)

    def responsavel(self, cpf=CPF, email="registrado@exemplo.com", inst=None, nome="Ana Souza"):
        return Responsavel.objects.create(instituicao=inst or self.inst, nome=nome, documento=cpf,
                                          email_cobranca=email)

    def acesso_com_senha(self, resp, inst=None):
        a = sv.criar_acesso(resp, self.sec)
        a.liberado = True
        a.definir_senha(SENHA)
        a.save()
        return a

    def staff(self, user):
        c = Client()
        c.force_login(user)
        s = c.session
        s["escola_id"] = user.perfil.instituicao_id
        s.save()
        return c

    def logar(self, login=DIG, senha=SENHA):
        c = Client()
        r = c.post(reverse("portal:login", args=[self.cfg.slug]), {"cpf": login, "senha": senha})
        return c, r


class ResponsavelNovoTests(Base):
    def test_cria_acesso_liberado_sem_senha_e_envia_link_de_ativacao(self):
        r = self.enviar()
        self.assertEqual(r.status_code, 302)
        aluno = Aluno.objects.get(nome="Pedro Souza")
        resp = Responsavel.objects.get(instituicao=self.inst, documento=CPF)
        ac = AcessoResponsavel.objects.get(responsavel=resp)
        self.assertEqual((ac.login, ac.liberado, ac.tem_senha), (DIG, True, False))  # login = CPF só com dígitos
        v = AcessoAluno.objects.get(acesso=ac, aluno=aluno)
        self.assertEqual((v.financeiro, v.pedagogico), (True, False))
        self.assertEqual(resp.email_cobranca, "ana@exemplo.com")

        self.assertEqual(len(mail.outbox), 1)
        m = mail.outbox[0]
        self.assertEqual(m.to, ["ana@exemplo.com"])
        self.assertEqual(m.subject, "Acesso ao Portal do Responsável – Cadastro realizado com sucesso")
        for trecho in ("Olá, Ana Souza!", "Pedro Souza", "Colégio Aurora", f"Login: {DIG}",
                       reverse("portal:login", args=[self.cfg.slug]), "/portal/convite/"):
            self.assertIn(trecho, m.body)
        self.assertEqual((ac.email_acesso_situacao, ac.email_acesso_tipo), ("ENVIADO", "ACESSO"))
        self.assertIsNotNone(ac.email_acesso_em)

    def test_link_de_ativacao_define_a_senha_e_o_portal_abre_com_o_cpf(self):
        self.enviar()
        token = re.search(r"/portal/convite/([\w-]+)/", mail.outbox[0].body).group(1)
        c = Client()
        self.assertEqual(c.get(reverse("portal:convite", args=[token])).status_code, 200)
        r = c.post(reverse("portal:convite", args=[token]), {"senha1": SENHA, "senha2": SENHA})
        self.assertEqual(r.status_code, 302)
        ac = AcessoResponsavel.objects.get(login=DIG)
        self.assertTrue(ac.tem_senha)
        self.assertNotIn(SENHA, ac.senha_hash)  # só o hash
        self.assertEqual(c.get(reverse("portal:convite", args=[token])).status_code, 404)  # uso único
        c2, r = self.logar()
        self.assertEqual(r.status_code, 302)
        self.assertContains(c2.get(reverse("portal:inicio")), "Pedro Souza")

    def test_nenhuma_senha_ou_link_vai_para_o_banco_o_log_ou_a_auditoria(self):
        self.enviar()
        token = re.search(r"/portal/convite/([\w-]+)/", mail.outbox[0].body).group(1)
        ac = AcessoResponsavel.objects.get(login=DIG)
        self.assertNotIn(token, ac.convite_hash)  # só o hash do token
        for reg in RegistroAuditoria.objects.filter(instituicao=self.inst):
            self.assertNotIn(token, f"{reg.descricao} {reg.dados}")

    def test_cpf_invalido_nao_cria_nada(self):
        r = self.enviar(cpf_mae="111.111.111-11")
        self.assertEqual(r.status_code, 200)
        self.assertEqual((Aluno.objects.count(), AcessoResponsavel.objects.count(), len(mail.outbox)), (0, 0, 0))

    def test_sem_cpf_o_cadastro_conclui_sem_acesso(self):
        r = self.enviar(cpf_mae="")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Aluno.objects.filter(nome="Pedro Souza").exists())
        self.assertEqual((AcessoResponsavel.objects.count(), len(mail.outbox)), (0, 0))

    def test_responsavel_pessoa_juridica_nao_recebe_acesso(self):
        r = self.enviar(resp_tipo="OUTRO", resp_nome="Empresa X", resp_tipo_pessoa="PJ",
                        resp_documento="11.222.333/0001-81", resp_email="rh@empresa.com")
        self.assertEqual(r.status_code, 302)
        self.assertEqual((AcessoResponsavel.objects.count(), len(mail.outbox)), (0, 0))

    def test_portal_desativado_ou_modulo_desligado_nao_envia_nada(self):
        self.cfg.ativo = False
        self.cfg.save()
        self.assertEqual(self.enviar().status_code, 302)
        self.assertEqual((AcessoResponsavel.objects.count(), len(mail.outbox)), (0, 0))
        self.cfg.ativo = True
        self.cfg.save()
        self.inst.modulos = [m for m in self.inst.modulos if m != "portal"]
        self.inst.save()
        self.assertEqual(self.enviar(nome="Outro Aluno", cpf_mae=CPF_B).status_code, 302)
        self.assertEqual((AcessoResponsavel.objects.count(), len(mail.outbox)), (0, 0))


class ResponsavelJaCadastradoTests(Base):
    def test_sem_usuario_cria_so_o_acesso_e_envia_para_o_email_cadastrado(self):
        resp = self.responsavel()
        self.enviar(resp_email="outro-email@exemplo.com")  # CPF já cadastrado, e-mail diferente
        self.assertEqual(Responsavel.objects.filter(instituicao=self.inst, documento=CPF).count(), 1)
        self.assertEqual(AcessoResponsavel.objects.filter(responsavel=resp).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["registrado@exemplo.com"])  # nunca o e-mail digitado no formulário
        self.assertNotIn("outro-email@exemplo.com", " ".join(sum((m.to for m in mail.outbox), [])))
        resp.refresh_from_db()
        self.assertEqual(resp.email_cobranca, "registrado@exemplo.com")  # cadastro existente preservado

    def test_cpf_gravado_so_com_digitos_e_reconhecido_sem_duplicar(self):
        resp = self.responsavel(cpf=DIG)
        self.enviar()  # o formulário envia formatado
        self.assertEqual(Responsavel.objects.filter(instituicao=self.inst).count(), 1)
        self.assertEqual(AcessoResponsavel.objects.get().responsavel_id, resp.pk)
        self.assertEqual(AlunoResponsavelFinanceiro.objects.get(aluno__nome="Pedro Souza").responsavel_id, resp.pk)

    def test_sem_email_cadastrado_cria_o_acesso_mas_nao_usa_o_email_digitado(self):
        resp = self.responsavel(email="")
        self.enviar(resp_email="alguem@exemplo.com")
        ac = AcessoResponsavel.objects.get(responsavel=resp)
        self.assertEqual((ac.email_acesso_situacao, len(mail.outbox)), ("SEM_EMAIL", 0))
        resp.refresh_from_db()
        self.assertEqual(resp.email_cobranca, "")

    def test_email_cadastrado_invalido_nao_envia(self):
        resp = self.responsavel(email="isto-nao-e-email")
        self.enviar()
        self.assertEqual(AcessoResponsavel.objects.get(responsavel=resp).email_acesso_situacao, "SEM_EMAIL")
        self.assertEqual(len(mail.outbox), 0)

    def test_email_repetido_em_outro_responsavel_nao_impede_nem_mistura(self):
        outro = self.responsavel(cpf=CPF_B, email="mesmo@exemplo.com", nome="Beto")
        sv.criar_acesso(outro, self.sec)
        self.enviar(resp_email="mesmo@exemplo.com")
        self.assertEqual(AcessoResponsavel.objects.count(), 2)
        self.assertEqual(sorted(AcessoResponsavel.objects.values_list("login", flat=True)),
                         sorted([DIG, "11144477735"]))
        self.assertEqual(len(mail.outbox), 1)


class ResponsavelComAcessoTests(Base):
    def test_so_vincula_e_avisa_sem_tocar_nas_credenciais(self):
        resp = self.responsavel()
        ac = self.acesso_com_senha(resp)
        hash_antes = ac.senha_hash
        self.enviar()
        ac.refresh_from_db()
        self.assertEqual(ac.senha_hash, hash_antes)  # senha preservada
        self.assertEqual((ac.convite_hash, ac.convite_expira), ("", None))  # nenhum convite novo
        self.assertEqual(AcessoResponsavel.objects.count(), 1)
        self.assertTrue(AcessoAluno.objects.filter(acesso=ac, aluno__nome="Pedro Souza").exists())
        self.assertEqual(len(mail.outbox), 1)
        m = mail.outbox[0]
        self.assertEqual((m.to, m.subject), (["registrado@exemplo.com"], "Novo aluno vinculado ao seu Portal do Responsável"))
        self.assertIn("Pedro Souza", m.body)
        self.assertIn(reverse("portal:login", args=[self.cfg.slug]), m.body)
        self.assertNotIn("/portal/convite/", m.body)
        self.assertEqual((ac.email_acesso_tipo, ac.email_acesso_situacao), ("ALUNO", "ENVIADO"))
        c, r = self.logar()  # a senha de sempre continua valendo
        self.assertEqual(r.status_code, 302)

    def test_outro_filho_aparece_no_mesmo_acesso(self):
        self.enviar()
        ac = AcessoResponsavel.objects.get(login=DIG)
        ac.definir_senha(SENHA)
        ac.save()
        mail.outbox.clear()
        self.enviar(nome="Maria Souza")
        self.assertEqual(AcessoResponsavel.objects.count(), 1)
        self.assertEqual(AcessoAluno.objects.filter(acesso=ac).count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Novo aluno vinculado ao seu Portal do Responsável")
        c, _ = self.logar()
        pagina = c.get(reverse("portal:inicio"))
        self.assertContains(pagina, "Pedro Souza")
        self.assertContains(pagina, "Maria Souza")

    def test_acesso_revogado_pela_escola_nao_e_reativado_e_nao_recebe_email(self):
        resp = self.responsavel()
        ac = self.acesso_com_senha(resp)
        ac.liberado, ac.revogado_em = False, timezone.now()
        ac.save()
        self.enviar()
        ac.refresh_from_db()
        self.assertFalse(ac.liberado)
        self.assertEqual(len(mail.outbox), 0)

    def test_acesso_criado_pela_escola_e_ainda_nao_liberado_continua_assim(self):
        resp = self.responsavel()
        ac = sv.criar_acesso(resp, self.sec)  # criado, não liberado
        self.enviar()
        ac.refresh_from_db()
        self.assertFalse(ac.liberado)
        self.assertEqual(len(mail.outbox), 0)


class DuplicidadeEFalhaTests(Base):
    def test_reprocessar_nao_duplica_acesso_vinculo_nem_email(self):
        self.enviar()
        aluno = Aluno.objects.get(nome="Pedro Souza")
        self.assertEqual(sv.acesso_na_pre_matricula(aluno, request=None), "CONVITE_PENDENTE")
        ac = AcessoResponsavel.objects.get()
        ac.definir_senha(SENHA)
        ac.save()
        self.assertEqual(sv.acesso_na_pre_matricula(aluno), "JA_VINCULADO")
        self.assertEqual((AcessoResponsavel.objects.count(), AcessoAluno.objects.count(), len(mail.outbox)), (1, 1, 1))

    def test_criar_o_usuario_duas_vezes_e_recusado(self):
        resp = self.responsavel()
        sv.criar_acesso(resp, self.sec)
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            sv.criar_acesso(resp, self.sec)

    def test_falha_no_envio_nao_desfaz_o_cadastro_e_e_registrada_sem_segredos(self):
        with mock.patch("apps.portal.services.send_mail", side_effect=Exception("smtp caiu: segredo-123")):
            with self.assertLogs("apps.portal.services", level="WARNING") as logs:
                r = self.enviar()
        self.assertEqual(r.status_code, 302)  # a família conclui normalmente
        aluno = Aluno.objects.get(nome="Pedro Souza")
        ac = AcessoResponsavel.objects.get(login=DIG)
        self.assertEqual(ac.email_acesso_situacao, "FALHA")
        self.assertTrue(AcessoAluno.objects.filter(acesso=ac, aluno=aluno).exists())
        saida = " ".join(logs.output)
        self.assertNotIn("segredo-123", saida)
        self.assertNotIn("/portal/convite/", saida)
        reg = RegistroAuditoria.objects.get(acao="PORTAL_EMAIL_ACESSO")
        self.assertEqual(reg.dados["situacao"], "FALHA")

    def test_erro_inesperado_no_acesso_nao_derruba_a_pre_matricula(self):
        with mock.patch("apps.portal.services.acesso_na_pre_matricula", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.students.views_prematricula", level="WARNING"):
                r = self.enviar()
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Aluno.objects.filter(nome="Pedro Souza").exists())


class ReenvioTests(Base):
    def falhar_o_primeiro(self):
        with mock.patch("apps.portal.services.send_mail", side_effect=Exception("smtp caiu")):
            with self.assertLogs("apps.portal.services", level="WARNING"):
                self.enviar()
        return AcessoResponsavel.objects.get(login=DIG)

    def test_secretaria_ve_a_falha_e_reenvia(self):
        ac = self.falhar_o_primeiro()
        c = self.staff(self.sec)
        pagina = c.get(reverse("portal:acesso", args=[ac.responsavel_id]))
        self.assertContains(pagina, "Falha no envio")
        r = c.post(reverse("portal:acesso", args=[ac.responsavel_id]), {"acao": "convite"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"Login: {DIG}", mail.outbox[0].body)
        ac.refresh_from_db()
        self.assertEqual(ac.email_acesso_situacao, "ENVIADO")
        self.assertContains(c.get(reverse("portal:acesso", args=[ac.responsavel_id])), "Enviado")

    def test_reenvio_exige_permissao(self):
        ac = self.falhar_o_primeiro()
        c = self.staff(criar_usuario(self.inst, "Consulta"))
        r = c.post(reverse("portal:acesso", args=[ac.responsavel_id]), {"acao": "convite"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_reenvio_de_outra_escola_e_bloqueado(self):
        ac = self.falhar_o_primeiro()
        outra = criar_instituicao("Escola B")
        c = self.staff(criar_usuario(outra, "Secretaria"))
        r = c.post(reverse("portal:acesso", args=[ac.responsavel_id]), {"acao": "convite"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(len(mail.outbox), 0)


class IsolamentoTests(Base):
    def test_responsavel_so_ve_os_alunos_vinculados_a_ele(self):
        self.enviar()
        ac = AcessoResponsavel.objects.get(login=DIG)
        ac.definir_senha(SENHA)
        ac.save()
        alheio = criar_aluno(self.inst, self.sec, nome="Aluno Alheio")
        r_alheio = self.responsavel(cpf=CPF_B, nome="Beto")
        AlunoResponsavelFinanceiro.objects.create(aluno=alheio, responsavel=r_alheio, parentesco="PAI")
        c, _ = self.logar()
        self.assertEqual(c.get(reverse("portal:aluno", args=[alheio.pk])).status_code, 404)
        self.assertNotContains(c.get(reverse("portal:inicio")), "Aluno Alheio")

    def test_mesmo_cpf_em_outra_escola_e_independente(self):
        outra = criar_instituicao("Escola B")
        cfg_b = ConfiguracaoPortal.obter(outra)
        cfg_b.ativo = True
        cfg_b.save()
        resp_b = self.responsavel(inst=outra, email="b@exemplo.com")
        ac_b = self.acesso_com_senha(resp_b)
        hash_b = ac_b.senha_hash
        self.enviar()
        self.assertEqual(AcessoResponsavel.objects.filter(instituicao=self.inst).count(), 1)
        ac_b.refresh_from_db()
        self.assertEqual((ac_b.senha_hash, ac_b.alunos.count()), (hash_b, 0))
        self.assertEqual(Responsavel.objects.filter(documento=CPF).count(), 2)  # um por escola

    def test_busca_de_responsavel_por_documento_compara_so_digitos_e_respeita_a_escola(self):
        r = self.responsavel(cpf=DIG)
        outra = criar_instituicao("Escola C")
        self.assertEqual(buscar_responsavel_por_documento(self.inst, CPF), r)
        self.assertEqual(buscar_responsavel_por_documento(self.inst, DIG), r)
        self.assertIsNone(buscar_responsavel_por_documento(outra, CPF))
        self.assertIsNone(buscar_responsavel_por_documento(self.inst, ""))
