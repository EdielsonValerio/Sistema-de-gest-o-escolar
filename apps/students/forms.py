from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.academic.models import AnoLetivo, SerieOfertada, SerieReferencia, Turma
from apps.core.mixins import BaseModelForm

from .models import Aluno, AlunoResponsavelFinanceiro as Vinculo, Responsavel, UF
from .utils import cnpj_valido, cpf_valido, formatar_cnpj, formatar_cpf, so_digitos


def _validar_cpf_opcional(valor, rotulo="CPF"):
    valor = (valor or "").strip()
    if not valor:
        return ""
    if not cpf_valido(valor):
        raise ValidationError(f"{rotulo} inválido.")
    return formatar_cpf(valor)


class FotoInput(forms.ClearableFileInput):
    """Não exibe o link público do arquivo: a foto do aluno só é entregue por tela autenticada (ver AlunoFotoView)."""

    def render(self, name, value, attrs=None, renderer=None):
        from django.utils.html import format_html
        campo = forms.FileInput(attrs=self.attrs).render(name, None, attrs, renderer)
        if value and getattr(value, "name", None):
            remover = (format_html('<label class="ms-2"><input type="checkbox" name="{}-clear" id="{}-clear_id"> Remover</label>',
                                   name, name) if not self.is_required else "")
            return format_html('<div class="small text-muted mb-1">Há uma foto cadastrada.{}</div><div class="small">Trocar por:</div>{}',
                               remover, campo)
        return campo


class AlunoForm(BaseModelForm):
    # --- responsável financeiro (não persistido diretamente no aluno)
    resp_tipo = forms.ChoiceField(
        label="Tipo de responsável financeiro", required=False,
        choices=[("", "— definir depois —")] + list(Vinculo.Parentesco.choices))
    resp_existente = forms.ModelChoiceField(
        label="Responsável já cadastrado", queryset=Responsavel.objects.none(), required=False,
        empty_label="— cadastrar novo / usar dados informados —",
        help_text="Uma pessoa pode ser responsável por mais de um aluno.")
    resp_tipo_pessoa = forms.ChoiceField(label="Tipo de pessoa", required=False, choices=Responsavel.TipoPessoa.choices,
                                         initial="PF")
    resp_nome = forms.CharField(label="Nome ou razão social", max_length=150, required=False)
    resp_documento = forms.CharField(label="CPF/CNPJ", max_length=18, required=False)
    resp_email = forms.EmailField(label="E-mail para cobranças", required=False)
    resp_telefone = forms.CharField(label="Telefone", max_length=20, required=False)
    resp_cep = forms.CharField(label="CEP de cobrança", max_length=9, required=False)
    resp_logradouro = forms.CharField(label="Logradouro de cobrança", max_length=150, required=False)
    resp_numero = forms.CharField(label="Número", max_length=10, required=False)
    resp_complemento = forms.CharField(label="Complemento", max_length=60, required=False)
    resp_bairro = forms.CharField(label="Bairro", max_length=80, required=False)
    resp_municipio = forms.CharField(label="Município", max_length=80, required=False)
    resp_uf = forms.ChoiceField(label="UF", required=False, choices=[("", "—")] + list(UF.choices))

    SECOES = [
        ("Identificação", ["nome", "nome_social", "data_nascimento", "sexo", "cpf", "tipo_documento",
                           "numero_documento", "nacionalidade", "naturalidade", "foto"]),
        ("Contato e endereço", ["email", "telefone", "celular", "cep", "logradouro", "numero", "complemento",
                                "bairro", "municipio", "uf"]),
        ("Filiação", ["nome_mae", "cpf_mae", "telefone_mae", "nome_pai", "cpf_pai", "telefone_pai"]),
        ("Responsável legal", ["responsavel_legal", "nome_responsavel_legal", "cpf_responsavel_legal",
                               "telefone_responsavel_legal", "observacoes_filiacao"]),
        ("Responsável financeiro", ["resp_tipo", "resp_existente", "resp_tipo_pessoa", "resp_nome", "resp_documento",
                                    "resp_email", "resp_telefone"]),
        ("Endereço de cobrança (quando necessário)", ["resp_cep", "resp_logradouro", "resp_numero",
                                                       "resp_complemento", "resp_bairro", "resp_municipio", "resp_uf"]),
        ("Informações administrativas", ["ativo", "observacoes_internas"]),
    ]

    class Meta:
        model = Aluno
        exclude = ["instituicao", "codigo", "criado_em", "criado_por"]
        widgets = {
            "observacoes_filiacao": forms.Textarea(attrs={"rows": 2}),
            "observacoes_internas": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["resp_existente"].queryset = Responsavel.objects.filter(
            instituicao=self.instituicao, ativo=True).order_by("nome")
        for nome, mascara in (("cpf", "cpf"), ("cpf_mae", "cpf"), ("cpf_pai", "cpf"), ("cpf_responsavel_legal", "cpf"),
                              ("resp_documento", "cpfcnpj"), ("cep", "cep"), ("resp_cep", "cep"),
                              ("telefone", "tel"), ("celular", "tel"), ("telefone_mae", "tel"),
                              ("telefone_pai", "tel"), ("telefone_responsavel_legal", "tel"), ("resp_telefone", "tel")):
            self.fields[nome].widget.attrs["data-mask"] = mascara
        self.fields["foto"].widget = FotoInput(attrs={"accept": "image/png,image/jpeg,image/webp"})
        self.fields["foto"].help_text = "PNG, JPG ou WebP, até 5 MB. A foto é redimensionada e os metadados (EXIF/GPS) são removidos."
        if self.instance.pk:
            vig = self.instance.responsaveis_financeiros.filter(fim__isnull=True).select_related("responsavel").first()
            if vig:
                self.fields["resp_tipo"].initial = vig.parentesco
                self.fields["resp_existente"].initial = vig.responsavel_id
        self.fields["resp_existente"].help_text += " Para alterar dados de um responsável, use Responsáveis no menu."

    # --- validações
    def clean_foto(self):
        from apps.core.uploads import processar_imagem
        return processar_imagem(self.cleaned_data.get("foto"), max_bytes=5 * 1024 * 1024, lado_saida=1000,
                                formato_saida="JPEG", rotulo="A foto")

    def clean_data_nascimento(self):
        d = self.cleaned_data["data_nascimento"]
        if d > timezone.localdate():
            raise ValidationError("A data de nascimento não pode ser futura.")
        if d < date(1900, 1, 1):
            raise ValidationError("Data de nascimento inválida.")
        return d

    def clean_cpf(self):
        cpf = _validar_cpf_opcional(self.cleaned_data.get("cpf"))
        if cpf:
            qs = Aluno.objects.filter(instituicao=self.instituicao, cpf=cpf)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise ValidationError("Já existe um aluno com este CPF.")
        return cpf

    def clean_cpf_mae(self):
        return _validar_cpf_opcional(self.cleaned_data.get("cpf_mae"), "CPF da mãe")

    def clean_cpf_pai(self):
        return _validar_cpf_opcional(self.cleaned_data.get("cpf_pai"), "CPF do pai")

    def clean_cpf_responsavel_legal(self):
        return _validar_cpf_opcional(self.cleaned_data.get("cpf_responsavel_legal"), "CPF do responsável legal")

    def clean_resp_documento(self):
        v = (self.cleaned_data.get("resp_documento") or "").strip()
        if not v:
            return ""
        d = so_digitos(v)
        if len(d) == 11 and cpf_valido(d):
            return formatar_cpf(d)
        if len(d) == 14 and cnpj_valido(d):
            return formatar_cnpj(d)
        raise ValidationError("CPF/CNPJ inválido.")

    def clean(self):
        d = super().clean()
        tipo = d.get("resp_tipo")
        if tipo == Vinculo.Parentesco.PAI and not (d.get("nome_pai") or "").strip():
            self.add_error("resp_tipo", "Informe o nome do pai na seção Filiação.")
        if tipo == Vinculo.Parentesco.MAE and not (d.get("nome_mae") or "").strip():
            self.add_error("resp_tipo", "Informe o nome da mãe na seção Filiação.")
        if tipo == Vinculo.Parentesco.OUTRO and not d.get("resp_existente") and not (d.get("resp_nome") or "").strip():
            self.add_error("resp_nome", "Selecione um responsável cadastrado ou informe o nome.")
        if d.get("resp_existente") and tipo in (Vinculo.Parentesco.PAI, Vinculo.Parentesco.MAE,
                                                Vinculo.Parentesco.PROPRIO):
            d["resp_existente"] = None  # ignorado: o tipo escolhido usa os dados do cadastro do aluno
        return d

    def save(self, commit=True):
        obj = super().save(commit=False)
        if not obj.instituicao_id:
            obj.instituicao = self.instituicao
        if commit:
            obj.save()
        return obj


class ResponsavelForm(BaseModelForm):
    SECOES = [
        ("Identificação", ["nome", "tipo_pessoa", "documento", "email_cobranca", "telefone", "ativo"]),
        ("Endereço de cobrança", ["cep", "logradouro", "numero", "complemento", "bairro", "municipio", "uf"]),
    ]

    class Meta:
        model = Responsavel
        exclude = ["instituicao", "eh_proprio_aluno"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["documento"].widget.attrs["data-mask"] = "cpfcnpj"
        self.fields["cep"].widget.attrs["data-mask"] = "cep"
        self.fields["telefone"].widget.attrs["data-mask"] = "tel"

    def clean_documento(self):
        v = (self.cleaned_data.get("documento") or "").strip()
        if not v:
            return ""
        d = so_digitos(v)
        tipo = self.data.get(self.add_prefix("tipo_pessoa"), "PF")
        if tipo == "PJ":
            if not cnpj_valido(d):
                raise ValidationError("CNPJ inválido.")
            v = formatar_cnpj(d)
        else:
            if not cpf_valido(d):
                raise ValidationError("CPF inválido.")
            v = formatar_cpf(d)
        qs = Responsavel.objects.filter(instituicao=self.instituicao, documento=v)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("Já existe um responsável com este documento.")
        return v


class PreMatriculaForm(AlunoForm):
    """Formulário público de pré-matrícula online: os mesmos dados da ficha do aluno, sem os campos internos."""

    MSG_CPF_DUPLICADO = ("O CPF do aluno já está cadastrado. Por favor, procure o colégio para formalização "
                         "da matrícula do aluno.")
    CAMPOS_INTERNOS = ("foto", "ativo", "observacoes_internas", "pre_matricula_online", "resp_existente")

    ano_letivo = forms.ModelChoiceField(label="Ano letivo desejado", queryset=AnoLetivo.objects.none(),
                                        empty_label="— selecione —")
    serie = forms.ModelChoiceField(label="Série desejada", queryset=SerieReferencia.objects.none(),
                                   empty_label="— selecione —")
    aceite = forms.BooleanField(
        label="Declaro que as informações são verdadeiras e autorizo a escola a utilizá-las para a matrícula do aluno.",
        error_messages={"required": "É necessário concordar com a declaração para enviar."})
    contato_alternativo = forms.CharField(required=False)  # isca para robôs (oculta na tela)

    SECOES = [
        ("Matrícula desejada", ["ano_letivo", "serie"]),
        *[(t, [c for c in campos]) for t, campos in AlunoForm.SECOES
          if t not in ("Informações administrativas",)],
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nome in self.CAMPOS_INTERNOS:
            self.fields.pop(nome, None)
        ofertas = SerieOfertada.objects.filter(
            ano_letivo__instituicao=self.instituicao, situacao=SerieOfertada.Situacao.ATIVA,
            ano_letivo__situacao__in=[AnoLetivo.Situacao.PLANEJAMENTO, AnoLetivo.Situacao.ATIVO])
        self.fields["ano_letivo"].queryset = AnoLetivo.objects.filter(
            pk__in=ofertas.values("ano_letivo_id")).order_by("-ano")
        self.fields["serie"].queryset = SerieReferencia.objects.filter(
            pk__in=ofertas.values("serie_referencia_id"), ativa=True)
        self.fields["resp_tipo"].required = True
        self.fields["resp_tipo"].choices = [("", "— selecione —")] + list(Vinculo.Parentesco.choices)
        self.fields["resp_tipo"].label = "Quem é o responsável financeiro?"
        self.fields["contato_alternativo"].widget.attrs.update({"autocomplete": "off", "tabindex": "-1"})
        self.fields["aceite"].widget.attrs.pop("class", None)
        self.fields["aceite"].widget.attrs["class"] = "form-check-input"
        self._preparar_turma_e_plano()

    # ---- turma e plano (planos que cobram a 1ª parcela na pré-matrícula)
    def _preparar_turma_e_plano(self):
        """Se a escola tem planos que cobram a 1ª parcela na pré-matrícula, oferece "turma" e "plano"."""
        from django.db.models import Count

        from apps.enrollments.models import Matricula
        from apps.finance.services import planos_da_pre_matricula

        self._planos = []
        self._turmas_lotadas = set()
        anos = set(self.fields["ano_letivo"].queryset.values_list("pk", flat=True))
        candidatos = [p for p in planos_da_pre_matricula(self.instituicao) if p.turma.ano_letivo_id in anos]
        ocupadas = dict(Matricula.objects.filter(turma__in=[p.turma_id for p in candidatos],
                                                 status__in=Matricula.STATUS_VIGENTES)
                        .values_list("turma").annotate(n=Count("id")))
        lotada = lambda p: bool(p.turma.capacidade and ocupadas.get(p.turma_id, 0) >= p.turma.capacidade)  # noqa: E731
        self._planos = [p for p in candidatos if not lotada(p)]
        self._turmas_lotadas = {str(p.turma_id) for p in candidatos if lotada(p)}
        if not self._planos:
            return
        self.fields["turma"] = forms.ModelChoiceField(
            label="Turma desejada", required=False, empty_label="— selecione —",
            queryset=Turma.objects.filter(pk__in={p.turma_id for p in self._planos}).order_by("nome"),
            error_messages={"invalid_choice": "Esta turma não está disponível (sem vagas ou de outra série/ano). "
                                              "Escolha outra turma."})
        self.fields["plano"] = forms.ModelChoiceField(
            label="Plano de pagamento", required=False, empty_label="— selecione —",
            queryset=type(self._planos[0]).objects.filter(pk__in=[p.pk for p in self._planos]).order_by("nome"),
            help_text="A 1ª parcela é cobrada agora; as demais são geradas quando a matrícula for efetivada.")
        self.fields["plano"].label_from_instance = self._rotulo_do_plano
        self.SECOES = [self.SECOES[0], ("Turma e plano de pagamento", ["turma", "plano"]), *self.SECOES[1:]]

    @staticmethod
    def _rotulo_do_plano(p):
        valor = f"{p.valor_parcela:.2f}".replace(".", ",")
        return f"{p.nome} — {p.quantidade_parcelas}x de R$ {valor}"

    @property
    def tem_cobranca_na_pre_matricula(self):
        return "plano" in self.fields

    def opcoes_turma_plano(self):
        """Dados para o filtro em cascata (ano/série → turma → plano) feito no navegador; o servidor revalida tudo."""
        por_turma = {}
        for p in self._planos:
            t = p.turma
            e = por_turma.setdefault(t.pk, {"turma": t.pk, "nome": t.nome, "ano": t.ano_letivo_id,
                                            "serie": t.serie_ofertada.serie_referencia_id, "planos": []})
            e["planos"].append({"id": p.pk, "rotulo": self._rotulo_do_plano(p)})
        return list(por_turma.values())

    @property
    def sem_vagas_abertas(self):
        return not self.fields["ano_letivo"].queryset.exists()

    def clean_cpf(self):
        cpf = _validar_cpf_opcional(self.cleaned_data.get("cpf"))
        if cpf and Aluno.objects.filter(instituicao=self.instituicao, cpf=cpf).exists():
            raise ValidationError(self.MSG_CPF_DUPLICADO)
        return cpf

    def clean(self):
        d = super().clean()
        ano, serie = d.get("ano_letivo"), d.get("serie")
        if ano and serie and not SerieOfertada.objects.filter(
                ano_letivo=ano, serie_referencia=serie, situacao=SerieOfertada.Situacao.ATIVA).exists():
            self.add_error("serie", "Esta série não está disponível para o ano letivo escolhido.")
        self._validar_turma_e_plano(d)
        if (self.is_bound and "turma" not in self.fields
                and str(self.data.get("turma") or "") in self._turmas_lotadas):
            # a última vaga foi ocupada entre a abertura e o envio e não sobrou turma com plano: não cai no fluxo
            # sem cobrança em silêncio; a família é avisada e o formulário é recarregado.
            raise ValidationError("A turma escolhida não tem mais vagas. Atualize a página ou procure o colégio.")
        return d

    def _validar_turma_e_plano(self, d):
        ano, serie = d.get("ano_letivo"), d.get("serie")
        if not (self.tem_cobranca_na_pre_matricula and ano and serie):
            return
        elegiveis = [p for p in self._planos
                     if p.turma.ano_letivo_id == ano.pk and p.turma.serie_ofertada.serie_referencia_id == serie.pk]
        if not elegiveis:  # série sem plano que cobre a 1ª parcela: segue o fluxo antigo (sem turma e sem cobrança)
            d["turma"] = d["plano"] = None
            return
        turma, plano = d.get("turma"), d.get("plano")
        if not turma:
            if "turma" not in self.errors:
                self.add_error("turma", "Escolha a turma desejada.")
        elif turma.pk not in {p.turma_id for p in elegiveis}:
            self.add_error("turma", "Esta turma não está disponível para a série e o ano letivo escolhidos.")
        if not plano:
            if "plano" not in self.errors:
                self.add_error("plano", "Escolha o plano de pagamento.")
        elif turma and plano.turma_id != turma.pk:
            self.add_error("plano", "O plano escolhido não pertence à turma.")
        if plano and not self._documento_do_responsavel(d) and self._cobranca_bancaria_ativa():
            self.add_error("resp_tipo", "Para gerar a cobrança, informe o CPF do responsável financeiro escolhido.")

    @staticmethod
    def _documento_do_responsavel(d):
        tipo = d.get("resp_tipo")
        if tipo == Vinculo.Parentesco.PAI:
            return d.get("cpf_pai")
        if tipo == Vinculo.Parentesco.MAE:
            return d.get("cpf_mae")
        if tipo == Vinculo.Parentesco.PROPRIO:
            return d.get("cpf")
        return d.get("resp_documento") or d.get("resp_existente")

    def _cobranca_bancaria_ativa(self):
        from apps.billing.services import cobranca_ativa
        return cobranca_ativa(self.instituicao) is not None
