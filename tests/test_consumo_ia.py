"""Painel de consumo do assistente de IA (administrador do sistema)."""
from datetime import date
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.assistente.consumo import _custo, _decimal, _mes, _seguro_csv, historico, linhas_do_mes
from apps.assistente.models import ConfiguracaoIA, UsoMensal

from .helpers import criar_instituicao, criar_usuario

D = Decimal
MES = date(2026, 10, 1)


class ConsumoTests(TestCase):
    def setUp(self):
        self.a = criar_instituicao(nome="Escola A")
        self.b = criar_instituicao(nome="Escola B")
        self.c = criar_instituicao(nome="Escola C")
        ConfiguracaoIA.objects.create(instituicao=self.a, habilitada=True, ativa=True, limite_mensal_tokens=1000)
        ConfiguracaoIA.objects.create(instituicao=self.b, habilitada=True, limite_mensal_tokens=0)
        ConfiguracaoIA.objects.create(instituicao=self.c, habilitada=False)  # não contratou e não usou: fica de fora
        UsoMensal.objects.create(instituicao=self.a, mes=MES, perguntas=5, tokens_entrada=600, tokens_saida=300)
        UsoMensal.objects.create(instituicao=self.a, mes=date(2026, 9, 1), perguntas=1, tokens_entrada=10, tokens_saida=5)
        self.admin = criar_usuario(self.a, superuser=True)
        self.url = reverse("assistente:consumo")

    def logar(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_so_administrador_do_sistema(self):
        self.assertEqual(self.logar(self.admin).get(self.url).status_code, 200)
        escola = criar_usuario(self.a, "Administrador")
        self.assertEqual(self.logar(escola).get(self.url).status_code, 403)
        self.assertEqual(Client().get(self.url).status_code, 302)  # sem login

    def test_linhas_do_mes(self):
        linhas = {r["escola"].nome: r for r in linhas_do_mes(MES)}
        self.assertEqual(set(linhas), {"Escola A", "Escola B"})
        a = linhas["Escola A"]
        self.assertEqual((a["perguntas"], a["entrada"], a["saida"], a["total"], a["percentual"]), (5, 600, 300, 900, 90))
        b = linhas["Escola B"]  # contratou, mas não usou no mês; sem limite
        self.assertEqual((b["total"], b["percentual"]), (0, None))

    def test_escola_com_uso_mas_modulo_desligado_aparece(self):
        UsoMensal.objects.create(instituicao=self.c, mes=MES, perguntas=1, tokens_entrada=1, tokens_saida=1)
        linhas = {r["escola"].nome: r for r in linhas_do_mes(MES)}
        self.assertFalse(linhas["Escola C"]["habilitada"])

    def test_ordenado_por_consumo(self):
        self.assertEqual([r["escola"].nome for r in linhas_do_mes(MES)], ["Escola A", "Escola B"])

    def test_custo_estimado(self):
        # 1M de entrada a US$ 3 + 1M de saída a US$ 15, dólar a 5,00
        self.assertEqual(_custo(1_000_000, 1_000_000, D("3"), D("15"), D("5")), D("90.00"))
        self.assertEqual(_custo(500_000, 0, D("3"), D("15"), None), D("1.50"))  # sem câmbio: valor em US$
        self.assertIsNone(_custo(10, 10, None, D("1"), D("5")))

    def test_historico_soma_as_escolas(self):
        h = {m["mes"]: m for m in historico()}
        self.assertEqual((h[MES]["total"], h[MES]["escolas"], h[MES]["perguntas"]), (900, 1, 5))
        self.assertEqual(h[date(2026, 9, 1)]["total"], 15)

    def test_entradas_invalidas(self):
        self.assertEqual(_decimal("3,5"), D("3.5"))
        for ruim in ("abc", "-1", "NaN", "Infinity", "1e99", "999999999"):
            self.assertIsNone(_decimal(ruim), ruim)
        self.assertEqual(_mes("2026-10"), MES)
        self.assertEqual(_mes("lixo"), date.today().replace(day=1))
        self.assertEqual(_mes("2026-13"), date.today().replace(day=1))

    def test_pagina_mostra_dados_e_custo(self):
        r = self.logar(self.admin).get(self.url, {"mes": "2026-10", "preco_entrada": "3", "preco_saida": "15", "cambio": "5"})
        self.assertContains(r, "Escola A")
        self.assertContains(r, "900")
        self.assertContains(r, "Custo estimado")
        self.assertEqual(r.context["totais"]["total"], 900)

    def test_sem_preco_nao_mostra_custo(self):
        r = self.logar(self.admin).get(self.url, {"mes": "2026-10"})
        self.assertNotContains(r, "Custo estimado")

    def test_parametros_maliciosos_nao_quebram(self):
        r = self.logar(self.admin).get(self.url, {"mes": "<script>", "preco_entrada": "<b>", "cambio": "1e999"})
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "<script>alert")

    def test_csv(self):
        r = self.logar(self.admin).get(self.url, {"mes": "2026-10", "formato": "csv"})
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        corpo = r.content.decode()
        self.assertIn("Escola A;", corpo)
        self.assertIn(";900;1000;90;", corpo)
        self.assertIn("consumo-ia-2026-10.csv", r["Content-Disposition"])

    def test_csv_protege_contra_formula(self):
        self.assertEqual(_seguro_csv("=CMD()"), "'=CMD()")
        self.assertEqual(_seguro_csv("Escola"), "Escola")

    def test_csv_so_para_administrador(self):
        escola = criar_usuario(self.a, "Administrador")
        self.assertEqual(self.logar(escola).get(self.url, {"formato": "csv"}).status_code, 403)

    def test_menu_so_aparece_para_o_administrador_do_sistema(self):
        self.assertContains(self.logar(self.admin).get(reverse("core:escola_lista")), "Consumo da IA")
