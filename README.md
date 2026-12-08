# Fiware Waterleak Monitor

Monitoramento de bacias de captação de água com **FIWARE**: sensores MQTT → Orion-LD → histórico no PostgreSQL/Grafana, mais um **agente de IA** que calcula o risco de transbordamento e gera alertas explicados por um LLM local (Ollama).

## Arquitetura

```mermaid
flowchart LR
  M["Medidores<br/>4 dispositivos"] -- "MQTT :1883" --> MQ["Mosquitto"]
  MQ -- "MQTT :1883" --> IOTA["IoT Agent JSON<br/>north :4041"]
  IOTA -- "HTTP NGSI-LD :1026" --> O["Orion-LD :1026"]
  C["Clientes REST"] -- "HTTP :1026 + token" --> W["Wilma PEP :1027"]
  W -- "HTTP :1026" --> O
  W -- "HTTP :3005" --> K["Keyrock :3005"]
  K -- "SQL :3306" --> MY[("MySQL")]
  O -- "TCP :27017" --> MO[("MongoDB")]
  O -- "notify HTTP :5050" --> D["Draco / NiFi"]
  D -- "JDBC :5432" --> PG[("PostgreSQL")]
  PG -- "SQL :5432" --> G["Grafana :3000"]
  O -- "notify HTTP :8000" --> AI["AI Agent<br/>FastAPI :8000"]
  AI -- "upsert Risk/Alert HTTP :1026" --> O
  AI -- "HTTP :11434" --> L["Ollama (LLM local)"]
```

As setas indicam o sentido do fluxo de dados.

1. Os medidores publicam no Mosquitto; o IoT Agent converte as leituras para NGSI-LD e atualiza o Orion-LD.
2. O Orion notifica o Draco, que grava o histórico no PostgreSQL (lido pelo Grafana).
3. O Orion notifica o AI Agent, que calcula o risco por regras fixas, grava as entidades `Risk` e `Alert` e usa o LLM apenas para **explicar** (a resposta é validada antes de virar alerta).
4. Clientes externos acessam o Orion só pelo Wilma, que valida o token do Keyrock.

## Serviços

| Serviço | Porta no host | Função |
|---|---|---|
| `mongo-db` | 27017 | Banco do Orion-LD e do IoT Agent |
| `mosquitto` | 1883 (MQTT), 9001 (WebSocket) | Broker MQTT |
| `orion-ld` | — (só rede interna `:1026`) | Context Broker NGSI-LD |
| `iot-agent` | 4041 (API), 7896 (HTTP) | MQTT/JSON → NGSI-LD |
| `draco` | 9090 (NiFi), 5050 (`/notify`) | Persistência do histórico |
| `postgres` | 5432 | Banco do histórico |
| `grafana` | 3000 | Painéis |
| `mysql-db` | — | Banco do Keyrock |
| `keyrock` | 3005 | Identidade e tokens |
| `wilma` | 1026 → 1027 | Proxy de autenticação do Orion |
| `ollama` | 11434 | LLM local |
| `ai-agent` | 8000 | Agente de risco/alertas e página do cliente |

## Estrutura

```
app/
├── docker-compose.yml
├── ai-agent/                  # agente de IA (FastAPI) + página do cliente
├── draco/nifi-flow.json       # fluxo do NiFi (ListenHTTP → NGSIToPostgreSQL)
├── mosquitto/mosquitto.conf
├── scripts/
│   ├── simulate.sh            # simula uma bacia enchendo
│   └── mock_7days.sql         # 7 dias de dados simulados para o Grafana
└── tip.md
```

## Como rodar

Requisitos: Docker com Compose v2, `curl`, `jq` e `mosquitto_pub` (`sudo dnf install mosquitto` ou `sudo apt install mosquitto-clients`). Use `sudo` antes do `docker` se necessário.

**1. Subir a pilha**

```bash
cd app
docker compose up -d --build
docker exec ollama ollama pull qwen2.5:3b     # só na primeira vez
```

**2. Draco (NiFi):** abra http://localhost:9090/nifi, arraste o ícone *Process Group* para o canvas, clique no ícone de upload ao lado do nome e selecione `draco/nifi-flow.json`. Depois:

- em *Configure → Controller Services*, edite o `DBCPConnectionPool`, informe a senha `draco_password`, e habilite-o;
- inicie os processadores.

```bash
curl -i http://localhost:5050/notify     # esperado: 405 (404 = ListenHTTP parado)
```

**3. Dispositivos no IoT Agent** (faça **antes** da primeira leitura):

```bash
H=(-H "Content-Type: application/json" -H "fiware-service: openiot" -H "fiware-servicepath: /")

curl -s -i -X POST http://localhost:4041/iot/services "${H[@]}" -d '{"services":[{
  "apikey":"water4a","cbroker":"http://orion-ld:1026",
  "entity_type":"WaterConsumptionObserved","resource":"/iot/json"}]}'

declare -A LOC=(                                  # longitude,latitude
  [001]="-35.21079504232839,-5.836686596468229"
  [002]="-35.21328320609012,-5.83106413047082"
  [003]="-35.21612631817584,-5.828103148263934"
  [004]="-35.22050809904949,-5.839149587539121" )

for id in 001 002 003 004; do
  lon=${LOC[$id]%,*}; lat=${LOC[$id]#*,}
  curl -s -i -X POST http://localhost:4041/iot/devices "${H[@]}" -d "{\"devices\":[{
    \"device_id\":\"watermeter$id\",
    \"entity_name\":\"urn:ngsi-ld:WaterConsumptionObserved:watermeter$id\",
    \"entity_type\":\"WaterConsumptionObserved\",\"transport\":\"MQTT\",
    \"attributes\":[
      {\"object_id\":\"waterConsumption\",\"name\":\"waterConsumption\",\"type\":\"Property\"},
      {\"object_id\":\"alarmStopsLeaks\",\"name\":\"alarmStopsLeaks\",\"type\":\"Property\"},
      {\"object_id\":\"maxFlow\",\"name\":\"maxFlow\",\"type\":\"Property\"}],
    \"static_attributes\":[{\"name\":\"location\",\"type\":\"GeoProperty\",
      \"value\":{\"type\":\"Point\",\"coordinates\":[$lon,$lat]}}]}]}"
done
```

**4. Assinaturas no Orion-LD** (tenant `openiot`; o `docker exec` dispensa token):

```bash
# Draco: leituras, riscos e alertas
docker exec fiware_orion-ld curl -s -i -X POST "http://localhost:1026/ngsi-ld/v1/subscriptions/" \
  -H "Content-Type: application/ld+json" -H "NGSILD-Tenant: openiot" -d '{
    "id": "urn:ngsi-ld:Subscription:Draco:WaterConsumption", "type": "Subscription",
    "entities": [{"type":"WaterConsumptionObserved"},{"type":"Risk"},{"type":"Alert"}],
    "notification": {"format":"normalized","endpoint":{"uri":"http://draco:5050/notify","accept":"application/json"}},
    "@context": "https://smart-data-models.github.io/data-models/context.jsonld"}'

# AI Agent: avalia o risco a cada mudança de waterConsumption
docker exec fiware_orion-ld curl -s -i -X POST "http://localhost:1026/ngsi-ld/v1/subscriptions/" \
  -H "Content-Type: application/ld+json" -H "NGSILD-Tenant: openiot" -d '{
    "id": "urn:ngsi-ld:Subscription:AiAgent:WaterConsumption", "type": "Subscription",
    "entities": [{"type":"WaterConsumptionObserved"}],
    "watchedAttributes": ["waterConsumption"],
    "notification": {"format":"normalized","endpoint":{"uri":"http://ai-agent:8000/notify","accept":"application/json"}},
    "@context": "https://smart-data-models.github.io/data-models/context.jsonld"}'
```

Ambos devem responder `201 Created`.

**5. Grafana:** em http://localhost:3000 (`hello_admin` / `hello_admin`), adicione um data source PostgreSQL com host `postgres:5432`, banco `fiware_data`, usuário `draco_user`, senha `draco_password` e TLS `disable`.

**6. Testar**

```bash
bash scripts/simulate.sh        # simula uma bacia enchendo
```

- Página do cliente (cartões, mapa, alertas, assistente): http://localhost:8000
- Para ter 7 dias de histórico no Grafana: `docker exec -i postgres-db psql -U draco_user -d fiware_data < scripts/mock_7days.sql` (envie ao menos uma leitura antes, para o Draco criar a tabela)

**Wilma/Keyrock (acesso externo ao Orion):** a pilha funciona sem isso, pois os serviços falam direto com o Orion. Para usar a porta 1026 do host, crie no Keyrock (http://localhost:3005) uma aplicação e um PEP Proxy, preencha `PEP_PROXY_APP_ID`, `PEP_PROXY_USERNAME` e `PEP_PASSWORD` do serviço `wilma` no compose, rode `docker compose up -d wilma` e envie o token no cabeçalho `X-Auth-Token`.

> Não use `docker compose down -v`: ele apaga os volumes (fluxo do NiFi, bancos e modelo do LLM).

## Licença

GNU GPL v3. Veja [LICENSE](LICENSE).