"""Pré-matrícula online com cobrança da 1ª parcela e efetivação da matrícula (automática ou manual)."""
import uuid
from datetime import timedelta
from decimal import Decimal
from itertools import count
from unittest import mock

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import RegistroAuditoria
from apps.billing import services as bill
from apps.billing.models import Cobranca
from apps.billing.providers.simulado import Simulado
from apps.core.models import ConfiguracaoGeral
from apps.enrollments.models import Matricula
from apps.finance import services as fin
from apps.finance.forms import PlanoForm
from apps.finance.models import Desconto, Parcela, Recebimento
from apps.students.forms import PreMatriculaForm
from apps.students.models import Aluno, LinkPreMatricula, Responsavel

from .helpers import criar_aluno, criar_instituicao, criar_plano, criar_turma_oficial, criar_usuario

D = Decimal
CPF_MAE = "529.982.247-25"
CPF_ALUNO = "111.444.777-35"
_n = count(1)


def configurar(inst, automatica):
    cfg, _ = ConfiguracaoGeral.objects.get_or_create(instituicao=inst)
    cfg.matricular_apos_primeira_parcela = automatica
    cfg.save()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Base(TestCase):
    """Escola com um plano que cobra a 1ª parcela na pré-matrícula (R$ 1.200 em 4x)."""

    def setUp(self):
        cache.clear()
        self.anon = Client()
        self.montar()

    def montar(self, nome="Colégio Aurora", automatica=False, parcelas=4, total="1200.00", **plano_kw):
        inst = criar_instituicao(nome)
        self.inst = inst
        self.adm = criar_usuario(inst, "Administrador")
        self.sec = criar_usuario(inst, "Secretaria")
        self.fin_user = criar_usuario(inst, "Financeiro")
        self.cons = criar_usuario(inst, "Consulta")
        n = next(_n)
        self.turma = criar_turma_oficial(inst, numero=n, nome=f"1º Ano {n}")
        self.ano = self.turma.ano_letivo
        self.serie = self.turma.serie_ofertada.serie_referencia
        plano_kw.setdefault("primeira", timezone.localdate() + timedelta(days=20))
        self.plano = criar_plano(inst, self.turma, total=total, parcelas=parcelas, dia=10,
                                 cobrar_primeira_parcela_na_pre_matricula=True, **plano_kw)
        configurar(inst, automatica)
        self.link = LinkPreMatricula.objects.create(instituicao=inst)
        self.url = reverse("students:pre_matricula_publica", args=[self.link.token])
        return inst

    def dados(self, nome="Pedro Souza", **kw):
        d = {"ano_letivo": self.ano.pk, "serie": self.serie.pk, "turma": self.turma.pk, "plano": self.plano.pk,
             "nome": nome, "data_nascimento": "2015-05-10", "sexo": "M", "nacionalidade": "Brasileira",
             "nome_mae": "Ana Souza", "cpf_mae": CPF_MAE, "responsavel_legal": "PAIS", "resp_tipo": "MAE",
             "aceite": "on"}
        d.update(kw)
        return d

    def enviar(self, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return self.anon.post(self.url, self.dados(**kw))

    def pre_matricular(self, **kw):
        r = self.enviar(**kw)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        aluno = Aluno.objects.get(instituicao=self.inst, nome=kw.get("nome", "Pedro Souza"))
        return aluno, aluno.matriculas.get(), aluno.parcelas.get(numero=1)

    def ativar_banco(self):
        cfg = bill.configuracao(self.inst)
        bill.salvar_configuracao(self.inst, {"provedor": "SIMULADO", "ambiente": "SANDBOX"}, self.adm)
        teste = bill.gerar_boleto_teste(cfg, self.adm, pagador_nome="Diretora", pagador_documento=CPF_MAE)
        Simulado.simular_pagamento(teste.id_externo)
        bill.consultar_e_baixar(teste, self.adm)
        bill.ativar_cobranca(cfg, self.adm)

    def pagar_no_banco(self, parcela):
        cob = Cobranca.objects.get(parcela=parcela, status=Cobranca.Status.PENDENTE)
        Simulado.simular_pagamento(cob.id_externo)
        return bill.consultar_e_baixar(cob)

    def pagar_no_caixa(self, parcela, token=None):
        parcela.refresh_from_db()
        return fin.registrar_recebimento(aluno=parcela.aluno, itens=[(parcela.pk, parcela.saldo)], forma="PIX",
                                         valor_recebido=None, usuario=self.fin_user,
                                         token=token or uuid.uuid4())

    def logar(self, user):
        c = Client()
        c.force_login(user)
        s = c.session
        s["escola_id"] = user.perfil.instituicao_id
        s.save()
        return c

    def url_efetivar(self, m):
        return reverse("enrollments:acao", args=[m.pk, "efetivar"])


# --------------------------------------------------------------------------- 1. comportamento atual preservado
class SemCobrancaAntecipadaTests(Base):
    def test_plano_sem_a_opcao_mantem_o_fluxo_atual(self):
        self.plano.cobrar_primeira_parcela_na_pre_matricula = False
        self.plano.save()
        form = PreMatriculaForm(instituicao=self.inst)
        self.assertNotIn("plano", form.fields)
        self.assertNotIn("turma", form.fields)
        d = self.dados()
        d.pop("turma"), d.pop("plano")
        r = self.anon.post(self.url, d)
        self.assertEqual(r.status_code, 302)
        aluno = Aluno.objects.get(nome="Pedro Souza")
        self.assertTrue(aluno.pre_matricula_online)
        self.assertFalse(aluno.matriculas.exists())
        self.assertFalse(aluno.parcelas.exists())

    def test_serie_sem_plano_com_cobranca_antecipada_segue_o_fluxo_antigo(self):
        outra = criar_turma_oficial(self.inst, codigo_serie="EF1-02", numero=next(_n))
        d = self.dados(serie=outra.serie_ofertada.serie_referencia.pk)
        d.pop("turma"), d.pop("plano")
        self.assertEqual(self.anon.post(self.url, d).status_code, 302)
        self.assertFalse(Aluno.objects.get(nome="Pedro Souza").matriculas.exists())

    def test_matricula_manual_continua_gerando_todas_as_parcelas(self):
        aluno = criar_aluno(self.inst, self.sec)
        resp = Responsavel.objects.create(instituicao=self.inst, nome="Resp", documento=CPF_MAE)
        m = Matricula.objects.get(pk=fin.matricular_com_cobranca(
            aluno=aluno, turma=self.turma, usuario=self.sec, plano=self.plano, responsavel=resp)[0].pk)
        self.assertEqual(m.status, "ATIVA")
        self.assertEqual(m.parcelas.count(), 4)
        self.assertFalse(m.pre_matricula_online)


# --------------------------------------------------------------------------- 2/3. formulário público
class FormularioPublicoTests(Base):
    def test_form_oferece_turma_e_plano_e_exige_quando_a_serie_tem_plano(self):
        form = PreMatriculaForm(instituicao=self.inst)
        self.assertIn("plano", form.fields)
        self.assertEqual([o["turma"] for o in form.opcoes_turma_plano()], [self.turma.pk])
        r = self.anon.post(self.url, self.dados(turma="", plano=""))
        self.assertEqual(r.status_code, 200)
        self.assertIn("turma", r.context["form"].errors)
        self.assertIn("plano", r.context["form"].errors)
        self.assertFalse(Aluno.objects.filter(nome="Pedro Souza").exists())

    def test_pagina_traz_os_dados_para_o_filtro_em_cascata(self):
        r = self.anon.get(self.url)
        self.assertContains(r, 'id="opcoes-turma-plano"')
        self.assertContains(r, "Plano de pagamento")

    def test_plano_de_outra_turma_e_recusado(self):
        outra = criar_turma_oficial(self.inst, numero=next(_n))
        outro = criar_plano(self.inst, outra, nome="Outro", cobrar_primeira_parcela_na_pre_matricula=True,
                            primeira=timezone.localdate() + timedelta(days=20))
        r = self.anon.post(self.url, self.dados(plano=outro.pk))
        self.assertEqual(r.status_code, 200)
        self.assertIn("plano", r.context["form"].errors)

    def test_plano_de_outra_escola_nao_e_aceito(self):
        plano_a = self.plano
        self.montar("Outra Escola")
        r = self.anon.post(self.url, self.dados(plano=plano_a.pk))
        self.assertEqual(r.status_code, 200)
        self.assertIn("plano", r.context["form"].errors)

    def test_turma_lotada_nao_e_oferecida(self):
        self.turma.capacidade = 1
        self.turma.save()
        outro = criar_aluno(self.inst, self.sec)
        Matricula.objects.create(instituicao=self.inst, aluno=outro, turma=self.turma, tipo="OFICIAL",
                                 ano_letivo=self.ano, status="ATIVA", data_ingresso=timezone.localdate())
        form = PreMatriculaForm(instituicao=self.inst)
        self.assertNotIn("plano", form.fields)

    def test_exige_cpf_do_responsavel_quando_ha_cobranca_bancaria_ativa(self):
        self.ativar_banco()
        r = self.anon.post(self.url, self.dados(cpf_mae=""))
        self.assertEqual(r.status_code, 200)
        self.assertIn("resp_tipo", r.context["form"].errors)

    def test_turma_lotada_na_hora_do_envio_nao_grava_nada(self):
        self.turma.capacidade = 1
        self.turma.save()
        form = PreMatriculaForm(self.dados(), instituicao=self.inst)
        self.assertTrue(form.is_valid(), form.errors)
        outro = criar_aluno(self.inst, self.sec)  # a última vaga é ocupada entre a abertura e o envio
        Matricula.objects.create(instituicao=self.inst, aluno=outro, turma=self.turma, tipo="OFICIAL",
                                 ano_letivo=self.ano, status="ATIVA", data_ingresso=timezone.localdate())
        r = self.anon.post(self.url, self.dados())
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Aluno.objects.filter(nome="Pedro Souza").exists())


# --------------------------------------------------------------------------- 4. geração só da 1ª parcela
class PrimeiraParcelaTests(Base):
    def test_gera_matricula_pendente_contrato_e_somente_a_primeira_parcela(self):
        aluno, m, p1 = self.pre_matricular()
        self.assertTrue(aluno.pre_matricula_online)
        self.assertEqual((m.status, m.tipo, m.pre_matricula_online), ("PENDENTE", "OFICIAL", True))
        self.assertEqual(m.turma, self.turma)
        self.assertEqual(Parcela.objects.filter(aluno=aluno).count(), 1)
        self.assertEqual((p1.numero, p1.valor_devido, p1.matricula, p1.aluno), (1, D("300.00"), m, aluno))
        self.assertEqual(m.contrato.quantidade_parcelas, 4)
        self.assertEqual(m.contrato.parcelas_pendentes_de_geracao, 3)
        self.assertEqual(p1.responsavel, aluno.responsavel_financeiro_atual)
        self.assertEqual(m.situacao_pre_matricula[0], "AGUARDANDO_PAGAMENTO")
        self.assertTrue(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_COBRANCA_GERADA").exists())

    def test_vencimento_usa_a_data_do_plano_ou_3_dias_se_ela_ja_passou(self):
        _, _, p1 = self.pre_matricular()
        self.assertEqual(p1.vencimento, self.plano.data_primeira_parcela)
        self.plano.data_primeira_parcela = timezone.localdate() - timedelta(days=30)
        self.plano.save()
        _, _, p2 = self.pre_matricular(nome="Maria Souza")
        self.assertEqual(p2.vencimento, timezone.localdate() + timedelta(days=3))

    def test_registra_o_boleto_da_1a_parcela_quando_a_cobranca_esta_ativa(self):
        self.ativar_banco()
        _, _, p1 = self.pre_matricular()
        cob = Cobranca.objects.get(parcela=p1)
        self.assertEqual((cob.status, cob.valor), ("PENDENTE", D("300.00")))
        self.assertEqual(Cobranca.objects.filter(parcela__aluno=p1.aluno).count(), 1)

    def test_desconto_automatico_entra_na_primeira_parcela(self):
        Desconto.objects.create(instituicao=self.inst, nome="Pontualidade", tipo="PERCENTUAL", valor=D("10"),
                                todos_os_planos=True, acumulativo=True)
        _, _, p1 = self.pre_matricular()
        self.assertEqual((p1.valor_original, p1.desconto, p1.valor_devido), (D("300.00"), D("30.00"), D("270.00")))


# --------------------------------------------------------------------------- 5. confirmação do pagamento
class ConfirmacaoDoPagamentoTests(Base):
    def test_boleto_gerado_nao_efetiva(self):
        configurar(self.inst, True)
        self.ativar_banco()
        aluno, m, p1 = self.pre_matricular()
        self.assertEqual(Cobranca.objects.get(parcela=p1).status, "PENDENTE")
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")
        self.assertEqual(aluno.parcelas.count(), 1)

    def test_pendente_nao_efetiva_nem_manualmente(self):
        _, m, _ = self.pre_matricular()
        c = self.logar(self.sec)
        r = c.post(self.url_efetivar(m))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "ainda não foi paga")
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")
        self.assertEqual(m.parcelas.count(), 1)

    def test_pagamento_parcial_nao_efetiva(self):
        configurar(self.inst, True)
        self.inst.refresh_from_db()
        aluno, m, p1 = self.pre_matricular()
        fin.registrar_recebimento(aluno=aluno, itens=[(p1.pk, D("100.00"))], forma="PIX", valor_recebido=None,
                                  usuario=self.fin_user, token=uuid.uuid4())
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")
        self.assertEqual(m.parcelas.count(), 1)

    def test_cobranca_cancelada_nao_efetiva(self):
        aluno, m, p1 = self.pre_matricular()
        fin.cancelar_parcela(p1, self.fin_user, "Desistência")
        m.refresh_from_db()
        self.assertEqual(m.situacao_pre_matricula[0], "COBRANCA_CANCELADA")
        c = self.logar(self.sec)
        self.assertContains(c.post(self.url_efetivar(m)), "ainda não foi paga")
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")

    def test_boleto_cancelado_no_banco_nao_efetiva(self):
        configurar(self.inst, True)
        self.ativar_banco()
        _, m, p1 = self.pre_matricular()
        cob = Cobranca.objects.get(parcela=p1)
        bill.cancelar_cobranca(cob, self.adm, "teste")
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")
        self.assertEqual(m.parcelas.count(), 1)

    def test_pagamento_registrado_duas_vezes_nao_duplica_nada(self):
        configurar(self.inst, True)
        self.ativar_banco()
        aluno, m, p1 = self.pre_matricular()
        cob = self.pagar_no_banco(p1)
        self.assertEqual(cob.status, "PAGA")
        bill.baixar_cobranca(cob)  # aviso repetido do banco
        bill.consultar_e_baixar(cob)  # conciliação repetida
        self.assertEqual(Recebimento.objects.filter(aluno=aluno).count(), 1)
        self.assertEqual(aluno.parcelas.count(), 4)
        self.assertEqual(sorted(aluno.parcelas.values_list("numero", flat=True)), [1, 2, 3, 4])
        self.assertEqual(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_EFETIVADA").count(), 1)
        self.assertEqual(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_PAGA").count(), 1)

    def test_mesmo_token_de_recebimento_no_caixa_nao_duplica(self):
        configurar(self.inst, True)
        aluno, m, p1 = self.pre_matricular()
        token = uuid.uuid4()
        self.pagar_no_caixa(p1, token=token)
        fin.registrar_recebimento(aluno=aluno, itens=[(p1.pk, D("300.00"))], forma="PIX", valor_recebido=None,
                                  usuario=self.fin_user, token=token)
        self.assertEqual(aluno.parcelas.count(), 4)
        self.assertEqual(Recebimento.objects.filter(aluno=aluno).count(), 1)


# --------------------------------------------------------------------------- 6. efetivação automática
class EfetivacaoAutomaticaTests(Base):
    def setUp(self):
        super().setUp()
        configurar(self.inst, True)
        self.ativar_banco()

    def test_pago_no_banco_efetiva_e_gera_as_demais_parcelas(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_banco(p1)
        m.refresh_from_db()
        aluno.refresh_from_db()
        self.assertEqual(m.status, "ATIVA")
        self.assertFalse(aluno.pre_matricula_online)
        parcelas = list(aluno.parcelas.order_by("numero"))
        self.assertEqual([p.numero for p in parcelas], [1, 2, 3, 4])
        self.assertTrue(all(p.matricula_id == m.pk and p.aluno_id == aluno.pk and p.contrato_id == m.contrato.pk
                            for p in parcelas))
        self.assertEqual(sum(p.valor_original for p in parcelas), D("1200.00"))
        self.assertEqual(parcelas[0].pk, p1.pk)  # a 1ª parcela paga é preservada
        self.assertEqual(parcelas[0].status, "QUITADA")
        self.assertTrue(all(p.status == "ABERTA" for p in parcelas[1:]))
        self.assertEqual(m.situacao_pre_matricula, None)
        for acao in ("PRE_MATRICULA_PAGA", "PRE_MATRICULA_EFETIVADA", "PRE_MATRICULA_FORMALIZADA", "PARCELAS_GERADAS",
                     "MATRICULA_ATIVADA"):
            self.assertTrue(RegistroAuditoria.objects.filter(acao=acao).exists(), acao)

    def test_demais_parcelas_seguem_o_cronograma_do_plano(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_banco(p1)
        venc = [p.vencimento for p in aluno.parcelas.order_by("numero")]
        esperado = fin.calcular_cronograma(valor_total=D("1200.00"), quantidade=4,
                                           data_primeira=self.plano.data_primeira_parcela, dia_vencimento=10)
        self.assertEqual(venc, [e["vencimento"] for e in esperado])

    def test_boletos_das_demais_parcelas_sao_registrados_sem_duplicar_o_primeiro(self):
        aluno, m, p1 = self.pre_matricular()
        with self.captureOnCommitCallbacks(execute=True):
            self.pagar_no_banco(p1)
        self.assertEqual(Cobranca.objects.filter(parcela__aluno=aluno, status="PENDENTE").count(), 3)
        self.assertEqual(Cobranca.objects.filter(parcela=p1).count(), 1)

    def test_pago_no_caixa_tambem_efetiva(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        m.refresh_from_db()
        self.assertEqual(m.status, "ATIVA")
        self.assertEqual(aluno.parcelas.count(), 4)

    def test_descontos_do_contrato_valem_para_as_demais_parcelas(self):
        d = Desconto.objects.create(instituicao=self.inst, nome="Pontualidade", tipo="PERCENTUAL", valor=D("10"),
                                    todos_os_planos=True, acumulativo=True)
        aluno, m, p1 = self.pre_matricular()
        d.valor = D("50")  # mudar o cadastro depois não altera o contrato
        d.save()
        self.pagar_no_caixa(p1)
        ps = list(aluno.parcelas.order_by("numero"))
        self.assertEqual([p.desconto for p in ps], [D("30.00")] * 4)
        self.assertEqual([p.descontos_condicionais.count() for p in ps], [1] * 4)

    def test_plano_editado_depois_nao_altera_as_demais_parcelas(self):
        aluno, m, p1 = self.pre_matricular()
        self.plano.valor_total = D("9999.00")
        self.plano.quantidade_parcelas = 2
        self.plano.save()
        self.pagar_no_caixa(p1)
        self.assertEqual(aluno.parcelas.count(), 4)
        self.assertEqual(sum(p.valor_original for p in aluno.parcelas.all()), D("1200.00"))

    def test_quantidades_diferentes_de_parcelas(self):
        for qtd in (1, 2, 3, 6, 12):
            plano = criar_plano(self.inst, criar_turma_oficial(self.inst, numero=next(_n) + 20), nome=f"P{qtd}",
                                total="1000.00", parcelas=qtd, primeira=timezone.localdate() + timedelta(days=15),
                                cobrar_primeira_parcela_na_pre_matricula=True)
            aluno = criar_aluno(self.inst, self.sec)
            resp = Responsavel.objects.create(instituicao=self.inst, nome=f"R{qtd}")
            m, _, p1 = fin.iniciar_pre_matricula_com_cobranca(aluno=aluno, turma=plano.turma, plano=plano,
                                                              responsavel=resp)
            self.assertEqual(aluno.parcelas.count(), 1)
            self.pagar_no_caixa(p1)
            m.refresh_from_db()
            self.assertEqual(m.status, "ATIVA")
            self.assertEqual(sorted(aluno.parcelas.values_list("numero", flat=True)), list(range(1, qtd + 1)), qtd)
            self.assertEqual(sum(p.valor_original for p in aluno.parcelas.all()), D("1000.00"))


# --------------------------------------------------------------------------- 7. efetivação manual
class EfetivacaoManualTests(Base):
    def setUp(self):
        super().setUp()
        configurar(self.inst, False)

    def test_pago_fica_aguardando_efetivacao_sem_gerar_parcelas(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        m.refresh_from_db()
        aluno.refresh_from_db()
        self.assertEqual((m.status, m.efetivar_ao_pagar), ("PENDENTE", False))
        self.assertEqual(m.situacao_pre_matricula[0], "PAGA_AGUARDANDO")
        self.assertTrue(aluno.pre_matricula_online)
        self.assertEqual(aluno.parcelas.count(), 1)
        self.assertTrue(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_PAGA").exists())
        self.assertFalse(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_EFETIVADA").exists())

    def test_secretaria_efetiva_e_gera_somente_as_restantes(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        c = self.logar(self.sec)
        self.assertContains(c.get(self.url_efetivar(m)), "Efetivar matrícula")
        r = c.post(self.url_efetivar(m))
        self.assertEqual(r.status_code, 302)
        m.refresh_from_db()
        aluno.refresh_from_db()
        self.assertEqual(m.status, "ATIVA")
        self.assertFalse(aluno.pre_matricula_online)
        self.assertEqual(sorted(aluno.parcelas.values_list("numero", flat=True)), [1, 2, 3, 4])
        self.assertEqual(aluno.parcelas.get(numero=1).pk, p1.pk)
        self.assertEqual(aluno.parcelas.get(numero=1).status, "QUITADA")
        self.assertEqual(Recebimento.objects.filter(aluno=aluno).count(), 1)
        ev = RegistroAuditoria.objects.get(acao="PRE_MATRICULA_EFETIVADA")
        self.assertEqual((ev.usuario, ev.dados["automatica"], ev.dados["parcelas_geradas"]), (self.sec, False, 3))

    def test_efetivar_de_novo_nao_duplica(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        c = self.logar(self.sec)
        c.post(self.url_efetivar(m))
        r = c.post(self.url_efetivar(m), follow=True)
        self.assertContains(r, "já estava efetivada")
        self.assertEqual(aluno.parcelas.count(), 4)
        self.assertEqual(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_EFETIVADA").count(), 1)

    def test_gerar_restantes_e_idempotente(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        fin.efetivar_pre_matricula(m, self.sec)
        self.assertEqual(fin.gerar_parcelas_restantes(m.contrato, self.sec), [])
        self.assertEqual(aluno.parcelas.count(), 4)

    def test_ativar_generico_e_bloqueado_para_pre_matricula_pendente(self):
        _, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        r = self.logar(self.adm).post(reverse("enrollments:acao", args=[m.pk, "ativar"]))
        self.assertContains(r, "Efetivar matrícula")
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")

    def test_cancelar_a_pre_matricula_pendente_libera_a_matricula_manual(self):
        aluno, m, p1 = self.pre_matricular()
        c = self.logar(self.sec)
        r = c.post(reverse("enrollments:acao", args=[m.pk, "cancelar"]),
                   {"justificativa": "Desistiu", "cancelar_parcelas": "on",
                    "data": timezone.localdate().isoformat()})
        self.assertEqual(r.status_code, 302)
        aluno.refresh_from_db()
        self.assertTrue(aluno.pre_matricula_online)  # volta ao fluxo manual da secretaria
        self.assertEqual(aluno.parcelas.get().status, "CANCELADA")


# --------------------------------------------------------------------------- 8. permissões e isolamento
class PermissaoEIsolamentoTests(Base):
    def prepara(self):
        aluno, m, p1 = self.pre_matricular()
        self.pagar_no_caixa(p1)
        return aluno, m

    def test_sem_permissao_e_bloqueado(self):
        _, m = self.prepara()
        for u in (self.cons, self.fin_user):
            self.assertEqual(self.logar(u).post(self.url_efetivar(m)).status_code, 403)
            self.assertEqual(self.logar(u).get(self.url_efetivar(m)).status_code, 403)
        self.assertEqual(Client().post(self.url_efetivar(m)).status_code, 302)  # sem login
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("PENDENTE", 1))

    def test_usuario_de_outra_escola_nao_enxerga_nem_efetiva(self):
        _, m = self.prepara()
        outra = criar_instituicao("Outra Escola")
        intruso = criar_usuario(outra, "Administrador")
        self.assertEqual(self.logar(intruso).post(self.url_efetivar(m)).status_code, 404)
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")

    def test_administrador_e_secretaria_podem(self):
        _, m = self.prepara()
        self.assertEqual(self.logar(self.adm).get(self.url_efetivar(m)).status_code, 200)
        self.assertEqual(self.logar(self.sec).get(self.url_efetivar(m)).status_code, 200)

    def test_duas_escolas_com_configuracoes_diferentes(self):
        configurar(self.inst, True)  # escola A: automática
        _, ma, pa = self.pre_matricular(nome="Aluno da A")
        a = self.inst
        self.montar("Escola B", automatica=False)
        _, mb, pb = self.pre_matricular(nome="Aluno da B")
        self.pagar_no_caixa(pb)
        self.inst = a
        self.pagar_no_caixa(pa)
        ma.refresh_from_db()
        mb.refresh_from_db()
        self.assertEqual((ma.status, ma.parcelas.count()), ("ATIVA", 4))
        self.assertEqual((mb.status, mb.parcelas.count()), ("PENDENTE", 1))

    def test_pagina_publica_de_pagamento_nao_vaza_entre_escolas(self):
        self.ativar_banco()
        _, m, p1 = self.pre_matricular()
        cob = Cobranca.objects.get(parcela=p1)
        outra = criar_instituicao("Outra Escola")
        link_b = LinkPreMatricula.objects.create(instituicao=outra)
        url_b = reverse("students:pre_matricula_pagamento", args=[link_b.token, cob.token])
        self.assertEqual(self.anon.get(url_b).status_code, 404)


# --------------------------------------------------------------------------- 9. configuração consultada na data da pré-matrícula
class ConfiguracaoNoMomentoTests(Base):
    def test_ligar_a_matricula_automatica_depois_nao_altera_processo_em_andamento(self):
        configurar(self.inst, False)
        aluno, m, p1 = self.pre_matricular()
        configurar(self.inst, True)
        self.pagar_no_caixa(p1)
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("PENDENTE", 1))

    def test_desligar_a_matricula_automatica_depois_nao_altera_processo_em_andamento(self):
        configurar(self.inst, True)
        aluno, m, p1 = self.pre_matricular()
        configurar(self.inst, False)
        self.pagar_no_caixa(p1)
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("ATIVA", 4))

    def test_desligar_a_opcao_do_plano_depois_nao_remove_nem_gera_cobrancas(self):
        aluno, m, p1 = self.pre_matricular()
        self.plano.cobrar_primeira_parcela_na_pre_matricula = False
        self.plano.save()
        self.assertEqual(aluno.parcelas.count(), 1)
        self.pagar_no_caixa(p1)
        self.assertEqual(aluno.parcelas.count(), 1)


# --------------------------------------------------------------------------- 10. falha e recuperação
class FalhaERecuperacaoTests(Base):
    def test_falha_na_geracao_mantem_o_pagamento_e_nao_deixa_estado_inconsistente(self):
        configurar(self.inst, True)
        aluno, m, p1 = self.pre_matricular()
        with mock.patch.object(fin, "gerar_parcelas_restantes", side_effect=RuntimeError("boom")):
            rec, criado = self.pagar_no_caixa(p1)
        self.assertTrue(criado)
        p1.refresh_from_db()
        m.refresh_from_db()
        aluno.refresh_from_db()
        self.assertEqual(p1.status, "QUITADA")  # o pagamento continua registrado
        self.assertEqual(m.status, "PENDENTE")  # nada ficou pela metade
        self.assertTrue(aluno.pre_matricula_online)
        self.assertEqual(aluno.parcelas.count(), 1)
        self.assertEqual(m.situacao_pre_matricula[0], "PAGA_AGUARDANDO")
        self.assertTrue(RegistroAuditoria.objects.filter(acao="PRE_MATRICULA_EFETIVACAO_FALHOU").exists())
        self.assertFalse(RegistroAuditoria.objects.filter(acao="MATRICULA_ATIVADA").exists())

        self.assertEqual(fin.efetivar_pre_matriculas_pagas(self.inst), 1)  # recuperação segura
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("ATIVA", 4))
        self.assertEqual(fin.efetivar_pre_matriculas_pagas(self.inst), 0)

    def test_falha_tambem_pode_ser_resolvida_pelo_botao(self):
        configurar(self.inst, True)
        aluno, m, p1 = self.pre_matricular()
        with mock.patch.object(fin, "gerar_parcelas_restantes", side_effect=RuntimeError("boom")):
            self.pagar_no_caixa(p1)
        r = self.logar(self.sec).post(self.url_efetivar(m))
        self.assertEqual(r.status_code, 302)
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("ATIVA", 4))

    def test_conciliacao_tambem_recupera(self):
        configurar(self.inst, True)
        self.ativar_banco()
        aluno, m, p1 = self.pre_matricular()
        with mock.patch.object(fin, "gerar_parcelas_restantes", side_effect=RuntimeError("boom")):
            self.pagar_no_banco(p1)
        m.refresh_from_db()
        self.assertEqual(m.status, "PENDENTE")
        bill.conciliar(self.inst)
        m.refresh_from_db()
        self.assertEqual((m.status, m.parcelas.count()), ("ATIVA", 4))

    def test_erro_na_criacao_da_matricula_nao_grava_aluno_nem_parcela(self):
        with mock.patch.object(fin, "contratar_plano", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.anon.post(self.url, self.dados())
        self.assertFalse(Aluno.objects.filter(nome="Pedro Souza").exists())
        self.assertFalse(Matricula.objects.exists())
        self.assertFalse(Parcela.objects.exists())


# --------------------------------------------------------------------------- páginas (responsável e escola)
class TelasTests(Base):
    def test_pagina_de_conclusao_mostra_valor_vencimento_e_situacao(self):
        self.ativar_banco()
        r = self.enviar()
        r = self.anon.get(r["Location"])
        self.assertContains(r, "R$ 300,00")
        self.assertContains(r, "Aguardando confirmação do pagamento")
        self.assertContains(r, self.plano.data_primeira_parcela.strftime("%d/%m/%Y"))
        self.assertContains(r, "Pix copia e cola")
        self.assertContains(r, "pagamento/")  # endereço para acompanhar depois
        self.assertEqual(r["Cache-Control"], "no-store")
        r2 = self.anon.get(r.request["PATH_INFO"])  # atualizar a página mantém as informações
        self.assertContains(r2, "R$ 300,00")

    def test_conclusao_sem_boleto_orienta_a_pagar_na_escola(self):
        r = self.anon.get(self.enviar()["Location"])
        self.assertContains(r, "R$ 300,00")
        self.assertContains(r, "ainda não está disponível")

    def test_pagina_de_acompanhamento_acompanha_o_pagamento_e_a_matricula(self):
        self.ativar_banco()
        configurar(self.inst, False)
        _, m, p1 = self.pre_matricular()
        cob = Cobranca.objects.get(parcela=p1)
        url = reverse("students:pre_matricula_pagamento", args=[self.link.token, cob.token])
        self.assertContains(self.anon.get(url), "Aguardando confirmação do pagamento")
        self.pagar_no_banco(p1)
        r = self.anon.get(url)
        self.assertContains(r, "Pagamento confirmado")
        self.assertContains(r, "concluirá a sua matrícula")
        self.assertNotContains(r, "Pix copia e cola")
        fin.efetivar_pre_matricula(m, self.sec)
        self.assertContains(self.anon.get(url), "Matrícula efetivada")

    def test_acompanhamento_exige_link_ativo_e_codigo_correto(self):
        self.ativar_banco()
        _, m, p1 = self.pre_matricular()
        cob = Cobranca.objects.get(parcela=p1)
        url = reverse("students:pre_matricula_pagamento", args=[self.link.token, cob.token])
        self.assertEqual(self.anon.get(url.replace(str(cob.token), "00000000-0000-4000-8000-000000000000")).status_code, 404)
        self.link.ativo = False
        self.link.save()
        self.assertEqual(self.anon.get(url).status_code, 404)

    def test_lista_filtra_e_marca_as_situacoes_para_a_escola(self):
        configurar(self.inst, False)
        _, m1, p1 = self.pre_matricular(nome="Aguardando Pgto")
        _, m2, p2 = self.pre_matricular(nome="Pago Aguardando")
        self.pagar_no_caixa(p2)
        c = self.logar(self.sec)
        r = c.get(reverse("enrollments:lista"), {"pre": "aguardando_pagamento"})
        self.assertContains(r, "Aguardando Pgto")
        self.assertNotContains(r, "Pago Aguardando")
        r = c.get(reverse("enrollments:lista"), {"pre": "paga_aguardando"})
        self.assertContains(r, "Pago Aguardando")
        self.assertContains(r, "Efetivar")
        self.assertNotContains(r, "Aguardando Pgto")

    def test_ficha_mostra_a_situacao_e_o_botao_efetivar(self):
        configurar(self.inst, False)
        aluno, m, p1 = self.pre_matricular()
        c = self.logar(self.sec)
        url = reverse("students:aluno_ficha", args=[aluno.pk])
        r = c.get(url)
        self.assertContains(r, "Aguardando pagamento")
        self.assertNotContains(r, "Efetivar matrícula")
        vincular = reverse("enrollments:vincular", args=[aluno.pk])
        self.assertNotContains(r, f'href="{vincular}"')  # sem "Vincular a turma" / "Matricular" oficial
        self.assertNotContains(r, f"{vincular}?tipo=OFICIAL")
        self.pagar_no_caixa(p1)
        r = c.get(url)
        self.assertContains(r, "Paga, aguardando efetivação")
        self.assertContains(r, "Efetivar matrícula")

    def test_tela_do_plano_e_das_configuracoes(self):
        c = self.logar(self.adm)
        self.assertContains(c.get(reverse("finance:plano_novo")), "Cobrar primeira parcela na pré-matrícula?")
        self.assertContains(c.get(reverse("finance:plano_detalhe", args=[self.plano.pk])),
                            "Cobrada na pré-matrícula online")
        r = c.get(reverse("core:configuracoes"))
        self.assertContains(r, "Matricular aluno automaticamente após o pagamento da primeira parcela?")
        c.post(reverse("core:configuracoes"), {"itens_por_pagina": 20, "dias_aviso_contas_pagar": 5,
                                                "matricular_apos_primeira_parcela": "on"})
        self.assertTrue(ConfiguracaoGeral.objects.get(instituicao=self.inst).matricular_apos_primeira_parcela)

    def test_plano_form_salva_a_opcao(self):
        f = PlanoForm({"nome": "Novo", "turma": self.turma.pk, "valor_total": "600", "quantidade_parcelas": 6,
                       "data_primeira_parcela": "2027-01-10", "dia_vencimento": 10, "situacao": "ATIVO",
                       "multa_percentual": "2", "juros_mensal_percentual": "1",
                       "cobrar_primeira_parcela_na_pre_matricula": "on"}, instituicao=self.inst)
        self.assertTrue(f.is_valid(), f.errors)
        self.assertTrue(f.save().cobrar_primeira_parcela_na_pre_matricula)

    def test_perfil_secretaria_recebe_a_permissao_nova(self):
        self.assertTrue(self.sec.has_perm("enrollments.efetivar_pre_matricula"))
        self.assertTrue(self.adm.has_perm("enrollments.efetivar_pre_matricula"))
        self.assertFalse(self.fin_user.has_perm("enrollments.efetivar_pre_matricula"))
        self.assertFalse(self.cons.has_perm("enrollments.efetivar_pre_matricula"))
