# NLI v2 — retreino local do BERTimbau-base

Pipeline para retreinar o NLI do Verificador no Mac (MPS, FP32, sem custo
externo), partindo de `neuralmind/bert-base-portuguese-cased` na revisão
`94d69c95f98f7d5b2a8700c420230ae10def0baa`, porque o checkpoint PyTorch do
Spike 9 está perdido. **A execução A (gold + InferBR + aumentos, sem os
vizinhos semânticos do teste) está em andamento desde 07/12/2026, 17h49**, em
`build/train_a/`, com fim previsto perto das 4 h de 08/12. Antes dela rodaram
o smoke de 24/11/2026 e, em 07/12/2026, já com o teste congelado protegido, a
preparação com InferBR e aumentos (`--prepare-only --estimate`), a avaliação
dos professores, amostras de 500 pares do silver e a auditoria semântica do
treino contra o teste. Até agora só existe a validação da época 1 de A (PLUE
dev macro-F1 0,802; hold-outs 2mil7 0,711 e InferBR 0,909); regressões, teste
congelado e app ainda não foram medidos.

| Arquivo | Papel |
|---|---|
| `../train_nli_v2.py` | prepara os dados (gold + InferBR + `--augment` + `--silver`), treina, seleciona e salva estado retomável |
| `evaluate_nli_v2.py` | avalia um checkpoint nas 15 regressões, no PLUE dev e nos hold-outs 2mil7 e InferBR |
| `build_augmentations.py` | aumentos com rótulo garantido → `build/augment/augment.jsonl` + `augment_stats.json` |
| `teacher_silver.py` | pares do domínio rotulados por consenso de três professores → `build/silver/<execução>/teacher_silver.jsonl` + `teacher_silver_stats.json` |
| `teachers.py` | professores com revisão fixa, conferência do `id2label` e sondas de ordem (falha fechada) |
| `domain_pairs.py` | corpus dos snapshots Tavily: frases, títulos, exclusões por URL/afirmação, embeddings MiniLM |
| `evaluate_teachers.py` | professores + NLI atual (Core ML) nas regressões, no PLUE dev e no InferBR test → `build/teachers/teacher_eval.json` |
| `audit_test_overlap.py` | auditoria semântica: maior cosseno MiniLM entre os textos do treino (gold, aumentos, silver) e os do teste congelado → `build/audit/test_overlap.json` + `test_neighbors.jsonl` (a de 07/12/2026 virou `test_neighbors.jsonl`) |
| `test_neighbors.jsonl` | 52 textos do gold e dos aumentos com cosseno ≥ 0,80 a algum texto do teste congelado (auditoria de 07/12/2026); no `DEFAULT_PROTECTED` por decisão do usuário e obrigatório, como o teste |
| `../test_nli_data.py` | testes sem torch: InferBR, leitores, textos e URLs protegidos, teste congelado e lista de vizinhos obrigatórios, modelos de boato e discussão, troca de número e de papéis, corpus e exclusão das páginas do teste, ordem dos professores; `FrozenTestLeakTests` confere que nenhum par de treino (gold, aumento ou silver) vem das afirmações, trechos ou URLs do teste: ponta a ponta em `build_datasets` com pares semeados pelo teste e nos arquivos já gerados em `build/` |
| `pyproject.toml` | ambiente `uv`: Python 3.11, torch 2.7.0, transformers 4.46.3 (as versões do Spike 9), pyarrow. Extra `convert`: coremltools 9.0 |
| `build/` | dados, checkpoints e logs, ignorado pelo Git |

## Dados gold

| Fonte | Pares de treino* | Observação |
|---|---:|---|
| PLUE/MNLI v1.0.0 `train.tsv` | 391.496 | mesmo release/MD5 do Spike 9; 40 hipóteses vazias excluídas |
| 2mil7 `pt_mnli` | 23.516 | amostra do MNLI train, logo **as mesmas origens inglesas do PLUE** com outra tradução (reforça 25 mil pares; não serve como hold-out) |
| 2mil7 `pt_fever` | 23.945 | FEVER-NLI (verificação de fatos) |
| 2mil7 `pt_anli` | 23.982 | ANLI R1–R3, premissas mais longas (média de 94 tokens) |
| 2mil7 `pt_ling` | 3.997 | LingNLI |
| 2mil7 `pt_wanli` | 23.959 | WANLI |
| InferBR `train.csv` + `val.csv` | 8.823 | NLI escrito em português (não traduzido); 2.942 entailment, 2.936 neutral, 2.945 contradiction |
| **Total gold** | **499.718** | digest `f7f3ec27…b18c` |

\* Depois dos filtros, com os padrões. O 2mil7 é
`MoritzLaurer/multilingual-NLI-26lang-2mil7` na revisão fixa
`510a2339…0538`. Os cinco parquets `pt_*` somam 36 MB e têm o SHA-256
conferido contra o oid LFS do Hub. Os rótulos 0/1/2 do 2mil7 já seguem a ordem
do app.

**InferBR** (`hapaxlegomenon/InferBR`, revisão fixa
`304b2ca358c4f315a908b69d3d0c607ee101176d`). Os quatro arquivos (`README.md`,
`train.csv`, `val.csv`, `test.csv`) têm SHA-256 e SHA-1 de blob Git fixados no
código e conferidos a cada preparação. **No dataset a ordem é outra**: 0
contradiction, 1 entailment, 2 neutral. O script remapeia para a ordem do app
(0→2, 1→0, 2→1) e, antes, lê o cartão: colunas
`sentence_pair_id, premise, hypothesis, label`, nomes do `class_label` no YAML
e a legenda do texto ("0 – Contradiction…"). Se qualquer um divergir do
esperado, ou aparecer rótulo fora de `0/1/2`, a preparação falha. O `val`
compartilha premissas com o `train` e por isso vai para o treino; o `test`
(premissas disjuntas) vira o hold-out `heldout_inferbr.jsonl` (1.705 pares:
568 entailment, 564 neutral, 573 contradiction), reportado a cada época e
**fora da seleção**. `--no-inferbr` desliga a fonte inteira.

Filtros, todos contados em `training_manifest.json` → `data.filters`:

- **Textos protegidos.** 501 textos de três arquivos padrão:
  `data/known_regressions.jsonl` (30), `data/dev_claims.jsonl` (215, de 160
  afirmações) e o teste congelado `data/test_claims.jsonl` (285, de 126
  afirmações; SHA-256 `9fbac1ee…bb89`). Campos, em qualquer nível do JSON:
  `premise`, `hypothesis`, `claim`, `text`, `sentence1/2`, `evidence_quote` e
  `perturbation.from` (a frase verdadeira de onde saiu um item falso). A
  comparação é feita após NFKC, casefold, espaços e pontuação das bordas. Um
  par sai se premissa ou hipótese (1) é igual a um texto protegido, (2) contém
  como substring um texto protegido de 40 caracteres ou mais, ou (3) contém,
  como palavras inteiras, um texto protegido de 3 palavras ou mais ("É falso
  que a Terra é plana" cai pela regra 3). Vale para treino, dev, hold-outs,
  aumentos e silver. Saíram 7 pares gold (6 WANLI, 1 PLUE), todos variações de
  "a Terra é plana" e "o Sol gira em torno da Terra"; nenhum texto do teste
  coincide com o gold. **O teste é obrigatório**: sem o arquivo,
  `train_nli_v2.py`, `build_augmentations.py` e `teacher_silver.py` param, e o
  manifesto grava em `data.test_set` o SHA-256 dele e se confere com
  `data/test_manifest.json`. `--protected ARQUIVO…` **soma** arquivos aos
  padrões; arquivo inexistente é erro.
- **Páginas protegidas.** Toda string http(s) dos arquivos protegidos
  (`evidence_url`, `perturbation.source_url` etc.) vira uma URL protegida,
  normalizada: sem esquema, `www.`, subdomínio móvel (`m.`, `mobile.`),
  porta padrão, fragmento, codificação percentual, `/amp`, barra final e
  parâmetros de rastreio (`utm_*`, `fbclid`…). São 200: 116 do teste e 84 do
  dev. Linhas de `--augment` e `--silver` com qualquer URL protegida saem como
  `protected_url` (0 nas execuções atuais, porque os geradores já excluem
  essas páginas).
- **Sem vazamento.** Ficam fora do treino os pares e as premissas que
  aparecem no PLUE dev, no hold-out 2mil7 ou no hold-out InferBR.
- **Duplicatas.** Para o mesmo par normalizado fica a primeira ocorrência,
  nesta prioridade: PLUE, 2mil7, InferBR, aumentos, silver. Pares com rótulos
  gold conflitantes são descartados.

O hold-out 2mil7 tem 1.000 pares por fonte, separados por grupo de premissa
original. Ele sai de FEVER, ANLI, LingNLI e WANLI, num total de 4.002 pares, e
é gravado em `heldout_2mil7.jsonl`. A opção `--selection plue+heldout`
seleciona pela média do PLUE dev e do hold-out 2mil7.

## Aumentos (`--augment`, peso 1,0)

`build_augmentations.py` gera pares cujo rótulo é garantido pela construção,
com seed fixa (42, a mesma do treino), deduplicados contra o treino gold
(montado por `train_nli_v2.build_datasets`, mesmos filtros) e sem premissas de
dev/hold-outs. Cada linha traz `kind`, que vira a fonte `aug_<kind>` no
manifesto. Execução de 07/12/2026, já com o teste e as páginas protegidos,
98 s:

| | `kind` | Rótulo | Pares | Construção |
|---|---|---|---:|---|
| (a) | `offtopic` | neutral | 20.000 | premissa = frase completa do `content` de `snapshots/search/*.json`; hipótese = título de **outro** resultado (outra URL e outro snapshot) com cosseno MiniLM < 0,15; até 3 por frase e 12 por título |
| (b) | `rumor` | contradiction | 4.000 | "É falso que {h}", "Não é verdade que {h}", "Checadores desmentem que {h}" |
| (b) | `rumor` | neutral | 4.000 | "Circula nas redes que {h}", "Um vídeo afirma que {h}", "Segundo publicações nas redes sociais, {h}" |
| (b) | `rumor_control_entailment` | entailment | 1.000 | "É verdade que {h}", "Checadores confirmam que {h}": o modelo não pode aprender "moldura de boato ⇒ não-entailment" |
| (b) | `rumor_control_mismatch` | neutral | 1.000 | moldura de desmentido + hipótese de **outro** par: desmentir X não contradiz Y |
| (c) | `number_swap` | contradiction | 2.602 | par entailment com um único número na hipótese, presente uma vez na premissa, trocado por outro do mesmo formato (ano ±40, dia 2–28, porcentagem, etc.) |
| (d) | `discussion` | neutral | 1.500 | a frase discute `h` sem afirmá-la: "Tome como exemplo a teoria de que {h}", "Os defensores dessa ideia dizem que {h}", "Há quem diga que {h}", "Discute-se a hipótese de que {h}", "À primeira vista, parece que {h}" (300 cada) |
| (d) | `discussion_appearance` | neutral | 500 | "X é Y" → "X parece Y" (só com uma cópula simples: é/são/está/estão) |
| (e) | `role_swap` | neutral | 1.500 | relação de evento com papéis trocados (estilo HANS): "Vanessa contratou Fábio ontem." × "Fábio contratou Vanessa." e × "Vanessa foi contratada por Fábio." |
| (e) | `role_swap_control_passive` | entailment | 750 | a passiva que preserva os papéis: "O Chile derrotou a Itália em março." × "A Itália foi derrotada pelo Chile." |
| (e) | `role_order_swap` | contradiction | 375 | ordem estrita com papéis trocados: "Tiago é mais velho que Diego." × "Diego é mais velho que Tiago." |
| (e) | `role_order_converse` | entailment | 375 | a relação inversa: "A Ponte Preta terminou o campeonato à frente do Fortaleza." × "O Fortaleza terminou o campeonato atrás da Ponte Preta." |
| | **Total** | | **37.602** | 28.500 neutral, 6.977 contradiction, 2.125 entailment; SHA-256 `d1bef19e…9f3a` |

- Em (b), `{h}` é uma hipótese curta e declarativa (3–14 palavras, sem
  pergunta, aspas, pronome de primeira/segunda pessoa ou negação inicial) de
  pares entailment de PLUE, 2mil7 e InferBR (115.584 disponíveis), cada uma
  usada uma vez. A primeira palavra vira minúscula, exceto siglas, caixa mista
  e palavras que no corpus aparecem mais vezes capitalizadas do que
  minúsculas fora do início da frase (nomes próprios). O teto de 10 mil
  inclui os controles (20 %).
- Em (c), a troca é recusada quando não garante contradição: "mais de",
  "até", "cerca de", faixas ("280-300", "entre 280 e 300"), números que
  identificam a entidade ("a primária de 2000", "década de 1960", "seção
  605", "Boeing 737"), moeda depois de quantificador e o número 1. Foram
  recusados 8.290 dos 10.896 pares elegíveis. Numa conferência manual de 8
  pares sorteados, todos eram contradições plausíveis, mas houve ruído
  herdado: um fragmento de frase do PLUE e um ano trocado em frase que não
  exclui o outro ano ("Em 1971, Clinton fez melhor…"). O mesmo ruído aparece
  em (b), por exemplo "É falso que uma cidade na Gália.": o rótulo continua
  certo, mas a frase é agramatical.
- Em (d), `{h}` vem do mesmo conjunto de (b), sem repetir hipóteses já usadas
  em (b) (105.663 disponíveis). As molduras nunca afirmam `h`, então não há
  controle de entailment próprio; os controles de (b) ("É verdade que…")
  impedem a regra "frase que contém h numa moldura ⇒ neutral".
- Em (e), as entidades são genéricas (20 nomes de pessoa, 12 clubes, 15
  países) e nenhuma foi tirada do dev ou do teste; são 14 verbos de evento e 4
  relações de ordem, com concordância de gênero e contrações ("pelo", "da").
  Na relação de evento a troca é **neutral**, como no HANS: "Fábio contratou
  Vanessa" pode ter acontecido em outra ocasião. Na ordem estrita ("mais
  velho", "à frente", "acima no ranking") as duas ordens não podem valer
  juntas, então a troca é **contradiction**. Premissa e hipótese têm sempre
  as mesmas entidades; nas trocas ativas, as mesmas palavras, e só a ordem
  decide o rótulo.
- Em (a), saem frases e títulos protegidos (regras acima: 48 frases, 2
  títulos), os que têm cosseno ≥ 0,80 com algum texto protegido (320 frases,
  194 títulos) e, sempre, os resultados das 200 páginas protegidas (37
  resultados no corpus atual), as frases de mesmo texto que aparecem nessas
  páginas (9) e as buscas feitas para as 169 afirmações do teste (`claim` e
  `perturbation.from`; nenhuma no corpus atual). O corpus de 07/12/2026: 204
  arquivos (um 502 sem resultados), 3.990 resultados depois da exclusão,
  12.781 frases e 1.863 títulos utilizáveis.
- **Limites**: o `offtopic` cobre só pares claramente sem relação (cosseno
  < 0,15). Os erros dominantes do NLI atual no dev são entre frases do mesmo
  tema: os exemplos da análise do dev têm cosseno MiniLM de 0,24 a 0,73
  ("Serra da Saudade é a cidade menos populosa…" × "São Paulo é a cidade mais
  populosa…": 0,24; "A relação da Terra com a lua…" × "A Lua é o satélite
  natural da Terra": 0,61; "A República foi proclamada em 1889…" × "A
  independência do Brasil foi proclamada em 1889": 0,73). A troca de número
  não cobre "mesma data, outro evento". (e) não inclui relações físicas como
  "gira em torno de" (o erro Sol/Terra do dev); se o modelo generaliza para
  elas, só o dev vai mostrar. Superlativos e ordinais ("a cidade mais
  populosa" × "a menos populosa", "a segunda maior") ficaram de fora: o
  harness já os bloqueia por regra, e o rótulo depende de detalhes (mesmo
  sujeito ou não, unicidade do superlativo) que só ficam garantidos com
  entidades sintéticas, como em (e). Seria a próxima família, se o dev
  mostrar que vale.

## Silver dos professores (`--silver`, peso 0,5)

**Professores** (`teachers.py`; o `id2label` de cada um é conferido contra o
config e contra seis sondas antes de rotular qualquer par; erro de ordem
inverte o modelo, então a falha aborta). Avaliação de 07/12/2026
(`evaluate_teachers.py`, 59 s em MPS; amostras fixas de 1.000 pares do PLUE
dev e 500 do InferBR test):

| Modelo | Revisão | Ordem | Sondas | Regressões | PLUE dev macro-F1 | InferBR test macro-F1 |
|---|---|---|---:|---:|---:|---:|
| `MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7` | `b5113eb3…` | config `entailment/neutral/contradiction` | 6/6 | 11/15 | 0,838 | 0,897 |
| `giotvr/bertimbau_large_plue_mnli_fine_tuned` | `39d51069…` | config genérico `0/1/2`; ordem MNLI confirmada só pelas sondas (e pelo Spike 7) | 6/6 | 12/15 | 0,811 | 0,850 |
| `symanto/xlm-roberta-base-snli-mnli-anli-xnli` | `d3e3fd24…` | config `ENTAILMENT/NEUTRAL/CONTRADICTION` | 6/6 | 9/15 | 0,760 | 0,842 |
| NLI atual (Core ML do Spike 9, referência) | — | `NLILabels.json` | 6/6 | 13/15 | 0,816 | 0,858 |

Nenhum professor supera o NLI atual nas regressões. Isso pode ser viés de
seleção (o Spike 9 foi aprovado olhando essas regressões), e o PLUE dev serviu
de seleção ao NLI atual. Nenhum desses números é teste cego.

**Regra de consenso** (`teacher_silver.py`): os três concordam no argmax e
cada um dá p ≥ 0,9 à classe. Medida no gold:

| Conjunto | Cobertura | Acerto | Observação |
|---|---:|---:|---|
| Regressões (15) | 3/15 | 3/3 | os professores discordam em 7 das 15 |
| PLUE dev (1.000) | 43,8 % | 97,0 % | neutral sub-representado: 16 % dos cobertos |
| InferBR test (500) | 53,4 % | 100 % | |

**Amostras de 07/12/2026** (500 candidatos cada, `build/silver/sample/`, com
todas as probabilidades em `labeled_candidates.jsonl`): premissa = frase do
`content`, hipótese = título de outro resultado com cosseno MiniLM entre 0,35 e
0,80, até 3 candidatos por frase e 25 por título, outra URL. Houve três
amostras; a atual exclui as 200 páginas protegidas (dev e teste), as frases de
mesmo texto que aparecem nelas e as buscas do teste.

- Amostra atual: 278 pares com os três de acordo (257 neutral, 19
  contradiction, 2 entailment), 222 com desacordo, 272 de acordo mas com algum
  p < 0,9. **Ficaram 6 (1,2 %), todos neutral.** As anteriores mantiveram 11
  (2,2 %: 9 neutral, 2 contradiction) e 5 (1,0 %, neutral). O gargalo é o
  BERTimbau-large: abaixo de 0,9 em 266 dos 272 (mediana do seu p máximo:
  0,72, contra 0,89 do mDeBERTa e 0,999 do XLM-R); ele quase nunca prevê
  entailment nesses pares (5 de 500).
- **Todas as "contradições" por consenso estão erradas**: 19 de 19, 21 de 21
  e 7 de 7 nas três amostras são notícias sem relação, em geral com números ou
  datas diferentes. As 2 mantidas com p ≥ 0,9 na segunda amostra também:
  "Logomarca especial do Estadão… para celebrar os 150 anos do jornal" ×
  "Evento marca os 516 anos do descobrimento do Rio São Francisco" (p mínimo
  0,96). É o mesmo erro dominante do NLI atual no dev (contradição ≥ 0,9 para
  frase fora do tema): os professores o compartilham, e o silver o ensinaria.
- Com p ≥ 0,8 ficariam 16,4 % (78 neutral, 4 contradiction); com p ≥ 0,7,
  31,2 %.
- Os tetos por frase/título deixam 36.372 candidatos alcançáveis (de 842.308
  pares no intervalo de cosseno). A 23,6 pares/s (três professores, MPS), a
  execução completa levaria **cerca de 26 min de rotulação e manteria cerca de
  440 pares**, longe do teto de 15 mil (`full_run_estimate` em
  `teacher_silver_stats.json`).

Consequência: **com a regra atual, não vale rodar B.** O silver acrescentaria
~440 pares (0,08 % do treino). Nas três amostras, 20 dos 22 mantidos são
neutral, redundantes com o `offtopic`, e os 2 contradiction estão errados,
justamente no erro que se quer corrigir. As alternativas (descartar o silver,
manter só os neutral ou mudar a geração de candidatos e medir o consenso em
pares do domínio rotulados) são decisão do usuário.

## Aviso: os snapshots são as buscas do dev

Todos os arquivos de `snapshots/search` são buscas feitas para as afirmações
de `data/dev_claims.jsonl`. O aumento `offtopic` e o silver usam frases e
títulos desses resultados. As afirmações do dev estão protegidas (regras
exata/frase e cosseno ≥ 0,80) e as 84 páginas citadas pelo dev saem do
corpus, mas um NLI treinado com esses pares já viu as outras páginas que as
buscas do dev devolveram: **o dev deixa de ser cego para o NLI** e não serve
para promover o modelo.

O teste congelado (`data/test_claims.jsonl`, 07/12/2026) entra por padrão no
treino, nos aumentos e no silver: textos protegidos, páginas citadas e buscas
feitas para as suas afirmações (se forem coletadas para `snapshots/search`,
saem sozinhas). `--exclude-claims` e `--exclude-urls` somam outros arquivos.
Se o dev ou o teste mudarem, gerar de novo aumentos e silver antes de treinar:
o treino reaplica as regras de texto e de URL protegidos a todas as linhas,
mas o filtro por cosseno e a exclusão das buscas e das frases de mesmo texto
só existem nos geradores (o `augment_stats.json` e o
`teacher_silver_stats.json` gravam o SHA-256 dos arquivos protegidos usados).

**Vizinhos semânticos do teste** (`audit_test_overlap.py`, 07/12/2026, 11
min em MPS). As regras de texto e URL não pegam paráfrases, e o teste cobra
fatos enciclopédicos que também estão no gold público. Contra os 267 textos
únicos do teste (MiniLM), 70 dos 537.326 pares de A + amostra silver têm
cosseno ≥ 0,80 com 22 desses textos: PLUE 30, 2mil7 38 (FEVER 25, ANLI 7,
WANLI 4, MNLI 2) e 2 aumentos que reaproveitam frases do gold. Com ≥ 0,90 são
9 pares (7 textos); com ≥ 0,95, 2: "A santa Revolução Russa começou em 1917."
× "A Revolução Russa teve início em 1917." (0,96) e "Mona Lisa foi uma obra de
arte criada pelo Leonardo da Vinci." (0,95). Esses pares não vêm do teste: os
do PLUE já estavam no treino do Spike 9. Entre 0,80 e 0,85 há ruído de frases
curtas ("É como o México." × o trecho "foi sediada no México"). Os aumentos
construídos ficam abaixo de 0,80 (papéis: 0,72; discussão: 0,80), e o silver
também (0,80). **Decisão do usuário (07/12/2026): tirar os vizinhos, por padrão.** A lista
versionada `nli_v2/test_neighbors.jsonl` (52 textos, SHA-256 `a9820e81…`,
cópia idêntica da auditoria) está no `DEFAULT_PROTECTED`, e o treino recusa
rodar sem ela. Saem 72 pares: 70 gold (PLUE 30, FEVER 27, ANLI 7, WANLI 4,
MNLI 2) e 2 aumentos (boato e troca de número). Ficam 537.248; dev e hold-outs
não mudam. A execução A foi lançada antes, com `--protected
nli_v2/build/audit/test_neighbors.jsonl`: os textos protegidos são os mesmos
(553, conferido), então os dados e o `--resume` não mudam. Se forem rodados de
novo, `build_augmentations.py` e `teacher_silver.py` também aplicam o filtro
de cosseno contra esses 52 textos; o `augment.jsonl` atual continua válido (o
treino tira os 2 aumentos). Uma auditoria nova mede o treino já sem a lista:
vizinhos que aparecerem com dados novos entram como linhas novas na lista
versionada.

## Protocolo (igual ao Spike 9)

AdamW, LR 2e-5 com schedule linear e warm-up de 10%, weight decay 0,01, clip
1,0, microbatch 16 × acumulação 2 (batch efetivo 32), 3 épocas, `max_len`
256, seed 42 e FP32. Os lotes são agrupados por comprimento, com padding
múltiplo de 32, e o cache MPS é liberado a cada 100 updates. Rótulos: 0
entailment, 1 neutral, 2 contradiction. O checkpoint é escolhido pelo maior
macro-F1 no PLUE `dev_matched` (9.815 pares), com o loss como desempate. Os
hold-outs 2mil7 e InferBR são reportados a cada época. As regressões não
entram no treino nem na seleção. Aumentos têm peso 1,0 no loss; silver,
`--silver-weight` (padrão 0,5).

Para retomar, o script grava `build/<execução>/state/train_state.pt` (modelo,
otimizador, scheduler, RNG e posição exata no lote) a cada `--save-every`
updates (padrão 1.000, cerca de 11 min), ao fim de cada época e ao receber
Ctrl-C ou SIGTERM. Nesses dois sinais, ele salva no próximo update e sai com
código 3. Com `--resume`, o script recusa retomar se os digests dos dados, os
hiperparâmetros ou o schedule tiverem mudado. Ao concluir, o estado é
apagado; use `--keep-state` para mantê-lo.

O manifesto e o `train.log` registram o SHA-256 (e MD5/blob, quando há) de
cada arquivo de origem, inclusive `--augment` e `--silver`, os digests dos
conjuntos finais (treino, dev e hold-outs), as contagens por fonte e rótulo, a
revisão do modelo base e as versões do runtime.

## Comandos

Todos partem de `Minotaur-s/evaluation/`. Os scripts novos rodam com
`HF_HUB_OFFLINE=1` (MiniLM e professores já estão no cache).

```bash
uv sync --project nli_v2 --python 3.11 --extra convert
```

Testes (sem torch, a partir de `Minotaur-s/`):

```bash
python3 -m unittest discover -s evaluation -p 'test_*.py'
```

### Geração e validação (já executadas em 07/12/2026)

Avaliar professores e NLI atual (cerca de 1 min):

```bash
uv run --project nli_v2 --extra convert python nli_v2/evaluate_teachers.py
```

Aumentos (cerca de 1,5 min):

```bash
uv run --project nli_v2 python nli_v2/build_augmentations.py
```

Amostra do silver, com todas as probabilidades em `labeled_candidates.jsonl`
(cerca de 1 min):

```bash
uv run --project nli_v2 python nli_v2/teacher_silver.py --max-candidates 500 --dump-candidates --output-dir nli_v2/build/silver/sample
```

Auditoria semântica do treino contra o teste congelado (cerca de 12 min; mede
o treino já sem a lista versionada de vizinhos):

```bash
uv run --project nli_v2 python nli_v2/audit_test_overlap.py --augment nli_v2/build/augment/augment.jsonl --silver nli_v2/build/silver/sample/teacher_silver.jsonl
```

Preparar a execução A e estimar o tempo, sem treinar (cerca de 1,5 min):

```bash
uv run --project nli_v2 python train_nli_v2.py --prepare-only --estimate --augment nli_v2/build/augment/augment.jsonl --output-dir nli_v2/build/prepare_a
```

Esse comando rodou antes da exclusão dos vizinhos (537.320 pares). Com a lista
agora padrão, ele dá 537.248, como medido em `build/prepare_a_neighbors/` (sem
`--estimate`).

### Execuções

O teste congelado e a lista de vizinhos semânticos do teste
(`nli_v2/test_neighbors.jsonl`) já são protegidos por padrão; nenhum argumento
extra é necessário.

1) **Execução A** (gold + InferBR + aumentos, sem os vizinhos do teste), em
andamento desde 07/12/2026, 17h49. Foi lançada com `--protected
nli_v2/build/audit/test_neighbors.jsonl`, hoje redundante: retomar com ou sem
ele dá os mesmos dados. `caffeinate` impede o Mac de dormir; o log também vai
para `nli_v2/build/train_a/train.log`:

```bash
caffeinate -dims uv run --project nli_v2 python train_nli_v2.py --augment nli_v2/build/augment/augment.jsonl --output-dir nli_v2/build/train_a
```

2) Silver completo (cerca de 27 min). **Não recomendado com a regra atual**;
ver a seção do silver:

```bash
uv run --project nli_v2 python nli_v2/teacher_silver.py --output-dir nli_v2/build/silver/full
```

3) **Execução B** (A + silver com peso 0,5), depois de A terminar; rodar as
duas ao mesmo tempo dividiria a GPU e a memória (o smoke usou ~7 GB de driver
MPS) e deixaria ambas mais lentas:

```bash
caffeinate -dims uv run --project nli_v2 python train_nli_v2.py --augment nli_v2/build/augment/augment.jsonl --silver nli_v2/build/silver/full/teacher_silver.jsonl --silver-weight 0.5 --output-dir nli_v2/build/train_b
```

4) Depois de uma interrupção, repetir o mesmo comando com `--resume`.

5) Avaliar o checkpoint selecionado (regressões, PLUE dev e os dois
hold-outs, com matrizes de confusão; `max_length` 512, como no app). Para B,
trocar `train_a` por `train_b`:

```bash
uv run --project nli_v2 python nli_v2/evaluate_nli_v2.py --checkpoint nli_v2/build/train_a/checkpoint-best --output nli_v2/build/train_a/evaluation.json
```

6) Exportar para Core ML com o conversor do Spike 9, **sem modificação**. Ele
lê `model_version` de `training_summary.json`, que traz
`bertimbau-base-nli-v2` no treino completo e `bertimbau-base-nli-v2-smoke`
em qualquer execução com `--max-*`. O conversor também confere `status:
COMPLETE` e `selected_checkpoint`, quantiza para INT8 e grava a paridade
PyTorch × Core ML. Rodar a partir da raiz do app (`Minotaur-s/`):

```bash
uv run --project evaluation/nli_v2 --extra convert python spikes/09-nli-base-search/convert_trained_model.py --checkpoint evaluation/nli_v2/build/train_a/checkpoint-best --output-dir evaluation/nli_v2/build/train_a/coreml
```

O pacote sai com o nome herdado `bertimbau_base_plue_dynamic512_int8.mlpackage`.
O que identifica a versão é o metadado. As execuções A e B usam o mesmo
`model_version`; o diretório de saída as distingue. Para promover, seguir o
`evaluation/README.md` e o `CLAUDE.md`: sondas de ordem de rótulos, paridade,
RAM/latência em iPhone físico, regressões e teste cego. Além disso,
`VerificationModelManifest.json` e `EvidencePolicy.json` precisam usar o mesmo
`model_version`. Este pipeline não substitui os modelos do app.

## Estimativa de tempo e disco do treino completo

**Tempo de cada execução: cerca de 9,5 h, com faixa provável de 9 a 11 h**,
no mesmo Mac do Spike 9. A estimativa (`--estimate`, gravada em
`build/prepare_a/prepare_manifest.json`) parte de duas medidas:

- o Spike 9 levou 23.333 s (6 h 29 min) para 3 épocas só de PLUE;
- a execução A tinha 537.320 pares (499.718 gold + 37.602 aumentos) antes
  da exclusão dos vizinhos do teste (−72, efeito desprezível no tempo) e
  1,444× mais tokens com padding por época (38,6 M contra 26,7 M), porque ANLI e
  FEVER são mais longos (94 e 75 tokens em média); os aumentos têm 17
  (troca de papéis) a 54 (troca de número).

Daí sai 33.797 s, cerca de 9 h 23 min. Somam-se 3 validações (PLUE dev e os
dois hold-outs, ~15,5 mil pares cada) e as gravações de estado (~6 s cada,
umas 50 no total). Como a atenção cresce mais que linearmente, sequências
longas puxam para cima. O smoke mediu 30–54 ex/s em regime, compatível com os
50,5 ex/s do Spike 9. Resultam 33.583 lotes por época, ou 16.792 updates por
época, ou 50.376 no total (com a exclusão: 33.578, 16.789 e 50.367). A execução B só acrescenta os pares silver
mantidos (~440 com a regra atual), sem mudança perceptível de tempo. A e B em
sequência: cerca de 19 h.

**Medido na execução A** (07/12/2026): 0,71 s por update (15.000 updates entre
18h02 e 21h00, ~45 ex/s) e 3 h 21 min para a época 1 com a validação.
Projeção: cerca de 10 h no total, fim perto das 4 h de 08/12, dentro da faixa
prevista.

**Disco: reservar ≥ 5 GB livres por execução em andamento** além do que já
existe.

| Item | Tamanho |
|---|---:|
| `.venv` (já criado) | 0,58 GB |
| Dados (`build/data`, já baixados, com InferBR) | 0,44 GB |
| Aumentos (`build/augment`) | 0,02 GB |
| Modelo base (0,84 GB), MiniLM (0,46 GB) e professores (5,2 GB) no cache HF, já presentes | 6,5 GB |
| `state/train_state.pt` | 1,31 GB, **pico de 2,6 GB** durante a troca atômica |
| `checkpoint-best` | 0,44 GB |
| Export Core ML INT8 | 0,10 GB |
| Logs, métricas, hold-outs | < 0,02 GB |
| **Pico novo durante o treino** | **≈ 3,2 GB** (cai para ≈ 0,55 GB ao concluir) |

A memória unificada do Mac de 24 GB comporta a configuração 16×2: o smoke
usou ~1,8 GB alocados e ~7 GB de driver MPS. O microbatch 32 do Spike 9
falhou por falta de memória; não usar.

## Smoke executado (24/11/2026)

Configuração: `--max-train-samples 500 --max-eval-samples 200 --max-steps 20
--save-every 5`, com interrupção forçada no update 12 e depois `--resume`.
Foi antes do InferBR e dos aumentos.

- Download e validação dos dados: PLUE MD5/SHA-256 e os 5 parquets conferem.
- MPS: 20 updates em 40,5 s de treino. A retomada recomeçou no lote 24 da
  época 1 (update 12), o estado foi salvo nos updates 5, 10, 12 e 15 e na
  troca de época, a seleção ficou na época 1 e o status final foi `COMPLETE`.
- `evaluate_nli_v2.py`: rodou nas 15 regressões (3/15 aceitas), em 300 pares
  do PLUE dev (macro-F1 0,215) e no hold-out. Esses números são **esperados
  de um modelo quase aleatório** com 20 updates e não medem qualidade.
- Conversão Core ML sem alterar o conversor: metadado `model_version =
  bertimbau-base-nli-v2-smoke`, cosseno mínimo de paridade 0,99989, argmax
  idênticos e 104 MB em INT8.
- Os pesos do smoke foram apagados para liberar disco. Ficaram logs e JSONs
  em `build/smoke/`.
