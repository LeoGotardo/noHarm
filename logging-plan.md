# Plano de logging e monitoramento do noHarm

> **Escopo (revisão de 2026-12-18): é um teste local, para aprender as
> ferramentas, e não sobe para produção.** Roda na máquina de desenvolvimento,
> sobre o stack de `backend/docker/compose.yaml` mais um overlay
> (`backend/docker/compose.observability.yaml`), com dados de teste, na branch
> `feat/logging`.
>
> **Decidido em 2026-12-18:** nginx num overlay local (§2.4); métricas só no
> Prometheus, sem anel em memória, sem `GET /admin/health` e sem seções novas no
> board; alertas só no Grafana, por e-mail a um Mailpit local; push de admin fora
> do teste.
>
> **Aceito em 2026-12-18 (§14):** a branch não é mergeada na `master`, porque
> tudo o que chega lá sobe no próximo deploy (a Fase 0, uv, já foi, no PR #83);
> as regras de privacidade das seções 3 a 6 valem no teste, com uma exceção
> aceita para a resolução do Prometheus (§5.1). O que muda para um dia ir para
> produção está na §15.

# 1. Objetivo

Aprender Prometheus, Alloy, Loki, Tempo e Grafana instrumentando o noHarm de
verdade, sem mudar o que a política de privacidade promete.

Ao final do teste deverá ser possível:

- Ler os logs JSON da API, dos jobs e do nginx no Grafana (Loki), filtrados por
  serviço e nível.
- Seguir uma requisição pelo `request_id`: linha do nginx, linhas da API, trace
  no Tempo e linha de `tb_14`.
- Acompanhar taxa, erros e latência (RED) por rota e por evento de websocket.
- Acompanhar a máquina, os containers, o Postgres e o Redis.
- Saber quando um job parou de completar.
- Receber por e-mail (Mailpit) cada alerta, forçado de propósito.
- Mostrar que nenhum log, label de métrica ou atributo de span identifica um
  usuário.

# 2. Ambiente e arquitetura

## 2.1. O ambiente do teste

| Fato | Consequência para este plano |
| --- | --- |
| O `compose.yaml` sobe `postgres`, `redis` e `app`. O `app` usa o `Dockerfile.dev`: só o uvicorn, publicado em `:8080`, **sem nginx**. | O nginx entra pelo overlay (§2.4), para a correlação nginx ↔ API existir. |
| O `compose.yaml` publica `8080:8080` em todas as interfaces. | As métricas nunca saem na `8080`. O `/metrics` fica numa porta própria, sem `ports:` (§5.1). |
| Em dev o uvicorn roda com `reload` (`run.py`). | Cada arquivo salvo reinicia o processo e zera os contadores. O `rate()` e o `increase()` do Prometheus já tratam esse reset. |
| Um único processo uvicorn (`run.py` não define `workers`). | O `prometheus_client` roda sem o modo multiprocesso. |
| `EXEC_MODE=dev` no container. | O modo strict da camada de privacidade só liga no pytest (§3.3), senão derruba requisições do servidor de dev e da suíte e2e. |
| Firebase Auth pelo emulador. Não há emulador de FCM. | `external_call_duration_seconds` do Firebase fica perto de zero, e push não sai (`failed` ou `no_device`). |
| Não há crontab, TLS, SSH nem backup na máquina de dev. | Os jobs rodam à mão. Alertas de certificado, de backup e de SSH ficam para a §15. |
| O `compose.yaml` não configura `logging`, então o json-file do Docker cresce sem rotação. | O overlay aplica ao `app` a mesma rotação de produção: 10 MB × 3. |
| O Redis local roda sem `maxmemory`. | O overlay sobe o Redis com os mesmos `appendonly yes`, `maxmemory 96mb` e `noeviction` do `compose.host.yaml`, para os alertas de Redis terem sentido. |
| Máquina de desenvolvimento, sem limite de RAM ou de disco a respeitar. | Nenhum `mem_limit` no teste. Os limites de produção estão na §15. |

## 2.2. Promessas da política de privacidade que o plano não pode quebrar

Os trechos são de `src/screens/legal/legalContent.js`.

- Linha 266: "Web server logs, including IP addresses: rotated by size, usually a
  few days."
- Linhas 236 a 241: os operadores são somente AWS, Firebase Authentication,
  FCM/Apple e Google Fonts.
- Linha 263: "Security event log: kept, but no longer linked to you once your
  account is erased."
- Linha 264: "Error logs: 90 days after the error was last seen."

Qualquer mudança nessas frases exige editar o `legalContent.js`, rodar
`npm run legal` e subir a versão no backend, **o que obriga todas as contas a
aceitarem de novo**. Por isso este plano:

- não adiciona operador que receba dados pessoais: a stack inteira roda na
  máquina, sem Grafana Cloud. O Sentry SaaS segue em aberto (§14);
- guarda dado pseudônimo (logs, spans) só nos limites da política: rotação
  por tamanho no json-file e 72 h no Loki e no Tempo. A exceção é o Prometheus
  (§5.1);
- nunca grava `user_id` em log, métrica ou span, porque nada disso pode ser
  "desvinculado" quando uma conta é apagada.

## 2.3. O que já existe e será reaproveitado

| Necessidade | Já existe | Onde |
| --- | --- | --- |
| Captura de exceções (o papel do Sentry) | `tb_14`: erros agrupados por fingerprint, `message` (`cl_14j`) e `traceback` **cifrados**, retenção de 90 dias após a última ocorrência (`purge-errors`), alerta por websocket a cada fingerprint novo | `domain/services/errorLogService.py`, `infrastructure/database/models/errorLogModel.py` |
| Logins SSH | `tb_15`, preenchida por um cron do host (só em produção) | `docker/collect-ssh-access.sh`, `jobs/ingestHostAccess.py` |
| Força bruta e varredura | Contagem de falhas por IP e por tipo no Redis, com TTL, mostrada no board | `security/suspiciousTraffic.py` |
| Auditoria de autenticação e administração | `AuditType` 1 a 22 (`LOGIN_SUCCESS`, `LOGIN_FAILURE`, `TOKEN_REVOKED`, `ADMIN_GRANTED`, `BOARD_READ`…) | `core/auditTypes.py` |
| Painel de saúde | `health` no overview do board (`purge_overdue`, `evidence_overdue`, `removed_content_overdue`). Este plano não o altera | `domain/services/adminService.py`, `src/screens/admin/AdminDashboard.jsx` |
| Alerta a administradores | `notifyAdmins` por websocket. Este plano não o altera | `websocket/emitter.py` |
| Rotação de logs | json-file 10 MB × 3, só em produção | `compose.host.yaml` (`x-logging`) |

## 2.4. Componentes

| Componente | Responsabilidade |
| --- | --- |
| Python `logging` + structlog (`ProcessorFormatter`) | Logs JSON da API e dos jobs |
| Camada de privacidade (`core/logging.py`) | Schema por evento, allowlist, redação, sem traceback no stdout |
| nginx (overlay) | Proxy local na frente do `app`, com `log_format` JSON, `request_id` e IP truncado |
| `prometheus_client` (`core/metrics.py`) | Catálogo da §5.2, servido em `/metrics` na porta interna `9464` |
| OpenTelemetry (só a instrumentação do FastAPI) | Traces das rotas, exceto as de recuperação (§6) |
| Prometheus | Coleta da API, dos exporters e do Pushgateway |
| node exporter, cAdvisor, postgres exporter, redis exporter | Métricas da máquina, dos containers, do Postgres e do Redis |
| blackbox exporter | Sonda HTTP do `/health` pelo nginx (Site Down) |
| Pushgateway | Recebe a métrica de sucesso dos jobs, que vivem pouco demais para o scrape |
| Alloy | Lê o stdout dos containers e envia ao Loki. Recebe os spans por OTLP, apaga os atributos proibidos e os envia ao Tempo |
| Loki | Logs, com retenção de 72 h |
| Tempo | Traces, com retenção de 72 h |
| Grafana (`127.0.0.1:3000`) | Painéis e regras de alerta provisionados por arquivo |
| Mailpit (`127.0.0.1:8025`) | Caixa de e-mail local que recebe os alertas |

Tudo fica em `backend/docker/compose.observability.yaml` e em
`backend/docker/observability/`. O app continua subindo e passando na suíte e2e
sem o overlay: sem ele, a porta de métricas não abre e o tracing não liga (§5.1,
§6).

**Fora do escopo:** anel de métricas em memória, `GET /admin/health`, seções
novas no `AdminDashboard.jsx`, push de admin, monitor externo, `auth_request` e
CloudWatch. **Sentry: pendente** (§14).

## 2.5. Fluxo de dados

- **Logs:** API e nginx escrevem no stdout → json-file (rotacionado pelo
  overlay) → Alloy → Loki → Grafana. Também dá para ler direto com
  `docker compose logs` + `jq` (§7). Os jobs, rodados à mão, escrevem no
  terminal (§4.6).
- **Exceções:** os handlers gravam em `tb_14` (cifrado). O log leva só o tipo da
  exceção e o `fingerprint`, que liga as duas coisas.
- **Métricas:** `/metrics` da API (`:9464`), exporters e Pushgateway →
  Prometheus → Grafana.
- **Traces:** SDK do OpenTelemetry na API → OTLP → Alloy (apaga atributos) →
  Tempo → Grafana. O `trace_id` na linha de log liga o Loki ao Tempo.
- **Alertas:** regras do Grafana → SMTP → Mailpit.

# 3. Política de logging e privacidade

## 3.1. Formato

Todo log da API e dos jobs é uma linha JSON. Campos base:

| Campo | Descrição |
| --- | --- |
| `timestamp` | ISO 8601 em UTC |
| `level` | `debug`, `info`, `warning`, `error` ou `critical` |
| `event` | Nome do evento, do catálogo da seção 4 |
| `service` | `api`, `job` ou `nginx` |
| `environment` | `config.EXEC_MODE` |
| `request_id` | Requisições HTTP |
| `trace_id` | Requisições HTTP com span ativo (32 hex), para o Grafana abrir o trace no Tempo |
| `connection_id` | Eventos de Socket.IO (o `sid`) |
| `job`, `job_run_id` | Execuções de jobs CLI |

Cada evento declara os seus campos extras no catálogo
(`core/logEvents.py`). Um campo novo entra por PR nesse arquivo, e esse PR é a
"aprovação na política de logging".

```json
{
  "timestamp": "2026-12-14T15:30:00Z",
  "level": "error",
  "event": "UNHANDLED_EXCEPTION",
  "service": "api",
  "environment": "dev",
  "request_id": "5f0c1e9a3b7d4c2e8a6f1b0d9e3c7a25",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "method": "POST",
  "route": "/streaks/checkin",
  "status_code": 500,
  "exception_type": "OperationalError",
  "fingerprint": "9a1c…"
}
```

O `trace_id` tem a mesma classe do `request_id`: identifica uma requisição, não
uma pessoa, e fica só nas linhas e nos spans com retenção de 72 h. O `span_id`
não entra, porque o Grafana liga log e trace só pelo `trace_id`.

## 3.2. O que nunca é registrado

Bloqueado pela camada de privacidade (3.3) e verificado por testes (Fase 1):

- Senhas, tokens JWT, Firebase ID tokens, refresh tokens, cookies e o header
  `Authorization`.
- E-mails, nomes de usuário, **`user_id`** e qualquer outro identificador de conta.
- IP completo. O nginx registra só a rede (/24 em IPv4, /48 em IPv6). O IP
  completo existe apenas nos contadores do Redis, com TTL, e em `tb_15`.
- Caminho com parâmetros e query string. Registra-se o **template** da rota
  (`/users/{userId}`), nunca o caminho real (`/users/3f2a…`), que carrega o id de
  outra pessoa.
- Corpos de requisição e de resposta, mensagens, conteúdo de check-in,
  informações de recuperação, posts e comentários.
- Parâmetros e texto de SQL. O psycopg2 interpola os parâmetros no cliente, então
  qualquer statement logado carrega valores.
- Tracebacks no stdout, que só vão para `tb_14`, cifrados.
- Pacotes do Socket.IO: `logger=False` e `engineio_logger=False` em
  `websocket/socketManager.py:68-69` continuam assim, e um teste garante isso.
- Objetos do FastAPI, modelos ORM e objetos de requisição.
- Metadado por item de mensagem, post ou comentário (tamanho, horário,
  destinatário), mesmo sem o conteúdo (§3.6).
- Eventos individuais de dados de recuperação, mesmo sem `user_id` (§4.1 e §3.6).

As mesmas proibições valem para labels de métrica (§5.1), labels do Loki (§3.4)
e atributos de span (§6).

## 3.3. Camada de privacidade

Arquivo novo: `backend/src/core/logging.py`. Uma única função,
`configureLogging(service, job=None, level=INFO)`, **substitui as sete chamadas
de `logging.basicConfig`**:

- `src/main.py:48`;
- `src/jobs/purgeAccounts.py`, `purgeEvidence.py`, `purgeErrors.py`,
  `purgeRemovedContent.py`, `rotateEncryptionKey.py` e `ingestHostAccess.py`.

Se alguma ficar de fora, aquele processo escreve sem filtro nenhum.

Ela instala um único handler no logger raiz, com
`structlog.stdlib.ProcessorFormatter`. Assim **todo** registro passa pela mesma
cadeia: os eventos do structlog e também os 22 `logging.getLogger` existentes e as
bibliotecas de terceiros.

Cadeia de processadores:

1. **Contexto:** só `request_id`, `connection_id` e `job_run_id` são copiados
   do contexto do structlog (não o `merge_contextvars` inteiro, que levaria
   qualquer outra variável vinculada a um evento do catálogo depois da
   allowlist), `trace_id` do span ativo, timestamp, nível, `service` e
   `environment`.
2. **Eventos do catálogo** (structlog):
   - um evento desconhecido vira `LOG_SCHEMA_VIOLATION` com o nome tentado;
   - campos fora da allowlist do evento são descartados, e a linha leva
     `dropped_fields` com os **nomes** descartados;
   - tipos são validados (int, float, bool, enum ou string curta).
3. **Registros do logging padrão** (código legado e terceiros): viram `LIB_LOG`,
   com `logger` e `message`. A mensagem passa por redação e é truncada em 300
   caracteres. A redação troca por `[redacted]` e-mails, padrões de JWT
   (`eyJ…\.…\.…`), `Bearer …`, sequências hex ou base64 de 32+ caracteres, UUIDs
   IPs e uids do Firebase (20+ letras e dígitos, com os dois).
4. **Exceções:** o `exc_info` é substituído por `exception_type` + `fingerprint`,
   calculado por `core.logging.fingerprint`, que o `ErrorLogService` passou a
   usar. O traceback nunca é renderizado
   no stdout.
5. **Limites:** strings com até 200 caracteres e sem caracteres de controle (o
   `JSONRenderer` já escapa as quebras de linha).
6. **Serialização:** `JSONRenderer`.

Antes do passo 2, um filtro descarta as linhas abaixo de `error` quando o
contextvar das rotas de recuperação está ligado (§4.1).

Modos de falha:

- **Testes (`core.logging.STRICT = True`, no `conftest.py`):** violação de schema
  levanta exceção, para quebrar o teste de quem introduziu o campo.
- **Qualquer servidor rodando, dev incluído:** descarta o campo, emite
  `LOG_SCHEMA_VIOLATION` e segue. Um log nunca derruba uma requisição.

Níveis das bibliotecas:

- `uvicorn.access` desligado (`access_log=False` em `run.py`). A linha por
  requisição vem do nginx e do middleware.
- `log_config=None` no `uvicorn.run`. Sem isso o uvicorn instala os próprios
  handlers e `uvicorn.error` escapa da cadeia.
- `sqlalchemy.engine`, `firebase_admin`, `urllib3`, `httpx`, `httpcore` e
  `opentelemetry` em `WARNING` (o `httpx` registra cada URL que chama, query
  incluída).
- `uvicorn`, `uvicorn.error`, `engineio.server` e `socketio.server` perdem os
  handlers próprios e passam pela cadeia; os dois do Socket.IO em `ERROR`.

**A allowlist por evento é a proteção principal, e a redação por regex é uma
camada complementar.** As duas valem juntas para o código legado até ele migrar
para eventos do catálogo.

## 3.4. Correlação

| Identificador | Origem | Uso |
| --- | --- | --- |
| `request_id` | `$request_id` do nginx (32 hex) | Liga a linha do nginx, as linhas da API e a resposta |
| `trace_id` | Span do OpenTelemetry | Liga as linhas da API ao trace no Tempo |
| `connection_id` | `sid` do Socket.IO | Liga os eventos de uma conexão websocket |
| `job_run_id` | `uuid4().hex` na partida do job | Liga as linhas de uma execução de job |
| `fingerprint` | `ErrorLogService.fingerprint` | Liga uma linha de log à linha de `tb_14` |

Implementação do `request_id`:

- **nginx:** `proxy_set_header X-Request-ID $request_id;` em
  `docker/proxy_headers.conf`. O nginx **sempre sobrescreve** o valor, então o
  cliente não injeta um id seu.
- **Middleware ASGI** em `src/core/requestContext.py`:
  - lê o header e aceita só `^[0-9a-f]{32}$`; fora disso (acesso direto à
    `:8080`, suíte e2e, testes) gera um `uuid4().hex`;
  - grava em `request.state.requestId` e o vincula no structlog com
    `bound_contextvars`;
  - devolve `X-Request-ID` na resposta.
- **Ordem:** o middleware é registrado **por último** em `main.py`, depois do
  CORS, para ser o mais externo e envolver rate limit e suspicious traffic.
- **Handlers de exceção:** `_recordError` e os handlers leem o id de
  `request.state`, não do contextvar. O handler de `Exception` roda no
  `ServerErrorMiddleware`, fora dos middlewares do usuário, então também precisa
  pôr o `X-Request-ID` na resposta 500 por conta própria.
- **Opcional:** para o app nativo (cross-origin) ler o header, incluir
  `expose_headers=["X-Request-ID"]` no `CORSMiddleware` (§14, aberta 2).

Nenhum identificador vira label de métrica nem label do Loki. As métricas
agregam só pelas dimensões de conjunto fechado da §5.1. O Loki recebe só os
labels `compose_service` (o nome do serviço no compose) e `level`. O nome não é
`service` porque esse já é um campo da linha, e o `| json` o renomearia. O resto
se consulta dentro da linha, com `| json`.

## 3.5. Retenção no teste

| Onde | O quê | Retenção |
| --- | --- | --- |
| json-file do `app` e do nginx | Linhas JSON (IP truncado, sem `user_id`) | Rotação 10 MB × 3, aplicada pelo overlay |
| Loki | As mesmas linhas | 72 h (retenção do compactor ligada) |
| Tempo | Spans sem atributos proibidos (§6) | 72 h (`block_retention`) |
| Prometheus | Séries agregadas da §5.2 | 15 dias (padrão). Ver a exceção da §5.1 |
| Pushgateway | Último sucesso de cada job | Até o próximo push ou restart |
| Mailpit | E-mails de alerta (nome da regra, template de rota, contagens) | Até apagar |
| `tb_14`, `tb_15`, auditoria, Redis `nh:sus:*` | Como hoje | Como hoje |

O reset dos contadores a cada reload ou restart do `app` não perde nada: o
Prometheus já gravou o que foi coletado até ali.

## 3.6. Anônimo × pseudônimo

Tirar o `user_id` de uma linha não a torna anônima. Pela LGPD (art. 12), um dado
só deixa de ser pessoal quando não pode ser reidentificado "utilizando
exclusivamente meios próprios" nem com "esforços razoáveis". Aqui, o meio
próprio é o banco do sistema. O que sobra depois de tirar o id quase sempre é
**pseudônimo**, ou seja, ainda dado pessoal.

Teste para cada linha, métrica ou span: **ele cruza com uma coluna do banco por
horário, id, hash de id ou IP?** Se cruza, é pseudônimo.

| Exemplo | Classe | Por quê |
| --- | --- | --- |
| `POST /streaks/checkin 200` às 14:03:22, sem id | pseudônimo, **dado de saúde** | O `last_checkin` no banco bate com o segundo |
| Tamanho de uma mensagem, com horário | pseudônimo | O `created_at` bate, e o texto cifrado já revela o tamanho |
| Hash ou HMAC do `user_id` | pseudônimo | O sistema tem todos os ids e refaz o hash |
| IP /24 + horário + `request_id` | pseudônimo | Liga à linha do nginx e ao IP completo no Redis |
| Um span com horário e rota | pseudônimo | É uma linha de log com outro formato |
| "1 mensagem às 03:14" | pseudônimo | Com volume baixo, o 1 cruza com o banco |
| Contagem por rota por minuto, com volume | anônimo | Nada aponta para uma pessoa |
| Tipo de exceção + `fingerprint` + rota | anônimo | O `fingerprint` identifica um bug, não uma pessoa |

Regras:

1. **O pseudônimo fica no json-file** (rotação por tamanho) **e no Loki e no
   Tempo** (72 h), e não sai da máquina. A exceção é o Prometheus (§5.1).
2. **Só agregados e linhas sem vínculo** podem ficar mais tempo ou sair da
   máquina.
3. **Um agregado guardado fora da memória** usa janela de no mínimo 1 hora, e
   valores abaixo de 5 aparecem como `<5`. O Prometheus do teste não cumpre esta
   regra (§5.1).
4. **Metadado por item** de mensagem, post ou comentário (tamanho, horário,
   destinatário) não é registrado. O que interessa vira distribuição agregada
   (§5.2).
5. **Eventos individuais de dados de recuperação** não são registrados, nem sem
   id, nem como span (§4.1, §6). A retirada do consentimento apaga todas as
   sequências na hora e sem volta; uma cópia dos horários no log sobreviveria a
   isso.

# 4. O que a aplicação registra

Catálogo em `backend/src/core/logEvents.py`. Os campos listados se somam aos
campos base de 3.1.

## 4.1. Aplicação e HTTP

| Evento | Nível | Campos | Notas |
| --- | --- | --- | --- |
| `APP_STARTED` | info | `version` | |
| `APP_SHUTDOWN` | info | — | |
| `REQUEST_COMPLETED` | info | `method`, `route`, `status_code`, `duration_ms` | `route` é o template. Sem rota correspondente, vale `unmatched`. `/health` e `/ws/` não são registrados |
| `UNHANDLED_EXCEPTION` | error | `method`, `route`, `status_code`, `exception_type`, `fingerprint` | O traceback vai para `tb_14` |

**Exceção: rotas de dados de recuperação.** Enquanto uma requisição a uma destas
rotas está em andamento, só saem linhas de nível `error` ou acima:

- `POST /streaks/start`, `POST /streaks/end`, `POST /streaks/checkin`;
- `POST /users/me/consents` e `DELETE /users/me/consents/health`.

Suprimir só o `REQUEST_COMPLETED` não basta:

- `SLOW_QUERY` e `RATE_LIMIT_EXCEEDED` têm o campo `route`. O check-in é
  limitado a 10 por minuto, então um 429 ali seria uma tentativa de check-in
  registrada.
- Um `LIB_LOG` de biblioteca emitido dentro da requisição também carrega horário
  e `request_id`.

Como funciona:

- O middleware compara `(method, scope["path"])` com a lista **antes** do
  `call_next`. Os cinco caminhos são fixos, e o `/api` já chega tirado (pelo
  nginx ou pelo proxy do Vite), então a comparação é exata. `scope["route"]` não
  serve aqui, porque só existe depois do roteamento.
- Se casar, o middleware liga um contextvar, e a cadeia da §3.3 descarta toda
  linha abaixo de `error` enquanto ele estiver ligado.
- As métricas (`http_requests_total`, `rate_limit_exceeded_total`,
  `db_slow_queries_total`) continuam contando essas requisições, então nada
  operacional se perde. O custo de privacidade disso está na §5.1.

Os erros continuam saindo: `UNHANDLED_EXCEPTION`, e `REQUEST_COMPLETED` com
status 5xx, emitido em nível `error`. A política já cobre erro de servidor ligado
à conta (linha 190). A linha do nginx dessas requisições sai com área `api`, sem
caminho, então não revela de que rota se trata. O motivo está na §3.6, regra 5.

## 4.2. Autenticação e segurança

A tabela de auditoria continua sendo o **registro**, com o vínculo à conta. O
stdout recebe só o que serve para operar, sem identificar ninguém.

| Evento | Campos | Relação com o que existe |
| --- | --- | --- |
| `AUDIT_RECORDED` | `audit_type`, `outcome` | Um único hook em `AuditLogsRepository.create`, por onde passam as escritas de auditoria dos 11 services. Só para os tipos listados abaixo |
| `LOGIN_REFUSED` | `reason` (`ACCOUNT_SUSPENDED`, `ACCOUNT_BANNED`, `ACCOUNT_PENDING_DELETION`, `UNDERAGE`, `TOKEN_INVALID`…) | Detalha o `LOGIN_FAILURE` (tipo 2) sem a conta |
| `RATE_LIMIT_EXCEEDED` | `route`, `limit` | |

Tipos que emitem `AUDIT_RECORDED`: 1, 2, 5, 6, 9, 10, 11, 12, 16, 17, 18, 19 e 20
(autenticação, sanções, moderação e administração).

Ficam só na tabela, sem linha no stdout:

- 7 `STREAK_RESET` (uma recaída), 8 `BADGE_GRANTED` (um marco da sequência),
  13 e 14 (consentimento de dado de saúde);
- 15 `DATA_EXPORT`;
- 21 e 22 (bloqueios entre usuários).

Com horário, `request_id` e a rede /24 da linha do nginx, esses tipos seriam
metadado de comportamento de saúde ou de relações pessoais, pelo mesmo motivo da
seção 4.7. O `outcome` de `LOGIN_REFUSED` sai dos motivos que o `authService` já
distingue ao gravar `LOGIN_FAILURE`.

Token de acesso expirado **não** é evento: acontece a cada 15 minutos em todo
cliente, por design. Aparece só como status 401 nas métricas.

## 4.3. Banco de dados

| Evento | Campos | Notas |
| --- | --- | --- |
| `DB_ERROR` | `exception_type`, `sqlstate`, `fingerprint` | O `sqlstate` identifica deadlock (`40P01`), timeout (`57014`) e violação de unicidade (`23505`) sem texto |
| `DB_POOL_EXHAUSTED` | `pool_size`, `checked_out` | `TimeoutError` do `QueuePool` |
| `SLOW_QUERY` | `duration_ms`, `route`, `statement_hash` | Timer nos eventos `before_cursor_execute` e `after_cursor_execute` do SQLAlchemy. Hash do template, **nunca** o texto nem os parâmetros |

As migrações rodam na partida do container, pelo Alembic, que já escreve no
stdout. `REPLICATION_LAG` sai porque não há réplicas.

## 4.4. WebSocket

| Evento | Campos |
| --- | --- |
| `WS_CONNECTED` | `connection_id` |
| `WS_REFUSED` | `reason` (`invalid_token`, `account_unavailable`, `too_many_connections`…) |
| `WS_DISCONNECTED` | `connection_id`, `duration_s` |
| `WS_SESSION_REPLACED` | `connection_id` |
| `WS_HANDLER_ERROR` | `connection_id`, `socket_event`, `exception_type`, `fingerprint` |

- `socket_event` é o nome do evento Socket.IO, de uma lista fechada, nunca o payload.
- Exceções de handlers de websocket também vão para `tb_14` (`kind="ws"`,
  `method="WS"`, `path` igual ao nome do evento). Hoje `socketManager.py:57`
  só loga. O padrão já existe: `_reportDegradedLimiter`, em `main.py`, grava
  com `kind="startup"` e `method="BOOT"`.

## 4.5. Serviços externos

| Evento | Campos |
| --- | --- |
| `EXTERNAL_CALL_FAILED` | `service` (`firebase_auth`, `fcm`), `error_code`, `duration_ms` |
| `EXTERNAL_TIMEOUT` | `service`, `duration_ms` |

## 4.6. Jobs

| Evento | Campos |
| --- | --- |
| `JOB_STARTED` | `job` |
| `JOB_COMPLETED` | `job`, `duration_ms` e contagens permitidas por job (`purged`, `skipped`, `failed`, `recorded`…) |
| `JOB_FAILED` | `job`, `exception_type`, `fingerprint`. A exceção vai para `tb_14` com `kind="job"` |

No teste, os jobs rodam à mão, do mesmo jeito que o `entrypoint.sh` de produção
os chama: `docker compose exec app sh -c "cd /app/src && python -m
jobs.purgeAccounts"`. Valem os quatro purges; o `rotateEncryptionKey` fica fora
do exercício. A saída de um `exec` vai para o terminal, não para o log do
container, então essas linhas não chegam ao Loki. O sucesso chega pelo
Pushgateway: ao completar, cada job o empurra para lá (§5.2, Jobs).

## 4.7. Eventos de negócio

Não há eventos próprios de negócio.

- Um `CHECKIN_CREATED` com horário é um metadado de comportamento de saúde sem
  valor operacional.
- A falha de um check-in já aparece como `REQUEST_COMPLETED` com status 5xx na
  rota `/streaks/checkin`, mais `UNHANDLED_EXCEPTION`.
- Exclusões de conta aparecem nas contagens do `purge-accounts`.

# 5. Métricas

## 5.1. Regras

- **Onde vivem:** `prometheus_client`, no processo uvicorn (`core/metrics.py`).
  O `/metrics` sai por `start_http_server` numa porta própria
  (`METRICS_PORT=9464`), aberta só quando a variável existe, e o overlay a
  define. Nunca como rota do FastAPI: em produção o nginx repassa `/api/*`
  inteiro, e a rota ficaria pública. A porta nunca entra em `ports:`, então não
  fica publicada em `localhost` nem na rede local. (No Linux, o próprio host
  ainda alcança o IP do container na bridge; isso não muda nada, porque quem
  está no host já tem o Docker.)
- **Um processo só:** sem modo multiprocesso. O reload do dev zera os
  contadores, e as consultas usam `rate()` e `increase()`, que tratam o reset.
- **Nomes no padrão do Prometheus:** `_total` para contador, `_seconds` e
  `_bytes` nas unidades.
- **Tipos:** `Counter`, `Histogram` com buckets fixos (o p50, o p95 e o p99 saem
  de `histogram_quantile`) e `Gauge`.
- **Dimensões permitidas:** só as listadas em cada métrica, todas de conjunto
  fechado (método, template de rota, status, códigos e nomes definidos no
  código).
  - `core/metrics.py` declara o catálogo do mesmo jeito que `core/logEvents.py`
    declara os eventos. O `labelnames` de cada métrica é a allowlist, e o
    `prometheus_client` já recusa label fora dele.
  - O valor de `route` é sempre `scope["route"].path` ou `unmatched`, nunca o
    caminho real.
- **Nunca como label:** `user_id` ou um hash dele, IP, `request_id`, `trace_id`,
  `connection_id`, `chat_id`, `post_id`, token de push, caminho real.
- **Nada no Redis por requisição.** `suspiciousTraffic.py` já rejeita isso por
  escrito. O Redis tem 96 MB com `noeviction`: cheio, recusa as escritas da
  blacklist de JWT e o logout para de funcionar.
- **Medidores de infraestrutura vêm dos exporters**, nunca de código na API. O
  que um exporter não trouxer pronto vira query customizada do próprio exporter.
- **Exceção aceita no teste:** o Prometheus grava cada série em disco na
  resolução do scrape (15 s) por 15 dias. É exatamente o "agregado guardado fora
  da memória" da regra 3 da §3.6, sem a janela de 1 hora e sem o `<5`. Com pouco
  volume, um incremento de `http_requests_total{route="/streaks/checkin"}` num
  intervalo de 15 s é o horário de um check-in. Aceito porque os dados são de
  teste. **Em produção, isto é bloqueio (§15).**

## 5.2. Catálogo

Cada métrica diz a pergunta que responde. Métrica sem pergunta não entra.

### HTTP

Fonte: o middleware de `core/requestContext.py`.

| Métrica | Tipo | Dimensões | Pergunta |
| --- | --- | --- | --- |
| `http_requests_total` | Counter | `method`, `route`, `status_code` | Quanto tráfego, e quanto dele falha, por rota? |
| `http_request_duration_seconds` | Histogram: 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5 | `method`, `route` | Qual rota está lenta (p50/p95/p99)? |
| `http_requests_in_flight` | Gauge | — | Há requisições presas? |

- `route` é `scope["route"].path` depois do roteamento, ou `unmatched` quando
  nenhuma rota casa.
- Confirmar em teste que o FastAPI preenche `scope["route"]` no escopo que o
  middleware vê.
- `/health` e `/ws/` não são contados.

### Autenticação e segurança

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `auth_logins_total` | Counter | `outcome`: `success`, `locked_out` e os motivos de `LOGIN_REFUSED` | `authService.py` | O login quebrou? O lockout está disparando? |
| `auth_refresh_total` | Counter | `outcome`: `success`, `invalid`, `revoked` | rota de refresh | O refresh silencioso está falhando? Sem ele, todo cliente cai em 15 min |
| `auth_token_rejected_total` | Counter | `reason`: `expired`, `invalid`, `revoked` | dependência de autenticação | Tokens revogados estão sendo reapresentados? (`expired` é rotina) |
| `rate_limit_exceeded_total` | Counter | `limit`: `ip`, `login` e os `kind` das quotas | `security/rateLimiter.py` | O limite está apertado demais, ou há abuso? |
| `suspicious_flags_total` | Counter | `kind`: os tipos de `classify()` | `security/suspiciousTraffic.py` | Quanto de varredura está chegando? (sem IP) |

### WebSocket

O Socket.IO é montado dentro do FastAPI (`app.mount("/ws", socketApp)`), então o
polling HTTP dele passa pelo middleware. O middleware ignora `/ws/`: nem linha,
nem métrica HTTP. Estes contadores fazem o papel do RED para ele.

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `ws_connections_active` | Gauge | — | `connect`/`disconnect` em `socketManager.py` | Quantas conexões estão abertas agora? |
| `ws_connects_total` | Counter | `outcome`: `accepted`, `invalid_token`, `account_unavailable`, `too_many_connections`, `other` | `connect` | O handshake está recusando? Muito `invalid_token` indica refresh quebrado |
| `ws_disconnects_total` | Counter | `reason`: os motivos que o python-socketio passa ao `disconnect` (`client_disconnect`, `server_disconnect`, `ping_timeout`, `transport_close`, `transport_error`; confirmar os nomes na versão fixada no `pyproject.toml`) e `session_replaced` | `disconnect` | Há quedas em massa? |
| `ws_connection_duration_seconds` | Histogram: 10, 60, 300, 1800, 7200 | — | `disconnect` | As conexões caem cedo demais? |
| `ws_events_total` | Counter | `socket_event`: `join_chat`, `leave_chat`, `send_message`, `mark_read`, `typing`, `get_online_status` | `websocket/handlers/` | Quanto volume por evento? |
| `ws_event_duration_seconds` | Histogram: os buckets do HTTP | `socket_event` | `websocket/handlers/` | Qual handler está lento? |
| `ws_handler_errors_total` | Counter | `socket_event` | `websocket/handlers/` | Qual handler está falhando? |
| `ws_emit_failures_total` | Counter | — | `websocket/emitter.py` | Quantas emissões falham? Hoje só deixam um `logger.exception` |

### Mensagens e push

Só agregados, nunca uma medida por mensagem (§3.6, regra 4).

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `messages_sent_total` | Counter | `transport`: `rest`, `socket` | `messageService.py` | As mensagens estão saindo? |
| `messages_rejected_total` | Counter | `reason`: os códigos que o backend já devolve ao recusar (`MESSAGE_TOO_LONG`, `EMPTY_MESSAGE`, `CHAT_CLOSED`, `FORBIDDEN`, `NOT_FOUND`, `INVALID_DATA`, `OFFICIAL_CHAT_READONLY`) e o `RATE_LIMITED` do socket | `messageService.py`, `chatService.py`, `websocket/rateLimiter.py` | Por que as mensagens são recusadas? |
| `message_length_chars` | Histogram: 100, 500, 1000, 2000 | — | `messageService.py`, com `len()` (a mesma contagem do limite) | O limite de 2000 caracteres está adequado? |
| `message_send_duration_seconds` | Histogram: os buckets do HTTP | `transport` | `messageService.py` | Gravar e emitir está lento? |
| `push_sends_total` | Counter | `category`: `messages`, `friends`, `community`; `outcome`: `sent`, `failed`, `no_device` | `infrastructure/external/fcmService.py` | Os pushes estão saindo? (no teste, sem FCM, `sent` não aparece) |
| `push_invalid_tokens_total` | Counter | — | `fcmService.py` (`failure_count`) | Há tokens mortos se acumulando? |

Posts e comentários não têm métrica própria: o RED da rota já mostra se
funcionam. Contar posts por audiência seria métrica de uso (§5.4).

### Banco de dados

Da aplicação:

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `db_query_duration_seconds` | Histogram: 0.001, 0.005, 0.02, 0.1, 0.5, 2 | — | eventos `before_cursor_execute`/`after_cursor_execute` do SQLAlchemy | O banco está lento em geral? |
| `db_slow_queries_total` | Counter | `route` | os mesmos eventos, acima de 500 ms | Em que rota estão as queries lentas? |
| `db_errors_total` | Counter | `sqlstate` | handlers de exceção | Há deadlock (`40P01`), timeout (`57014`) ou violação de unicidade (`23505`)? |
| `db_pool_checked_out`, `db_pool_size`, `db_pool_overflow` | Gauge (`set_function` lendo `engine.pool`) | — | `engine.pool` | O pool está perto do limite? |
| `db_pool_timeouts_total` | Counter | — | `TimeoutError` do `QueuePool` | O pool esgotou? |

Do postgres exporter, que no teste conecta com o usuário do `compose.yaml`:
conexões (`numbackends`) contra `max_connections`, commits e rollbacks,
deadlocks, cache hit (`blks_hit` / (`blks_hit` + `blks_read`)), `temp_bytes`,
tamanho do banco e a transação aberta mais antiga. Confirmar no `/metrics` do
exporter quais vêm prontas. Locks não concedidos, se não vierem, entram como
query customizada.

### Redis

Da aplicação:

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `redis_errors_total` | Counter | `component`: `ip_limit`, `login_limit`, `quota`, `presence`, `blacklist`, `suspicious`, `cache` | os pontos que hoje fazem `logger.exception` ao falar com o Redis | Algum componente perdeu o Redis? Erro em **`blacklist`** quer dizer logout que não revoga |

Do redis exporter: memória usada contra `maxmemory`, status da última escrita do
AOF, clientes conectados, conexões rejeitadas e chaves despejadas. Com
`noeviction`, as despejadas precisam ficar em 0. Confirmar os nomes no
`/metrics` do exporter.

### Máquina e containers

| Medida | Fonte | Pergunta |
| --- | --- | --- |
| Load 1/5/15 e número de CPUs | node exporter | A CPU está saturada? |
| `MemAvailable`, swap total e livre | node exporter (`meminfo`) | Quanta memória sobra? |
| Swap-in por segundo | node exporter, `rate()` de `node_vmstat_pswpin` | A máquina está trocando memória com o disco agora? É o sinal real de falta de RAM |
| Disco livre, total e inodes livres | node exporter (`filesystem`) | Quanto falta para o disco encher? |
| CPU e memória por container | cAdvisor | Que container está pesando? |
| Reinícios de container | cAdvisor, `changes()` de `container_start_time_seconds` | Algum container está reiniciando? |

O cAdvisor não expõe o estado de health do Docker. A saúde da porta de entrada
vem do blackbox exporter (Site Down, §10).

### Aplicação e erros

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `errors_total` | Counter | `kind`: `unhandled`, `domain`, `http`, `startup` (os que `main.py` já usa), `ws`, `job`; `exception_type` | `_recordError` / `ErrorLogService.capture` | Quantos erros estão acontecendo agora? (`tb_14` guarda o histórico) |
| `app_info` | Gauge (sempre 1) | `version` | o próprio processo | Que versão está rodando? |
| `process_start_time_seconds` | Gauge | — | coletor padrão do `prometheus_client` | Houve restart ou reload? Explica contadores zerados |
| `rate_limiter_degraded` | Gauge (0/1) | — | `limiter.degradedReason` | Os limites estão contando em memória? |

### Serviços externos

| Métrica | Tipo | Dimensões | Fonte | Pergunta |
| --- | --- | --- | --- | --- |
| `external_call_duration_seconds` | Histogram: os buckets do HTTP | `service`: `firebase_auth`, `fcm` | chamadas ao Firebase Admin SDK | A dependência está lenta? |
| `external_call_failures_total` | Counter | `service`, `error_code` (códigos do SDK) | as mesmas chamadas | A dependência está fora do ar? |

Com o emulador, o `verify_id_token` não sai da máquina, então a latência do
Firebase no teste não diz nada sobre produção.

### Jobs

Um job vive segundos, menos que o intervalo do scrape. Por isso empurra as
métricas ao Pushgateway ao terminar (`push_to_gateway`, endereço em
`PUSHGATEWAY_URL`, que só o overlay define), e o Prometheus coleta o Pushgateway
com `honor_labels: true`.

| Métrica | Tipo | Dimensões | Pergunta |
| --- | --- | --- | --- |
| `job_last_success_timestamp_seconds` | Gauge | `job` | Quando o job completou pela última vez? |
| `job_duration_seconds` | Gauge | `job` | Quanto a última execução levou? |

As contagens por job (`purged`, `skipped`…) ficam na linha `JOB_COMPLETED`.

## 5.3. O que não é coletado

- Qualquer dimensão por pessoa (§5.1).
- **Métricas de uso por funcionalidade:** posts por audiência, check-ins por dia,
  amizades, badges, sessões, usuários ativos, retenção. Isso é analytics, que a
  política exclui (linha 194). Se uma funcionalidade funciona, o RED da rota
  mostra.
- Distribuições por pessoa: mensagens por usuário, tempo de conexão por usuário.
- Medidas sobre conteúdo além do tamanho agregado das mensagens: palavras,
  idioma, emoji, sentimento.
- User agent, modelo, sistema operacional, versão do app. Se um dia for preciso
  separar erros por plataforma, só a classe `android`/`ios`/`web`.
- Geolocalização.
- `pg_stat_statements`: custa memória compartilhada, e `db_slow_queries_total`
  com `SLOW_QUERY` cobre o caso.

## 5.4. nginx

Sem exporter. A linha JSON por requisição (§9) já tem status, tempo de upstream
e área. O `error_log` local fica em `crit`, não em `warn` como em produção: uma
linha de erro cita a linha da requisição inteira, e o token do socket vai na
query (`/ws/socket.io/?token=…`). Uma falha de upstream aparece como 502, com
`upstream_status`, na linha de acesso. O `stub_status`
só entra se fizer falta.

# 6. Traces

- **Só a instrumentação do FastAPI** (`opentelemetry-instrumentation-fastapi`),
  ligada só quando `OTEL_EXPORTER_OTLP_ENDPOINT` existe, e o overlay a define.
  Sem o overlay, o tracing nem liga.
- **Sem instrumentação de SQLAlchemy, psycopg2, Redis ou HTTP de saída:** o
  `db.statement` é texto de SQL (§3.2), e as chaves do Redis carregam ids.
- **Rotas fora do trace:** `/health`, `/ws/` (o Socket.IO é montado dentro do
  FastAPI, e cada polling viraria um span) e as rotas de recuperação da §4.1,
  por `excluded_urls`. Confirmar em teste que nenhum span delas chega ao Tempo.
- **Atributos apagados no Alloy** (por lista do que fica,
  `otelcol.processor.transform`; ver a Fase 3), antes do Tempo: o caminho real e a query (`url.path`, `url.full`, `url.query`,
  `http.target`, `http.url`), o cliente (`client.address`, `net.peer.ip`,
  `http.client_ip`) e o `user_agent.original`. Ficam `http.route` (o template),
  o método e o status. Os nomes mudam entre versões das convenções semânticas,
  então a Fase 6 confere no Tempo o que sobrou.
- **Eventos de exceção apagados no Alloy.** O `ServerErrorMiddleware` do
  Starlette responde o 500 e relança a exceção. A instrumentação ASGI, que fica
  por fora, grava então no span um evento `exception` com `exception.message` e
  `exception.stacktrace`, e mensagens do psycopg2 trazem valores
  (`Key (...)=(...)`). O processador de atributos não toca eventos, então um
  `otelcol.processor.filter` apaga esses eventos antes do Tempo. Sem isso o
  traceback, que só pode existir cifrado em `tb_14` (§3.2), chegaria ao Tempo em
  claro. Confirmar o relançamento na versão fixada do Starlette.
- O `trace_id` entra na linha de log (§3.1). Um *derived field* no datasource do
  Loki abre o trace no Tempo.

# 7. Acesso

- **Grafana:** `http://127.0.0.1:3000`, com dashboards, Explore (Loki, Tempo,
  Prometheus) e alertas.
- **Mailpit:** `http://127.0.0.1:8025`, onde chegam os e-mails de alerta.
- **Logs brutos**, sem o Grafana:

  ```bash
  docker compose -f compose.yaml -f compose.observability.yaml logs --no-log-prefix --since 2h app \
    | jq -cR 'fromjson? | select(.request_id == "<id>")'
  ```

  O `fromjson?` ignora as linhas que não são JSON. No Grafana, o equivalente é
  `{compose_service="app"} | json | request_id="<id>"`.

- **Métricas:** nenhuma porta nova publicada além das UIs, todas em
  `127.0.0.1`. O `/metrics` da API e os exporters ficam sem `ports:`.

# 8. Painéis do Grafana

Provisionados por arquivo em `backend/docker/observability/grafana/`, para o
teste ser reproduzível do zero:

| Dashboard | Conteúdo |
| --- | --- |
| Tráfego | Requisições por segundo, % de 5xx, p50/p95/p99, em andamento, as 10 rotas mais lentas pelo p95 e as 10 com mais 5xx |
| Autenticação e segurança | Logins por resultado, refresh com falha, tokens rejeitados, rate limit por limite, flags de suspicious traffic por tipo |
| WebSocket e mensagens | Conexões ativas, conexões por resultado, quedas por motivo, eventos e erros por evento, mensagens enviadas e recusadas por motivo, faixas de tamanho, pushes por resultado |
| Postgres | Conexões / `max_connections`, pool, queries lentas, erros por `sqlstate`, deadlocks, cache hit, tamanho, transação mais antiga |
| Redis | Memória / `maxmemory`, AOF, erros por componente (`blacklist` em destaque) |
| Máquina e containers | Disco e inodes, `MemAvailable`, swap, swap-in/s, load, CPU e memória por container, reinícios |
| Jobs | Idade do último sucesso por job, duração |
| Logs | Volume por serviço e nível, últimos erros, link do `trace_id` para o Tempo |

Os princípios de "Charts" do `CLAUDE.md` valem aqui também: um eixo por painel e
contagens discretas em colunas, não em linha.

# 9. Arquivos

| Arquivo | Mudança |
| --- | --- |
| `backend/src/core/logging.py` | Novo: `configureLogging`, processadores de privacidade |
| `backend/src/core/logEvents.py` | Novo: catálogo de eventos e campos (a allowlist) |
| `backend/src/core/requestContext.py` | Novo: middleware do `request_id`, das métricas HTTP e do contextvar de recuperação |
| `backend/src/core/metrics.py` | Novo: catálogo do `prometheus_client` e `start_http_server` |
| `backend/src/core/tracing.py` | Novo: SDK do OpenTelemetry e instrumentação do FastAPI, condicionados ao overlay |
| `backend/src/main.py` | Trocar `basicConfig`, registrar o middleware por último, `X-Request-ID` no handler de 500, ligar métricas e tracing |
| `backend/src/jobs/*.py` (6) | Trocar `basicConfig` por `configureLogging(service="job", job=…)`; push ao Pushgateway |
| `backend/src/run.py` | `access_log=False`, `log_config=None` |
| `backend/src/websocket/socketManager.py` | `connection_id`, eventos e métricas de conexão, `tb_14` em erro de handler |
| `backend/src/websocket/handlers/*.py`, `websocket/emitter.py` | Métricas por evento e falhas de emissão |
| `backend/src/domain/services/messageService.py` | Métricas de mensagens |
| `backend/src/infrastructure/external/fcmService.py` | Métricas de push e de chamada externa |
| `backend/src/domain/services/authService.py` | `auth_logins_total` |
| `backend/src/security/rateLimiter.py`, `suspiciousTraffic.py` | Rate limit, flags e erros de Redis |
| `backend/src/domain/services/errorLogService.py` | `kind` `ws` e `job` |
| `backend/src/infrastructure/database/repositories/auditLogsRepository.py` | Hook `AUDIT_RECORDED` em `create`, restrito aos tipos da 4.2 |
| `backend/docker/proxy_headers.conf` | `X-Request-ID`. É o mesmo arquivo de produção, e a mudança é inofensiva lá |
| `backend/docker/compose.observability.yaml` | Novo: nginx, Prometheus, exporters, Pushgateway, Alloy, Loki, Tempo, Grafana e Mailpit; `environment` e `logging` do `app`; `command` do Redis |
| `backend/docker/observability/` | Novo: `nginx.local.conf`, `prometheus.yml`, `alloy/config.alloy`, `loki.yaml`, `tempo.yaml`, provisionamento do Grafana (datasources, dashboards, regras, contact point SMTP → Mailpit) |
| `backend/pyproject.toml`, `uv.lock` | `prometheus-client`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-grpc` (Fase 4; o `structlog` já está) |
| `backend/tests/conftest.py` | `core.logging.STRICT = True` |
| `backend/tests/unit/test_logging_privacy.py` | Testes da Fase 1 |
| `backend/tests/unit/test_metrics.py` | Catálogo de labels e ausência de ids no `/metrics` |
| `backend/docs/logging.md` | Novo: catálogo, regras da seção 3 e como investigar |

`nginx.local.conf`: proxy só da API, no formato das rotas de produção.
Aceita `/api/...` (curl, como em produção) e também os caminhos já sem o prefixo,
que é como o proxy do Vite os entrega. Assim
`VITE_DEV_BACKEND_ORIGIN=http://localhost:8081 npm run dev` faz o app inteiro
passar pelo nginx, e a suíte e2e continua direto na `:8080`. Esboço, a validar
com `nginx -t`:

```nginx
events {}
http {
    # Em produção vem do forwarded.conf; o proxy_headers.conf depende dela.
    map $scheme $forwardedProto { default $scheme; }

    map $remote_addr $client_net {
        ~^(\d+\.\d+\.\d+)\.\d+$                       $1.0;
        ~^([0-9a-fA-F]*:[0-9a-fA-F]*:[0-9a-fA-F]*):   $1::;
        default                                       "";
    }
    map $uri $area {
        ~^/ws/      ws;
        /health     health;
        default     api;
    }
    log_format json escape=json
        '{"timestamp":"$time_iso8601","service":"nginx","request_id":"$request_id",'
        '"client_net":"$client_net","method":"$request_method","area":"$area",'
        '"status_code":$status,"request_time_s":"$request_time",'
        '"upstream_time_s":"$upstream_response_time","upstream_status":"$upstream_status",'
        '"bytes":$body_bytes_sent}';
    access_log /dev/stdout json;

    server {
        listen 80;
        location = /health { proxy_pass http://app:8080/health; access_log off; }
        location /ws/ {
            proxy_pass http://app:8080;
            include /etc/nginx/proxy_headers.conf;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
        }
        location /api/ { proxy_pass http://app:8080/; include /etc/nginx/proxy_headers.conf; }
        location /     { proxy_pass http://app:8080;  include /etc/nginx/proxy_headers.conf; }
    }
}
```

Sem caminho, query, referer ou user agent. O caminho, já normalizado, vem na
linha da API com o mesmo `request_id`. O `access_log off` do `/health` repete o
de `app_locations.conf`, para as sondas não poluírem o log. O `app` confia no
nginx porque o `TRUSTED_PROXIES` do `compose.yaml` já inclui a rede do Docker
(`172.16.0.0/12`).

# 10. Alertas

Todos no Grafana, por e-mail ao Mailpit. **Limite aceito:** se a máquina, o
Docker ou o Grafana caírem, nenhum alerta sai.

| Condição | Fonte | Alerta |
| --- | --- | --- |
| `/health` pelo nginx diferente de 200 por 1 min (503 = banco fora) | blackbox | Site Down |
| Disco livre abaixo de 15% ou de 1 GB | node exporter | Disk Critical |
| `MemAvailable` abaixo de 64 MB com swap acima de 75% | node exporter | Memory Critical |
| Swap-in acima de 100 páginas/s por 5 min | node exporter | Swapping |
| Container reiniciou nos últimos 15 min | cAdvisor | Container Restarting |
| Redis acima de 80% do `maxmemory`, ou última escrita do AOF falhou | redis exporter | Redis Near Full / Redis Persistence Failed |
| Conexões acima de 80% do `max_connections` | postgres exporter | DB Connections High |
| Transação aberta há mais de 5 min | postgres exporter | Stuck Transaction |
| 5xx acima de 5% em 5 min, com pelo menos 20 requisições | API | High Error Rate |
| p95 acima de 1 s em 5 min, com pelo menos 20 requisições | API | API Slow |
| `db_pool_timeouts_total` cresceu em 5 min | API | DB Pool Exhausted |
| `redis_errors_total{component="blacklist"}` cresceu em 5 min | API | Logout Broken |
| Refresh com falha acima de 20% em 5 min, com pelo menos 20 | API | Refresh Failing |
| `invalid_token` acima de 30% das conexões WS em 5 min, com pelo menos 20 | API | Socket Auth Failing |
| Push com falha acima de 20% em 15 min, com pelo menos 10 | API | Push Failing |
| p95 das chamadas ao Firebase acima de 2 s em 5 min | API | External Slow |
| `rate_limiter_degraded` igual a 1 | API | Rate Limiter Degraded |
| `time() - job_last_success_timestamp_seconds` acima da janela do job | Pushgateway | Job Missed |

No teste:

- Memory Critical, Swapping e External Slow não disparam sozinhos numa máquina
  de desenvolvimento com emulador: só com o limite baixado (Fase 6).
- Push Failing dispara de verdade se o uso local gerar push, porque não há FCM.
  Serve como exercício de silenciar uma regra.
- A janela do Job Missed é curta (minutos), porque o job roda à mão.

Continuam como estão, fora do Grafana: o alerta por websocket a cada fingerprint
novo em `tb_14` e o de rate limiter degradado.

Todos os limites são iniciais e devem ser ajustados pelo comportamento real.

# 11. Etapas

## Fase 0: preparação (concluída em 2026-12-18)

- 2026-12-15 (PRs `fix/error-leak-and-host-ops` e `feat/ops-decisions`):
  `/health` com 503, crontab e `logrotate.conf` versionados e instalados pelo
  deploy, deploy copiando os arquivos do host, 5xx sem detalhe na resposta e no
  log.
- 2026-12-18, PR #83 (merge `23e42db`): migração para o uv concluída.
  `pyproject.toml` + `uv.lock` são a fonte única; os `requirements*.txt` saíram.
  As imagens e o CI instalam por `uv export --frozen` + `pip`, com hashes; o
  `pip-audit` lê a mesma exportação; o Dependabot usa o ecossistema `uv`. O
  `structlog` está fixado (26.1.0) e o lock passou a fixar também as transitivas.
  A action `astral-sh/setup-uv` não publica tag de major: fica fixada em
  `v10.4.2`.
- 2026-12-18: `feat/logging` recriada a partir da `master`, com este plano
  versionado nela.

Ambiente local: `cd backend && uv sync` cria o `.venv`, e
`uv run pytest tests/unit -q` passa sem Postgres nem Redis (o `conftest.py`
define o ambiente e faz mock do banco). Não passar variáveis de ambiente por
cima: elas sobrescrevem as do `conftest.py` e quebram dezenas de testes.

## Fase 1: fundação de logging (concluída em 2026-12-18)

Feita na `feat/logging`. O que saiu diferente do roteiro abaixo:

- O modo strict é a flag de módulo `core.logging.STRICT`, ligada pelo
  `conftest.py`, e não um parâmetro: o `main.py` chama `configureLogging` no
  import e desligaria o strict de quem o ligou antes.
- O `tb_14` passou a arquivar a falha pelo **template** da rota, não pelo
  caminho real. O `fingerprint` é um hash que inclui esse caminho; com o
  caminho real, o hash de `/users/<uid>` levava a um uid por força bruta, e a
  linha de log deixava de ser anônima (§3.6). Muda o agrupamento: falhas da
  mesma rota com ids diferentes viram uma linha só.
- Um helper só, `jobs.runJob`, faz `configureLogging`, `job_run_id`,
  `JOB_STARTED`/`JOB_COMPLETED`/`JOB_FAILED` e o `tb_14` dos seis jobs.
  `JOB_COMPLETED` leva `exit_code`.
- Erros de handler de websocket são capturados num `_trigger_event`
  sobrescrito em `socketManager.py` (método privado do python-socketio,
  marcado `shortcut:` no código). Nenhum handler usa ack, então engolir a
  exceção não muda nada para o cliente.
- O `logger.exception` do `SecurityHeadersMiddleware` saiu: um 500 gerava duas
  linhas de erro com fingerprints diferentes.
- As mensagens legadas que levavam ids (`rateLimiter`, `presence`, `emitter`,
  `reportService`, `fcmService`) perderam o id na origem, em vez de depender
  da redação.
- **Conflito com a decisão 7:** o `purgeAccounts` continua escrevendo o id da
  conta purgada, e a redação do `LIB_LOG` o troca por `[redacted]` (quando o
  uid tem letra e dígito, quase sempre). Neste teste o id não aparece. Se um
  dia for para produção, decidir entre a decisão 7 e a §3.2.
- Ficaram para fases seguintes, declarados no catálogo mas sem emissão:
  `AUDIT_RECORDED`, `LOGIN_REFUSED`, `RATE_LIMIT_EXCEEDED`,
  `DB_ERROR`, `DB_POOL_EXHAUSTED`, `SLOW_QUERY` e
  `EXTERNAL_TIMEOUT`.

Roteiro original:


1. `core/logging.py` (`configureLogging`) e `core/logEvents.py` (catálogo).
2. Trocar as sete chamadas de `basicConfig`.
3. `run.py`: `access_log=False` e `log_config=None`.
4. Middleware `request_id` em `core/requestContext.py`, registrado por último.
5. Handlers de exceção lendo `request.state.requestId` e o 500 devolvendo
   `X-Request-ID`.
6. `job_run_id` nos jobs e `connection_id` no websocket.
7. Exceções de websocket e de jobs também em `tb_14`.
8. Migrar os 22 `getLogger` para eventos do catálogo. Os que não migrarem passam
   como `LIB_LOG` redigido.
9. `conftest.py` ligando o modo strict, e os testes de privacidade (abaixo).
10. Escrever `backend/docs/logging.md` com o catálogo, as regras da seção 3 e
    como investigar.

Testes (`tests/unit/test_logging_privacy.py`), capturando o stdout:

- Um evento com campo fora da allowlist descarta o campo e, em modo strict,
  levanta exceção. Sem strict, a requisição termina normalmente.
- Uma mensagem legada com e-mail, JWT, `Bearer`, UUID ou IP sai redigida.
- `logger.exception(...)` produz `exception_type` e `fingerprint`, sem traceback.
- Uma requisição com `Authorization` e `?token=x` não deixa o token em nenhuma
  linha.
- Uma requisição que termina em 500 gera uma linha com `request_id` e
  `fingerprint`, e o mesmo `fingerprint` existe em `tb_14`.
- A resposta traz `X-Request-ID`. Um header de cliente fora de
  `^[0-9a-f]{32}$` é substituído.
- `sio` foi criado com `logger=False` e `engineio_logger=False`.
- `grep -rn basicConfig src` só encontra `core/logging.py`.
- Uma requisição a uma rota de recuperação que termina em 2xx, que passa por
  uma query lenta ou que recebe 429 gera zero linhas. Uma que termina em 500
  gera as linhas de erro.

**Resultado:** toda saída da API e dos jobs é JSON filtrado, ainda sem overlay.

## Fase 2: nginx e correlação (concluída em 2026-12-22)

- `nginx:1.31.6-alpine`, `container_name: noharm-nginx`; `nginx -t` passa, e
  o `docker compose config` das duas files junta os quatro serviços.
- O passo 3 foi validado sem o stack, com o `run.py` local sem banco e o nginx
  em `--network host` (o ufw bloqueia bridge → host): o `X-Request-ID` da
  resposta, a linha do nginx e a da API trazem o mesmo id; um id forjado pelo
  cliente é trocado; nenhuma linha tem caminho, query nem IP completo; o
  `/health` não gera linha.
- Passo 4 em 2026-12-22: `navigation.spec.js` e `realtime.spec.js` rodados com
  `VITE_DEV_BACKEND_ORIGIN=http://localhost:8081`. 19 de 19 passam, com 19
  websockets aceitos (101) no log do nginx.


1. `compose.observability.yaml` com o primeiro serviço, o nginx
   (`127.0.0.1:8081`), montando o `nginx.local.conf` da §9 e o
   `proxy_headers.conf`, com `depends_on: app`: o nginx resolve `app` na partida
   e não sobe se o nome não existir.
2. `X-Request-ID` em `proxy_headers.conf`.
3. Validar com `nginx -t` e com
   `curl -s -D - -o /dev/null http://localhost:8081/api/streaks/current`: a
   resposta traz `X-Request-ID`, e esse id aparece numa linha do nginx e numa da
   API. `-I` não serve: manda HEAD, e o FastAPI responde 405.
4. Subir o app com `VITE_DEV_BACKEND_ORIGIN=http://localhost:8081` e conferir que
   a navegação e o socket passam pelo nginx.

## Fase 3: stack de observabilidade (concluída em 2026-12-22)

O overlay sobe inteiro. Todos os alvos do Prometheus ficam `up`, menos `api`,
que só responde depois da Fase 4. O que saiu diferente do roteiro abaixo:

- **Só `app` e nginx vão ao Loki**, e só as linhas JSON. O Postgres cita no log
  o statement que falhou, com os valores; e uma linha do `app` que não é JSON
  (Alembic, ou uma queda antes do `configureLogging`) não passou pelo filtro.
  As duas continuam no `docker logs`.
- **Os spans passam por uma lista do que fica**, e não do que sai, já nesta
  fase: `http.route`, método e status. Um atributo renomeado por uma versão
  nova das convenções não passa. Todo evento de span é descartado, e a
  mensagem do status é apagada, porque o SDK também põe ali o texto da
  exceção. Conferido com um span sintético cheio de valores proibidos.
- **Tempo 2.10**, não 3.x: a 3 trocou a arquitetura e a configuração.
- `discovery.docker` com `refresh_interval` de 10 s. No padrão (1 min), os logs
  de um container recriado demoram até um minuto para aparecer.
- O Loki não cria `service_name` nem o nível detectado, para os labels serem só
  os dois da §3.4.
- O Prometheus também tem porta (`127.0.0.1:9090`), e o Grafana abre sem login.
- O postgres exporter liga `--collector.long_running_transactions`, para o
  alerta Stuck Transaction.

1. Acrescentar ao overlay, com tags fixas (nunca `latest`): Prometheus, node
   exporter, cAdvisor, postgres exporter, redis exporter, blackbox exporter,
   Pushgateway, Alloy, Loki, Tempo, Grafana e Mailpit. Só as UIs (Grafana,
   Mailpit, opcionalmente Prometheus) ganham `ports:`, todas em `127.0.0.1`.
2. No mesmo overlay: `logging` 10 MB × 3 no `app` e no nginx; `command` do Redis
   igual ao do `compose.host.yaml`; `METRICS_PORT`, `PUSHGATEWAY_URL` e
   `OTEL_EXPORTER_OTLP_ENDPOINT` no `environment` do `app`.
3. Alloy lendo o stdout dos containers pelo socket do Docker, com os labels
   `compose_service` e `level` e mais nenhum. O socket do Docker equivale a root na
   máquina, e isso só é aceitável no teste.
4. Loki e Tempo com 72 h de retenção.
5. Grafana com datasources provisionados e o *derived field* `trace_id` → Tempo.
6. Subir com `docker compose -f compose.yaml -f compose.observability.yaml up`,
   de `backend/docker/`.

## Fase 4: métricas e traces da aplicação (concluída em 2026-12-22)

Os 7 alvos do Prometheus ficam `up` e os 8 dashboards leem dados. O que saiu
diferente do roteiro abaixo:

- **Sem `opentelemetry-instrumentation-fastapi`.** O FastAPI 0.143 gera os spans
  sozinho, e liga isso por padrão quando existe um provider: rotas de
  recuperação incluídas, e com logs que levam mensagem e stack trace da exceção.
  Por isso `core/tracing.py` nomeia cada opção e exclui essas rotas.
- **`FIREBASE_AUTH_ERROR` saiu do catálogo**: `EXTERNAL_CALL_FAILED` com
  `service="firebase_auth"` já diz o mesmo.
- **`DB_ERROR` é `warning` e não tem `fingerprint`.** Sai do engine, porque os
  repositórios trocam o erro do driver antes de qualquer handler, e uma
  violação de unicidade muitas vezes é só um 409.
- **`too_many_connections` não existe** em `ws_connects_total`: a quarta conexão
  derruba a mais antiga. Entrou `missing_token`.
- `rate_limit_exceeded_total` ganhou `route` (slowapi) e `socket`;
  `auth_refresh_total` ganhou `unavailable`; `push_sends_total` ganhou a
  categoria `badges`. O logout também verifica o refresh token, então um logout
  com token inválido conta como refresh `invalid`.
- **O app é criado sem `debug`.** Em dev, o Starlette respondia o 500 sozinho,
  e a linha, o `tb_14` e a métrica não aconteciam.
- O pool instrumentado muda o nome do logger do SQLAlchemy, que passava a
  escrever o DSN em `DEBUG`; o logger fica em `WARNING`.


1. `prometheus-client` e os pacotes do OpenTelemetry com `uv add`, versões
   fixas, e `docker compose build app`: as dependências vão na imagem, e o
   volume montado em `src` não as traz. `core/metrics.py` com o catálogo da §5.2
   e `tests/unit/test_metrics.py`.
2. Instrumentar, nesta ordem: middleware HTTP, websocket, mensagens e push,
   autenticação e rate limit, erros de Redis, banco, serviços externos, jobs
   (Pushgateway).
3. `core/tracing.py`, o processador de atributos no Alloy e o `trace_id` na
   cadeia de logs.
4. Dashboards da §8, provisionados por arquivo.

## Fase 5: alertas

1. Contact point SMTP para o Mailpit.
2. As regras da §10, provisionadas por arquivo.

## Fase 6: validação

1. Forçar cada regra baixando o limite dela por um tempo (por exemplo, disco
   livre abaixo de 99%) e conferir o e-mail no Mailpit. **Não encher o disco de
   verdade**: disco cheio derruba o Postgres e a máquina de trabalho junto.
2. Parar o container do `app` e confirmar o e-mail de Site Down.
3. Rodar um job à mão, esperar passar a janela e confirmar o Job Missed.
4. Forçar um 500 e seguir o `request_id`: linha do nginx, linha da API, trace no
   Tempo e linha de `tb_14` pelo `fingerprint`.
5. Revisar 1 hora de logs no Loki, depois de usar o app e rodar a suíte e2e,
   atrás de e-mail, JWT, UUID, IP completo e caminho com id.
6. Conferir no Tempo que os spans só têm `http.route`, método e status, sem
   evento `exception` (inclusive no trace do 500 do passo 4), e que nenhum span
   de rota de recuperação, de `/health` ou de `/ws/` chegou.
7. Conferir que o `/metrics` não tem UUID nem label proibido, e que
   `localhost:9464` não responde (a porta não está publicada).
8. Derrubar o overlay e rodar a suíte e2e contra o `compose.yaml` puro.

# 12. Critérios de conclusão

- [x] `feat/logging` recriada a partir da `master` (2026-12-18).
- [x] Dependências no uv, num PR mergeado na `master`: as duas imagens buildam e
      o `pip-audit` do CI passa (PR #83).
- [x] `grep -rn basicConfig backend/src` só encontra `core/logging.py` (e só
      em comentário; um teste garante).
- [x] `pytest tests/unit/test_logging_privacy.py tests/unit/test_metrics.py`
      passa.
- [x] Uma requisição pelo nginx traz `X-Request-ID`, e esse id aparece numa
      linha do nginx e numa da API (Fase 2).
- [x] Um 500 forçado tem `request_id` e `trace_id` no log, o trace no Tempo e o
      mesmo `fingerprint` em `tb_14`.
- [x] A linha do nginx não tem caminho, query, user agent, referer nem IP completo.
- [ ] Uma amostra de 1 hora no Loki não tem e-mail, token, UUID de usuário nem IP
      completo.
- [x] O Loki só tem os labels `compose_service` e `level`.
- [x] Os spans no Tempo só levam o template da rota e nenhum evento
      `exception`, e nenhuma rota de recuperação tem span.
- [ ] Um check-in bem-sucedido, lento ou recusado com 429 não gera nenhuma linha
      de log nem span; só entra nas métricas.
- [x] O `/metrics` não tem UUID nem label fora do catálogo, e não está
      publicado em `localhost`.
- [ ] Cada regra da §10 entregou um e-mail no Mailpit (forçada).
- [ ] O app sobe, e a suíte e2e passa, sem o overlay.
- [ ] O `legalContent.js` não mudou.
- [x] `backend/docs/logging.md` escrito.

# 13. Resultado esperado

| Pergunta | Onde se responde |
| --- | --- |
| O site está no ar? | Grafana (Site Down por e-mail); nada, se a própria máquina cair |
| Quantas requisições, qual rota é a mais lenta, onde estão os erros? | Dashboard Tráfego; `tb_14` |
| O Postgres está saudável, quantas conexões, há queries lentas? | Dashboard Postgres; `SLOW_QUERY` no Loki |
| As mensagens e os pushes estão saindo? | Dashboard WebSocket e mensagens |
| O login, o refresh ou o logout quebrou? | Dashboard Autenticação; Redis (`blacklist`) |
| Quanto disco, memória e swap a máquina usa? | Dashboard Máquina e containers; e-mail ao passar do limite |
| Um job deixou de completar? | Dashboard Jobs; Job Missed por e-mail |
| O que aconteceu com esta requisição? | Loki pelo `request_id` → Tempo pelo `trace_id` → `tb_14` pelo `fingerprint` |

Nenhuma dessas respostas exige guardar conteúdo, identidade de usuário ou IP
completo.

# 14. Decisões

## Resolvidas em 2026-12-15

1. **Monitoramento:** a stack Prometheus, Alloy, Loki, Tempo, Grafana e
   cAdvisor, como teste local. Sem monitor externo nem dead-man. Refinada em
   2026-12-18.
2. **`/health`:** 503 sem o banco. Feito (PR `feat/ops-decisions`).
3. **Alerta de admin por push FCM:** substituída em 2026-12-18 (fora do teste;
   ver §15).
4. **Dependências:** migram para o uv. Feito (PR #83).
5. **Alarme do CloudWatch:** não.
6. **Correções da avaliação:** branch própria, PR e merge. Feito (PR #71).
7. **Ids de contas no `purge.log`:** ficam, com rotação de 12 semanas. Feito.
8. **Arquivos do host:** o deploy copia, sem passo manual. Feito.
9. **Backup fora do disco (S3):** não por agora.
10. **Porta 22:** aberta, sempre com chave (§15).
11. **Conta oficial:** ninguém pode bloquear. Feito.

## Resolvidas em 2026-12-18

1. **Escopo:** teste local, para aprender as ferramentas, que não sobe para a
   AWS nem para produção.
2. **nginx:** num overlay local (§2.4, §9).
3. **Métricas:** só o Prometheus. Saem o anel em memória, o `GET /admin/health`,
   as seções novas do board e a tarefa de alertas internos, cujas regras viraram
   regras do Grafana, por e-mail ao Mailpit (§10).
4. **Push de admin:** fora do teste (§15).

## Aceitas em 2026-12-18

Propostas desta revisão, aceitas pelo usuário em bloco.

1. **Branch sem merge:** a `feat/logging` não vai para a `master`, porque tudo o
   que chega lá sobe no próximo deploy. Só a Fase 0 (uv) vai, num PR próprio.
2. **Privacidade valendo no teste:** as regras das seções 3 a 6 se aplicam, com
   a exceção da resolução do Prometheus (§5.1).
3. **`trace_id` nos logs** (§3.1), revertendo a saída do `trace_id` da versão
   anterior, que não tinha Tempo.
4. **Modo strict só no pytest** (§3.3).
5. **Jobs pelo Pushgateway** (§5.2). Em produção os jobs rodam com
   `compose run --rm` e a saída vai para `~/purge.log`; no teste, por `exec`,
   vai para o terminal. Nos dois casos as linhas não chegam com segurança ao
   Loki.
6. **Exporters de Postgres e Redis e o blackbox no teste**, já que a máquina de
   dev não tem limite de RAM; o Redis do overlay com os limites de produção.
7. **Tracing estreito:** só a instrumentação do FastAPI, com atributos e
   eventos de exceção apagados no Alloy (§6).

## Abertas

1. **Sentry:** no teste local, com dados de teste, o SaaS não recebe dado de
   ninguém e não mexe na política. Só se for para produção vira operador novo,
   e aí exige editar o `legalContent.js`, rodar `npm run legal` e subir a
   versão, o que pede novo aceite a todas as contas.
2. **`X-Request-ID` no toast de erro 5xx:** consequências descritas na conversa
   de 2026-12-15. Depende da Fase 2; aguarda resposta.

# 15. Se um dia for para produção

Nada daqui faz parte do teste. É o que o teste deixou de fora de propósito.

**O host.** EC2 t3.micro com 913 MB de RAM (Postgres com `shared_buffers=96MB`,
Redis com `maxmemory 96mb`, nginx e uvicorn no mesmo container sob supervisord)
mais 2 GB de swap. Disco de 8 GB com cerca de 3 GB livres, e disco cheio derruba
o Postgres. Um monitor dentro da máquina morre junto com ela.

**Bloqueios:**

- **A regra 3 da §3.6 contra o Prometheus.** Antes de qualquer série de rota sair
  da memória: recording rules que agregam em janelas de 1 hora com retenção curta
  das séries brutas, ou as rotas de recuperação fora das séries por rota.
- **A stack no t3.micro:** `mem_limit` em cada container, o Postgres protegido do
  OOM killer, teto de tamanho no Prometheus, Loki e Tempo com 72 h, EBS ampliado
  (as imagens somam perto de 1,5 GB contra cerca de 3 GB livres) e a Fase 1 em
  produção antes do Alloy.

**Logs no host:**

- O `log_format` JSON vai para o `nginx.conf` de produção, no lugar do
  `log_format main`. O `include forwarded.conf` continua antes dele (e define o
  `$forwardedProto`), e o map de área volta à forma de produção, porque lá o
  nginx também serve o app: `~^/api/ api`, `~^/ws/ ws`, `/health health`,
  `~^/assets/ static` e `default page`.
- Retenção: json-file 10 MB × 3 (o "usually a few days" da política);
  `~/purge.log`, `~/backup.log`, `~/ssh-access.log` e `certbot.log` com rotação
  semanal de 12 semanas (`logrotate.conf`); `tb_14`, `tb_15` e auditoria como
  hoje. Linhas JSON são maiores, então medir a janela que os 30 MB cobrem e
  reduzir o `max-size` se passar de cerca de 7 dias.
- Todo deploy recria o container `noharm`, o que apaga o json-file e zera os
  contadores.
- Sem Loki em produção, um `docker/find-request.sh <request_id>` encapsula o
  `docker compose logs | jq` da §7.

**Alertas que só existem lá:**

- Cert Expiring: blackbox, `probe_ssl_earliest_cert_expiry` abaixo de 14 dias.
- Idade e tamanho do backup: o `backup-db.sh` roda no host, e o padrão é ele
  escrever um arquivo para o *textfile collector* do node exporter.
- Job Missed: os jobs rodam pelo crontab do host, e o Pushgateway (ou o textfile
  collector) precisa existir lá.
- O e-mail precisa de um SMTP de verdade no lugar do Mailpit.

**SSH:** porta 22 aberta, só com chave. Confirmar, só lendo,
`passwordauthentication no` e `kbdinteractiveauthentication no` com
`sudo sshd -T`. Mudança de `sshd_config` nunca vai pelo deploy: um arquivo
errado tranca a única entrada. Alerta de login como `root` em
`ingestHostAccess.py` (título distinto no `notifyAdmins`). Os alertas de "10
falhas SSH em 1 min" ficam fora: com a porta aberta disparariam o dia todo, e só
com chave não há senha a adivinhar.

**Push de admin:** categoria `admin` em `tb_9` (migração, que não roda no
deploy), em `CATEGORIES` do `fcmService.py` e no schema de registro;
`notifyAdmins` chamando `sendPushToUser(..., category="admin")`; interruptor em
Settings só para admins (`useNotifPrefs`, `device.js`); `CLAUDE.md`, seção de
notificações. O corpo do push leva o tipo da exceção e o template da rota, nunca
o caminho real.

**Outros:**

- Grafana só por túnel SSH. Sem `auth_request`: o app autentica com Bearer no
  localStorage, a navegação não envia esse token, e as rotas admin respondem
  404, que o `auth_request` trata como erro.
- O postgres exporter precisa de um papel próprio com `pg_monitor`, nunca o
  `noharm_app`.
- CloudWatch: `CPUCreditBalance`, `CPUSurplusCreditsCharged` e
  `StatusCheckFailed` já existem no console, sem alarme.
- Sentry SaaS seria operador novo (§14, aberta 1).
- Atualizar o `operations.md`: como investigar e "Known risks".
