# Proxy gratuito de busca — contrato v2

O app envia consultas curtas por POST; o Worker protege a chave Tavily e impõe a política de custo. Não chama LLM, não guarda consultas/artigos/resultados e não registra corpos. D1 armazena somente mês, contadores produção/avaliação, minuto e rajada. Não há cache de conteúdo nem IDs de pessoas/aparelhos.

## Política imposta no servidor

- `search_depth=basic`, `max_results=20`, `include_answer=false`, `auto_parameters=false`, `language=pt`, `filter_by_language=true`.
- Lista de domínios do servidor; `query_kind=factCheck` escolhe o subconjunto de checagem. Os domínios fornecidos pelo cliente são ignorados.
- Até 200 grafemas na consulta e corpo de até 8 KiB. Campos de chaves, custo, respostas geradas e extração remota são descartados.
- Uma reserva SQLite/D1 atômica ANTES de cada fetch externo: 800 chamadas produção + 200 avaliação/mês; teto global 1.000. Tentativas incertas não são devolvidas ao orçamento.
- Máximo global de 30 chamadas/minuto. Isso limita rajadas; não autentica instalações nem impede alguém de esgotar a cota pública.
- Contadores por mês UTC. Antes de ativar, confirmar o ciclo real da conta Tavily e reconciliar consumo já realizado no mês. O plano da conta deve ser **Researcher/Free, sem pay-as-you-go**. O Worker não altera o faturamento da conta.
- Avaliação exige o secret independente `EVALUATION_KEY`, enviado no header `X-Evaluation-Key`; nunca embarcado no app. Clientes comuns usam produção. A reserva de avaliação não pode ser escolhida por campo JSON.
- Falha do D1 impede a chamada externa. Timeout externo 4,5 segundos; o app também aplica orçamento total por verificação e limite de três tentativas.

A allowlist está em `src/domains.js`; o teste confere igualdade com o Swift. Alterar os dois cadastros na mesma mudança. Preservar allowlist também no aparelho e validar URLs finais dos artigos.

## Rota `POST /wiki` — Wikipédia PT (gratuita)

Fonte enciclopédica para fatos estáveis/triviais. O Worker consulta `pt.wikipedia.org` em nome do app, de modo que o IP do usuário não chega à Wikimedia. Não usa chave, não chama Tavily nem LLM, não lê nem escreve o D1 e não registra consultas. **Ainda não implantada**: implantar só com confirmação do usuário.

- Entrada: `{ "query": string }`, com a mesma validação da busca (JSON, corpo ≤ 8 KiB, 1–200 grafemas). Outros campos são ignorados.
- Upstream: `list=search` (`srlimit=3`, espaço principal) e, para as duas melhores páginas, `prop=extracts|info|pageprops` com `exintro=1`, `explaintext=1` e `inprop=url`, uma página por chamada. Só a introdução (texto antes do primeiro título) é pedida. Na API MediaWiki um booleano presente vale verdadeiro com qualquer valor (inclusive `0`): para voltar ao artigo inteiro é preciso remover `exintro`, não trocá-lo por `0`. Páginas de desambiguação e extratos vazios são descartados.
- `User-Agent` conforme a política da Wikimedia, com nome, versão e o contato público do projeto: `FatoOuFarsa-Verificador/1.0 (https://github.com/GabriellaSMTomoda/Minotaur-s; …)`. Sem e-mail ou dados pessoais. Timeout único de 4 s para as três chamadas.
- Resposta 200 no formato de itens Tavily: `{ "query", "results": [{ "url", "title", "content", "raw_content", "score" }] }`. `url` é sempre `https://pt.wikipedia.org/wiki/…` (canônica da API ou reconstruída do título); `raw_content` traz até 2.500 caracteres da introdução e `content`, até 2.000 (início do mesmo texto). `score` é só a posição na busca (1; 0,67), não confiança. Sem `published_date`: a data de edição não é data de publicação. Busca sem resultados devolve `results: []`.
- `X-Evaluation-Key` é opcional; se enviado, precisa estar correto (senão 403) e usa uma faixa de rajada separada.
- Rajada: 30 chamadas/minuto por faixa, contadas **em memória por isolate** (sem D1). É barato e contém rajadas locais, mas não é um teto global.
- Erros: 400/413 entrada inválida; 403 credencial de avaliação errada; 405 método; 429 + `rate_limited` com `Retry-After: 60`; 502 `upstream_failed` (status ≠ 2xx, erro da API ou falha de rede em qualquer chamada); 504 `upstream_timeout`. Falha de leitura nunca vira lista vazia. `Cache-Control: no-store`.
- `pt.wikipedia.org` fica em `WIKIPEDIA_HOST` (`src/domains.js`), fora de `ALLOWED_DOMAINS`: aquela lista vai para a Tavily e espelha a allowlist Swift. O app precisa aceitar esse host na sua etapa.

## Rota `POST /factcheck` — checagens publicadas (Google Fact Check Tools)

Devolve checagens (marcação ClaimReview) publicadas por agências e indexadas pelo Google. O Worker consulta a API em nome do app, de modo que o IP do usuário não chega ao Google. Não chama Tavily nem LLM, não lê nem escreve o D1 e não registra consulta nem chave. **Ainda não implantada**: depende da chave criada pelo usuário (abaixo) e de confirmação para implantar.

- Entrada: `{ "query": string }`, com a mesma validação da busca (JSON, corpo ≤ 8 KiB, 1–200 grafemas após `trim`). Outros campos são ignorados. `X-Evaluation-Key` é opcional; se enviado, precisa estar correto (senão 403) e usa uma faixa de rajada separada.
- Upstream: `GET https://factchecktools.googleapis.com/v1alpha1/claims:search` com `query`, `languageCode=pt` e `pageSize=10`. A chave vai só no header `X-Goog-Api-Key`, nunca na URL; nenhum header do cliente é repassado. Timeout de 4 s.
- Resposta 200, com `Cache-Control: no-store`:

  ```json
  {
    "query": "Vacina causa autismo",
    "results": [{
      "claim": "Vacinas causam autismo",
      "claimant": "Redes sociais",
      "claim_date": "2024-05-01T12:30:00Z",
      "publisher": "Aos Fatos",
      "publisher_site": "aosfatos.org",
      "url": "https://www.aosfatos.org/noticias/…",
      "title": "É falso que vacinas causem autismo",
      "rating": "Falso",
      "review_date": "2024-05-10T00:00:00Z",
      "language": "pt"
    }]
  }
  ```

- Um item por par `claims[]` × `claimReview[]`, na ordem do Google, no máximo 10. `query` é a consulta validada. Só entram revisões com `url` https válida, sem usuário/senha e com até 2.048 caracteres (re-serializada); as demais são descartadas, nunca cortadas.
- Origem dos campos: `claim` ← `text`, `claimant`, `claim_date` ← `claimDate`, `publisher`/`publisher_site` ← `publisher.name`/`publisher.site` (site em minúsculas), `url`, `title`, `rating` ← `textualRating`, `review_date` ← `reviewDate`, `language` ← `languageCode`. **Todos, exceto `url`, podem ser `null`** (ausentes, vazios ou de tipo errado).
- Textos em uma linha (espaços colapsados), cortados por code points e, quando possível, em fim de palavra: `claim` ≤ 500, `title` ≤ 300, `rating` ≤ 80, `claimant`/`publisher`/`publisher_site` ≤ 200, `language` ≤ 35. Datas RFC 3339 válidas saem em UTC `AAAA-MM-DDTHH:MM:SSZ`; ausentes ou inválidas (inclusive dias inexistentes) saem `null`.
- `rating` é texto livre da agência ("Falso", "Enganoso", "Verdadeiro, mas…"); o Worker não o interpreta. Não há filtro de domínio: `url`/`publisher_site` passam pela allowlist e pela validação de URL final do app. Sem checagens → `results: []` (o Google omite `claims`).
- Rajada: 30 chamadas/minuto por faixa, em memória por isolate e em janela própria (separada de `/wiki`). Não é teto global.
- Erros: 400/413 entrada inválida; 403 credencial de avaliação errada; 405 método; 429 + `rate_limited` com `Retry-After: 60`; 503 `configuration` sem o secret `FACTCHECK_API_KEY` (fonte desativada, sem retry); 502 `upstream_failed` (status ≠ 2xx do Google, inclusive chave inválida ou cota, JSON/formato inesperado, falha de rede); 504 `upstream_timeout`. Falha nunca vira lista vazia. Erros trazem `X-Search-Error` e `Cache-Control: no-store`.

### Chave do Google — passo do usuário

O próprio usuário cria a chave e a grava no Worker; ela nunca passa pelo app, pelo repositório ou por agentes.

1. No Google Cloud Console, num projeto seu, ativar **Fact Check Tools API** (APIs e serviços → Biblioteca).
2. Em APIs e serviços → Credenciais, criar uma chave de API e, em "Restrições de API", limitá-la à **Fact Check Tools API**. Sem restrição de aplicativo: as chamadas saem do Worker, sem IP fixo nem referenciador. Não vincular faturamento ao projeto por causa desta API.
3. Em `proxy/`, rodar `npx wrangler secret put FACTCHECK_API_KEY` e colar a chave no prompt seguro — nunca em argumentos, arquivos, fixtures, mensagens ou logs. `TAVILY_API_KEY` e `EVALUATION_KEY` continuam como estão (`npx wrangler secret list` mostra só os nomes).

`wrangler secret put` publica na hora uma versão com o código já implantado mais o secret; a rota só passa a existir quando esta versão do código for implantada, o que exige confirmação do usuário. Sem o secret, `/factcheck` responde 503 `configuration` e as demais rotas seguem normais.

## Compatibilidade com o Worker implantado

O Worker implantado em 04/11/2026 não roteia POST por caminho: `POST /wiki` ou `POST /factcheck` contra ele vira busca Tavily comum, **gasta uma reserva de produção** e devolve resultados de notícias no formato Tavily. O app só deve chamar essas rotas depois que esta versão estiver implantada, e deve validar o host de cada `url` (`pt.wikipedia.org` em `/wiki`).

## Preparação e implantação

```sh
npm ci
npm test
npx wrangler deploy --dry-run
npx wrangler login
npx wrangler d1 create minotaurs-search-budget
```

Adicionar o `database_id` retornado ao binding `SEARCH_BUDGET` de `wrangler.jsonc`. O arquivo já declara nome e migrations; IDs de banco não são segredos. Aplicar a migração antes de implantar:

```sh
npx wrangler d1 migrations apply minotaurs-search-budget --remote
npx wrangler secret list
# A chave existente TAVILY_API_KEY deve ser preservada.
# Se a chave não existir, usar o prompt seguro: npx wrangler secret put TAVILY_API_KEY
npx wrangler secret put EVALUATION_KEY
# Opcional, feito pelo próprio usuário (ver /factcheck): npx wrangler secret put FACTCHECK_API_KEY
npx wrangler deploy
```

`EVALUATION_KEY` é opcional para o tráfego de produção; sem ele, a faixa de avaliação fica inacessível. `FACTCHECK_API_KEY` também é opcional; sem ele, só `/factcheck` fica desativada. Não colocar chaves em argumentos, fixtures, arquivos versionados ou logs. Não habilitar plano Workers pago.

Ao migrar no meio do mês, inserir/reconciliar o consumo existente no D1, incluindo uso de outras chaves da mesma conta Tavily, antes de liberar tráfego. Uma conta nova com consumo zero pode iniciar sem linhas. Não zerar contadores do mês para recuperar disponibilidade. O servidor recusa buscas se o binding/tabela estiver ausente.

A URL do Worker permanece a mesma. Requisições antigas continuam aceitas: seus parâmetros são restringidos à política v2. Novos clientes toleram o Worker anterior, mas só a implantação v2 ativa o teto atômico. `wrangler deploy --dry-run` não implanta nada.

## Erros

| Status / marcador | Significado | App |
|---|---|---|
| 200 | candidatos de busca | filtrar e ranquear |
| 401/403 | chave/configuração inválida | sem retry |
| 429 + `X-Search-Error: quota_exceeded` | cota mensal própria | sem retry; aguardar renovação |
| 429 + `rate_limited` | rajada temporária | sem retry automático; `Retry-After: 60` |
| 432/433 upstream | limite de uso/plano Tavily | cota esgotada |
| 503 + `configuration` | secret/binding ausente (busca) ou `FACTCHECK_API_KEY` ausente (`/factcheck`) | sem retry; fonte desativada |
| 5xx | falha transitória ou indisponibilidade do orçamento | no máximo um retry, dentro do teto de três |

O corpo da Tavily é transmitido em streaming, sem log. `Cache-Control: no-store` impede cache das respostas do proxy.

## Testes

`npm test` usa SQLite real em memória, sem Cloudflare/Tavily/rede: concorrência no teto de 800, faixa autenticada de 200, rajadas, tentativas incertas, falha fechada, restrição de parâmetros, tamanho e paridade da allowlist. A rota `/wiki` é testada com fetch mockado: parâmetros MediaWiki (`exintro` presente) e `User-Agent` com contato, formato/limites/URLs canônicas, validação e faixa de avaliação, D1 intocado, rajada por minuto, desambiguação e erros/timeout como 5xx. A rota `/factcheck` também: normalização (vários `claimReview`, URL http/credenciada descartada, truncamento, `null`, datas), teto de 10, chave só no header e nenhum header do cliente repassado, validação/403/503 sem chamada externa, D1 intocado, rajada com janela própria, erros/timeout como 5xx e nada escrito no console. Tipos do binding podem ser gerados com `npx wrangler types`.

## Implantação concluída em 04/11/2026

- URL de produção preservada: `https://minotaurs-tavily-proxy.hen-lac-sil.workers.dev`.
- Versão `b5c751d7-1d30-4353-aeca-825fa65f5b30` em 100% do tráfego.
- D1 `minotaurs-search-budget`, ID `eca0d7e5-871b-46a9-b165-eb8d2d7e2b6a`; migração `0001_search_budget.sql` aplicada.
- Secrets `TAVILY_API_KEY` (preservada) e `EVALUATION_KEY` (adicionada). A própria chave do Worker confirmou plano Researcher/1.000 créditos e consumo pay-as-you-go zero.
- Contador de novembro inicializado com uma busca de produção pré-migração, por prudência. Após os testes ao vivo: produção 2, avaliação 1. Não diminuir esses valores para repetir testes.
- Buscas reais nas duas faixas: HTTP 200, `usage.credits=1`, `answer` ausente/nulo, `Cache-Control: no-store`, inclusive com parâmetros caros injetados pelo cliente. Onze testes locais aprovados.
- A credencial de avaliação foi salva somente em `~/Library/Application Support/Minotaur-s/credentials/evaluation-key`, modo 0600, fora do repositório. Não copiar para o app nem imprimir em logs.

O endpoint GET `/_admin/usage` requer `X-Evaluation-Key`. Ele usa a secret Tavily existente para consultar plano/uso agregado, sem retornar a chave, consultas ou resultados, e não reserva uma busca no D1. Sem credencial responde 404. Usar essa leitura para reconciliar o orçamento antes de novas implantações. O contador local continua conservador caso a API de uso do provedor ainda não reflita requisições recentes.

Os filtros legados `country=brazil` (general) e `time_range=year` (news) continuam aceitos; valores arbitrários são descartados. Nenhum plano pago foi habilitado durante a implantação.
