# Decisões técnicas do Verificador

Cada decisão importante do Verificador saiu de um experimento pequeno e descartável (um *spike*), com uma pergunta, uma medição e um resultado registrado antes de mexer no app. Esta página resume os experimentos no formato **pergunta → experimento → resultado → decisão**. Os detalhes, scripts e números completos estão no `RESULTADO.md` de cada pasta em [`spikes/`](../spikes).

## Restrições que orientaram tudo

- **Sem API paga de LLM.** O veredito vem de modelos clássicos de NLP rodando no próprio iPhone (Core ML).
- **Custo de operação ≈ zero.** A busca usa a cota gratuita da Tavily (1.000 créditos/mês), protegida por um Worker Cloudflare com contadores em D1. A Wikipédia é gratuita.
- **Privacidade.** Nenhum histórico de verificações; o proxy guarda só contadores; a chave da API nunca vai para o app.
- **Hardware real.** Modelos precisam executar em iPhone, caber em 1 GB de RAM e responder em menos de 1 s por par.

## Spikes 01–10

| # | Pergunta | Experimento | Resultado | Decisão |
|---|---|---|---|---|
| [01](../spikes/01-modelos-ptbr/RESULTADO.md) | Um par embeddings + NLI multilíngue funciona em português? | MiniLM-L12 multilíngue + mDeBERTa-v3 em Python sobre trechos reais de imprensa | Classificou corretamente, com alta confiança, os casos PT-BR | Seguir com embeddings + NLI |
| [02](../spikes/02-coreml-latencia/RESULTADO.md) | Os modelos convertem para Core ML? | Conversão + quantização INT8 | Embeddings: sim (113 MB, cos 0,9999). mDeBERTa: não (op `XSoftmax`) | Reabrir a escolha do NLI |
| [02b](../spikes/02b-alternativas-nli/RESULTADO.md) | Há NLI alternativo conversível? | Patch do XSoftmax e candidatos menores | Todos converteram com saída idêntica no desktop | Testar execução no aparelho antes de qualidade |
| [02c](../spikes/02c-nli-executavel/RESULTADO.md) | Qual NLI **executa** num iPhone físico? | Execução real em device antes de medir qualidade | mDeBERTa converte mas trava no device; MiniLMv2-L6/L12 executam | Lição: "converte" ≠ "executa"; validar no aparelho primeiro |
| [03](../spikes/03-extracao-texto/RESULTADO.md) | Dá para extrair o corpo das matérias com HTML estático? | Extração heurística em 34 domínios | 30/34 limpos; os 4 que falharam eram bloqueio de bot | Extração Readability-like em Swift; remover os 4 domínios |
| [04](../spikes/04-ddg-scraping/RESULTADO.md) / [04b](../spikes/04b-ddg-urlsession/RESULTADO.md) | Raspar o DuckDuckGo é estável? | Python e `URLSession` no iPhone | Bloqueio por bot nos dois clientes | Descartar scraping de buscador |
| [05](../spikes/05-tavily-validacao/RESULTADO.md) | A API da Tavily cumpre o que promete? | Chamadas reais com a allowlist | Viável; 1 crédito por busca basic | Tavily via proxy, dentro da cota gratuita |
| [07](../spikes/07-nli-ptbr-negacao/RESULTADO.md) | Um NLI com base em português acerta mais? Negar a afirmação ajuda? | Pares reais de produção; variante com negação automática | BERTimbau (PLUE) corrigiu Terra plana/vacina; a negação piorou todos os modelos | Trocar para BERTimbau; nunca gerar negação |
| [08](../spikes/08-gate-ram/RESULTADO.md) | BERTimbau-**large** cabe na RAM? | Pico de memória no iPhone 16 com os dois modelos | 1.125–1.314 MB, acima do teto de 1 GB | Reprovado; procurar uma versão *base* |
| [09](../spikes/09-nli-base-search/RESULTADO.md) | Um BERTimbau-**base** com cabeça NLI resolve RAM e latência? | Treino local (6 h 29 min no Mac, R$ 0) no PLUE/MNLI + gate físico | Macro-F1 0,817 no dev; pico 383 MB; ~69 ms por par | Modelo atual do app |
| [10](../spikes/10-ensemble-minilm/RESULTADO.md) | Um segundo NLI em ensemble melhora o veredito? | MiniLMv2-L6 em Core ML (paridade 34/35) + quatro estratégias no harness | Nenhuma combinação melhorou o dev; todas aumentaram erros de direção oposta | Não embarcar (+103 MB sem ganho) |

## A correção de novembro de 2026: "Fontes divergentes" para tudo

**Sintoma.** O app respondia "Fontes divergentes" até para fatos triviais ("A Terra gira em torno do Sol").

**Diagnóstico** (medido no harness offline, conjunto dev de 120 afirmações, não-gold):

1. A regra de agregação da v0.5 declarava DIVERGENTE se **uma** passagem, entre até 24 pares NLI, passasse de 0,5 em contradição e outra passasse de 0,5 em entailment.
2. Modelos NLI treinados em MNLI dão contradição alta para texto **fora do tema**: "Lula visitou a China" vs. "Brasília é a capital do Brasil" → 0,94 de contradição. Com 24 pares, quase sempre aparece uma.
3. As premissas eram janelas de até 440 tokens que misturavam vários fatos.

Resultado: 77 de 120 vereditos eram DIVERGENTE, com acerto de 24%.

**Correção (política de evidência v3).**

- O NLI passa a comparar **frases** com a afirmação, não janelas longas.
- Cada passagem atravessa **portões de relevância** antes de votar: os mesmos nomes próprios (correspondência exata, para "Brasil" não casar com "Brasília"), os mesmos números, e as palavras mais específicas da afirmação. A especificidade vem da raridade no vocabulário do tokenizador XLM-R, sem modelo extra.
- Uma refutação só conta em formas reconhecíveis: mesmo sujeito com outro atributo, mesmo predicado com outro sujeito nomeado, ou outro número.
- Regras para checagens: frase que relata o boato não é apoio, e o título da agência que desmente vira refutação.
- Cada origem editorial vota uma vez. DIVERGENTE exige um lado oposto real.

**Como foi feito.** Um harness em Python roda os mesmos arquivos `.mlmodelc` do app sobre buscas cacheadas; reavaliar custa zero crédito. Cada regra nova foi motivada por erros concretos listados no relatório por caso. A regra foi escrita primeiro em Python (`evaluation/harness/evidence.py`) e depois portada para Swift. Um teste de paridade compara as duas implementações em 120 passagens reais.

**O que foi testado e descartado, com números.** Ensemble com um segundo NLI (Spike 10); sempre executar a consulta "checagem" (mesmo acerto nos boatos e o dobro de créditos).

## Verificador v4 (dezembro de 2026)

**Sintoma relatado.** Nos testes manuais, os erros variam por tipo de afirmação (fatos históricos, boatos, notícias atuais, fofoca), com "Fontes divergentes" até em fatos triviais.

**Base de avaliação antes de mexer.** As métricas agora saem **por categoria**: `trivial_atemporal`, `historico`, `boato`, `noticia_quiz`, `noticia_atual`, `fofoca` e `sem_resposta`. Também foi criado um **teste congelado** de 126 afirmações (`evaluation/data/test_claims.jsonl`, SHA-256 em `test_manifest.json`). Os rótulos dele vêm por construção (introdução da Wikipédia, manchete, troca determinística de um elemento) ou do veredito publicado por uma agência, sempre com URL e trecho. Nenhum conjunto é gold, porque não houve revisão humana. O teste só roda com `--final`, uma vez na linha de base e uma no fim, e cada uso fica registrado.

| # | Pergunta | Experimento | Resultado (dev, não-gold) | Decisão |
|---|---|---|---|---|
| 11 | O harness mede o mesmo que o app? | Replicar no harness o gatilho real de expansão do app (`collect --app-parity`): leitura parcial, falha ou período incerto também expandem para as consultas complementares, incluindo "checagem"; 42 créditos | 71 de 120 afirmações expandem, com 1,59 crédito por afirmação. Acerto 74 → 76; DIVERGENTE 3 → 6 | Toda avaliação passa a ser em paridade com o app. A consulta "checagem" explica parte do DIVERGENTE; o resto vem do NLI |
| 12 | Quais fontes novas o app consegue ler? | Sondagem da extração estática em amostras de 11 domínios candidatos (`probe_domains.py`), sem créditos | Texto completo em boatos.org, E-farsas, Comprova, Caras e Contigo. AFP Checamos e UOL Confere devolvem 403 ao User-Agent do app; Quem e Extra chegam parciais (paywall); gshow vem sem data | Allowlist v4 com 5 domínios novos, espelhada em Swift, Worker e harness. O harness só passa a usá-la depois do deploy, porque o Worker impõe a própria lista e o cache é chaveado pelo corpo |
| 13 | O veredito estruturado das agências (schema.org `ClaimReview`) ajuda? | Ler `claimReviewed` e `reviewRating` nas páginas de checagem já baixadas e casar com a afirmação: cosseno ≥ 0,75 e NLI ≥ 0,5, ou cosseno ≥ 0,80 sem contradição e com a mesma polaridade | Aparece em 64% das páginas do Aos Fatos e em 51% das do Estadão Verifica (Lupa e g1: 0%). O casamento acerta as 9 afirmações casadas do dev e rejeita uma checagem vizinha ("EUA suspendem vistos…") que viraria erro grave. Acerto 76 → 79, nenhum caso quebrado | Voto de checagem completo; decide sozinho, salvo quando agências discordam entre si |
| 14 | Os portões de relevância deixam passar votos espúrios? | Uma regra por vez, com ablação caso a caso (`--baseline-set`) | Ver a lista abaixo da tabela | Adotadas as quatro regras abaixo; rejeitada a ordem sujeito→predicado no apoio, que bloqueou 7 verdadeiras e não corrigiu nenhuma |
| 15 | Os trechos (`content`) que a Tavily já devolve dos resultados não baixados servem de evidência? | Até 8 trechos por afirmação como fontes parciais (peso × 0,5, no máximo 2 premissas cada), sem crédito extra. Decidem só com ≥ 2 origens ou junto de uma fonte completa | Como apoio **e** refutação: 81/120 (+1), mas 3 quebrados, DIVERGENTE 4 → 5 e direção oposta 1 → 2. Exemplos: a manchete "riscos de **não** vacinar" refutou "A vacinação é a principal forma de prevenção da pólio", e um trecho com outra data de Tiradentes contou como concorrente. **Só como apoio**: 83/120 (+3), nenhum quebrado, DIVERGENTE 4 → 3, direção oposta 1 | Trechos entram só para apoiar. Manchete ou frase cortada não tem contexto para julgar negação, escopo ou a que evento pertence uma data, e as refutações espúrias eram exatamente o erro dominante |
| 16 | A Wikipédia só com a introdução (`exintro`, como a rota `/wiki` v4) ajuda? | Reconstruir a introdução a partir dos extratos em cache (`--wiki-intro`), sem rede. Marcadores de descrédito enciclopédico ("concepção arcaica", "pseudociência", "lenda urbana") bloqueiam apoio, e a página inteira deixa de apoiar quando uma de suas frases desacredita o tema | 84/120 (+1), nenhum quebrado, DIVERGENTE 3 → 2, mas direção oposta 1 → 2. "A independência do Brasil foi proclamada em 1889" virou CONFIRMADO porque o NLI deu 0,97 de entailment para "Os monarcas do Brasil… entre 1815 e… 1889" (sobreposição lexical) | Wikipédia **desligada** (`WIKI_ENABLED=false` no Worker) até o NLI v2. Os marcadores de descrédito ficam no código para a nova medição |
| 17 | Destilar professores maiores (mDeBERTa-v3-2mil7, BERTimbau-large-PLUE, XLM-R-ANLI) melhora o NLI do app? | Avaliar cada professor nas 15 regressões conhecidas, no PLUE dev e no InferBR test. Depois, rotular amostras de pares do domínio (frase de notícia × título de outro resultado) com consenso estrito: os três concordam e cada um dá p ≥ 0,9 | Nenhum professor supera o NLI atual nas regressões (11, 12 e 9 de 15, contra 13). O consenso mantém cerca de 1% dos candidatos (~440 pares no total), quase todos neutral. **Todas** as contradições por consenso estavam erradas: eram notícias sem relação, com números diferentes, o mesmo erro dominante do NLI atual | Silver descartado (execução B não roda). O NLI v2 treina com gold, InferBR e aumentos construídos para os erros medidos (execução A), sem os 72 pares do gold público que parafraseiam o teste congelado (cosseno ≥ 0,80) |

**Bug de custo encontrado no caminho.** O Worker implantado em 04/11 tratava *qualquer* `POST` como busca Tavily, e o app a partir da v0.6 chama `POST /wiki`. Cada verificação gastava até 2 créditos de produção à toa, porque os resultados eram descartados pelo filtro de host da Wikipédia. O Worker v4 só busca na raiz; qualquer outro caminho devolve 404 sem tocar Tavily nem D1 (teste em `npm test`).

**Regras do spike 14.**

- **Superlativo invertido ou lista ranqueada não contam como concorrente.** "Serra da Saudade é a cidade *menos* populosa" e "…completando a lista das 15 montanhas mais altas está o Monte Logan" deixaram de refutar. Corrigiu o caso de São Paulo, que estava em DIVERGENTE.
- **Negação só vale quando governa o predicado da afirmação.** Um "não" em outra parte da frase não conta, nem o hedge "pode não ser". Saldo neutro, mas tira reforços de negação artificiais.
- **Frase que discute a afirmação não é apoio.** Cobre "a teoria de que", "os defensores de", "refutar" e "parece". Corrigiu "A Terra é plana", que estava em DIVERGENTE.
- **Modificador superlativo inserido no predicado não é apoio.** "SP é a *maior* capital do Brasil" deixou de apoiar "SP é a capital do Brasil". Isso eliminou um erro de direção oposta e custou um CONFIRMADO, que virou SEM_INFORMACAO.

Placar no dev de 120 depois dos spikes 11–16 (Wikipédia desligada): **83/120** (69%, IC95% 60–77%), DIVERGENTE 3, direção oposta 1, precisão direcional 98,8%. A linha de base v3 tinha 74/120, DIVERGENTE 3 e direção oposta 2, mas medida sem paridade com o app. Esses números são do mesmo dev usado para escolher as regras, então são otimistas. O número que vale é o do teste congelado, medido uma única vez no fim.

## Ferramentas avaliadas para o desenvolvimento

| Ferramenta | Veredito | Motivo |
|---|---|---|
| Claude Code (subagentes, skills) | Usada | Sessões paralelas para conversão do MiniLM, rota `/wiki` e script de retreino; skill `avaliar-verificador` e agente `analista-erros-verificador` versionados em `.claude/` |
| `uv` | Usada | Ambientes Python reproduzíveis com lockfile para harness, spikes e treino |
| MCP (XcodeBuildMCP) | Usada | Build e testes Swift no simulador e no iPhone nas rodadas de validação |
| Ollama (LLM local) | Planejada, só desenvolvimento | Rotular pares NLI do domínio de notícias para o retreino; nunca no app. Exige ~15 GB livres de disco |
| RAG | Parcial | O pipeline já é recuperação + leitura por NLI; a geração é justamente o que está fora do escopo |
| Claude Agents SDK | Descartada | Custo de API à parte; subagentes do Claude Code cobrem o uso |
| LangSmith | Descartada | SaaS que receberia textos das consultas; conflita com a política de privacidade |
| LangGraph, n8n | Descartadas | Orquestram LLMs/fluxos com servidor; o pipeline é determinístico e roda no aparelho |
| pgvector | Descartada | Exige Postgres hospedado; um índice vetorial, se preciso, roda no aparelho |
| Docker | Descartada | Core ML só roda em macOS e contêiner no Mac não usa a GPU/MPS |
| Cline | Descartada | Duplica o agente de código já usado |
