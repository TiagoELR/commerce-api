# Política de segurança

## Versões suportadas

A API segue versionamento semântico em `/api/v1`. Apenas a última release da
branch `main` recebe correções de segurança; releases antigas devem ser
atualizadas antes de receber um patch.

| Versão | Suporte |
|---|---|
| `main` / última release | ✅ Correções de segurança |
| Releases anteriores | ❌ Atualize para a última release |

## Como reportar uma vulnerabilidade

**Não abra uma issue pública** para vulnerabilidades. Use um dos canais privados:

1. **GitHub Private Vulnerability Reporting** (preferido):
   [Security → Advisories → Report a vulnerability](https://github.com/TiagoELR/commerce-api/security/advisories/new).
2. Se o canal acima não estiver disponível, envie um e-mail para
   `tiagoelr@hotmail.com` com o assunto `[SECURITY] commerce-api`.

Inclua, se possível:

- versão/commit afetado e ambiente (local, staging, produção);
- descrição do impacto e do vetor de ataque;
- passos de reprodução ou prova de conceito;
- configuração relevante (sem segredos reais);
- sugestão de correção, se houver.

## Prazo de resposta

| Etapa | Prazo alvo |
|---|---|
| Confirmação de recebimento | 2 dias úteis |
| Triagem inicial e severidade | 5 dias úteis |
| Correção de severidade crítica/alta | 30 dias |
| Correção de severidade média/baixa | 90 dias |
| Divulgação coordenada | após correção e acordo com o reporter |

Esses prazos são alvos de boa-fé, não garantias contratuais. Vulnerabilidades
exploradas ativamente são priorizadas e podem receber correção emergencial.

## Escopo

Estão no escopo:

- código em `app/`, `scripts/`, `migrations/` e `deploy/`;
- configuração de segurança documentada em [`docs/SECURITY.md`](docs/SECURITY.md);
- workflows de CI/CD e cadeia de suprimentos (dependências, imagens, assinatura);
- autenticação, autorização, pagamentos, webhooks, idempotência e outbox.

Fora do escopo:

- engenharia social e ataques físicos;
- negação de serviço volumétrica sem impacto específico na aplicação;
- vulnerabilidades em dependências sem caminho de exploração no projeto
  (reporte mesmo assim; avaliaremos o contexto);
- ambientes de demonstração sem dados reais;
- configurações deliberadamente inseguras feitas pelo operador (por exemplo
  `ENVIRONMENT=local` exposto à internet).

## Práticas do projeto

- Segredos reais **nunca** são versionados; exemplos usam apenas placeholders.
- Staging e produção falham no startup se guardrails de segurança não forem
  atendidos (`SECRET_KEY`, JWT, CORS, hosts, MFA de admin, provider de
  pagamento etc.).
- Dependências são auditadas no CI (`pip-audit`, Trivy), a imagem é assinada
  com cosign e o SBOM é publicado.
- Vulnerabilidades confirmadas recebem correção, teste de regressão e entrada
  no [`CHANGELOG.md`](CHANGELOG.md); quando aplicável, um GitHub Security
  Advisory é publicado.

## Divulgação responsável

Pedimos que o reporter:

- não acesse, altere ou exfiltre dados de terceiros;
- não execute testes destrutivos ou de carga em produção;
- dê tempo razoável para correção antes de divulgar publicamente.

Não tomaremos medidas legais contra pesquisadores que atuem de boa-fé dentro
deste escopo e respeitem estas regras. Créditos são dados no advisory, salvo
pedido de anonimato.
