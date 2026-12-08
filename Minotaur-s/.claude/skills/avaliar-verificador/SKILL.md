---
name: avaliar-verificador
description: Mede o acerto do Verificador no conjunto dev (não-gold), por categoria, com o harness offline em paridade com o app; compara execuções caso a caso e aponta os erros. Usar depois de mudar regras de evidência, premissas, consultas, fontes ou modelo NLI, e antes de portar uma regra para o Swift. O teste congelado só roda com --final.
---

# Avaliar o Verificador

O harness em `evaluation/harness/` reproduz o pipeline do app em Python usando **os mesmos `.mlmodelc`** (NLI BERTimbau e embeddings XLM-R) e as respostas de busca/HTML já cacheadas. Reavaliar não gasta créditos Tavily.

`evidence.py` é a implementação de referência das regras (v3 + chaves v4 em `DEFAULT_POLICY`); `Services/Verificador/EvidenceScorer.swift` e `VerdictAggregator.swift` a espelham. Mudou um, mude o outro na mesma tarefa (agente `portador-swift`).

## Conjuntos

| arquivo | uso | regra |
|---|---|---|
| `data/dev_claims.jsonl` (160) | ajustar e comparar | dev, **não-gold**; `category` em todas as linhas |
| `data/test_claims.jsonl` (126) | promoção | congelado (`test_manifest.json`, SHA-256); só `--split test --final`, uma vez na linha de base e uma no fim |

Categorias: `trivial_atemporal`, `historico`, `boato`, `noticia_quiz`, `noticia_atual`, `fofoca`, `sem_resposta` (esperado SEM_INFORMACAO, aceita NAO_ENCONTRADO).

## Passos

1. Ambiente (uma vez): `cd evaluation/harness && uv sync`.
2. Coleta (só quando faltar): **sempre** em paridade com o app, e antes conte o custo offline:
   ```sh
   HARNESS_OFFLINE=1 .venv/bin/python run_dev.py collect --app-parity --dry-run   # consultas fora do cache = créditos
   .venv/bin/python run_dev.py collect --app-parity                               # grava <id>.app.pkl
   ```
   `pipeline.DEPLOYED_ALLOWLIST` precisa refletir a allowlist **implantada** no Worker (ele ignora a lista do cliente e o cache é chaveado pelo corpo).
   Fontes gratuitas (sem crédito Tavily), depois do deploy das rotas: `collect-wiki` (API da Wikipédia, User-Agent genérico) e `collect-factcheck` (`POST /factcheck` do Worker, exige o secret `FACTCHECK_API_KEY` implantado).
3. Análise (roda NLI, ~5–10 min) só se mudou premissas, fontes, alinhamento ou modelo; mudanças de pontuação/agregação reaproveitam a execução anterior:
   ```sh
   HARNESS_OFFLINE=1 .venv/bin/python run_dev.py analyze --mode sentence --suffix .app --strict-suffix --run <nome> [--snippets 0 (ablação: sem trechos; padrão 8, como o app v4)] [--with-wiki --wiki-intro] [--with-factcheck]
   ```
   `--wiki-intro` reproduz a rota `/wiki` v4 (só a introdução, ≤ 2.500 caracteres) a partir dos extratos em cache. `--with-factcheck` acrescenta os pares ClaimReview do Google em cache; casos sem cache são listados no aviso final.
4. Relatório com comparação caso a caso:
   ```sh
   HARNESS_OFFLINE=1 .venv/bin/python run_dev.py report --run <nome> --aggregator v3 --baseline <anterior>
   ```
   Ablação de uma regra sem reanalisar: `--baseline <mesmo nome> --baseline-set modifier_guard=false` (o lado novo usa a política padrão; `--set chave=json` vale para os dois).
5. Leia a tabela por categoria: acerto (IC de Wilson), macro-F1, precisão direcional, cobertura, DIVERGENTE, **direção oposta**, SEM_INFO e créditos/afirmação; depois as listas "Corrigidos"/"Quebrados".
6. Para entender um caso: `.venv/bin/python debug_case.py <nome> dev-false-07`.
7. Para classificar todos os erros, delegue ao agente `analista-erros-verificador`.

## Regras

- Adote uma mudança só se o acerto no dev sobe **e** a direção oposta não sobe; uma mudança por execução. Registre o resultado (inclusive as rejeitadas) no comentário da chave em `DEFAULT_POLICY`.
- Nunca ajuste nada olhando o teste. `report`/`analyze` no teste exigem `--final`, conferem o SHA-256 e registram cada uso em `artifacts/harness/test/FINAL_RUNS.jsonl`.
- Nenhum conjunto é gold: dev rascunhado, teste rotulado por construção ou pela agência, sem revisão humana. Não invente revisores.
- Rede só com `collect`/`collect-wiki`/`collect-factcheck`, que consomem a faixa de avaliação do Worker (200/mês) ou a API gratuita da Wikipédia. Confira `GET /_admin/usage` antes de coletas grandes. A chave de avaliação fica em `~/Library/Application Support/Minotaur-s/credentials/evaluation-key` e nunca entra no Git, em logs ou em relatórios.
- Depois de portar para o Swift, rode os testes `Minotaur-sTests/Verificador` no simulador (agente `executor-testes`).
