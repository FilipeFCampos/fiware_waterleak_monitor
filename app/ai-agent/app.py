"""
AI agent for the FIWARE water-basin project.

Flow:  Orion-LD --(NGSI-LD notification, HTTP POST /notify)--> this service
       1. deterministic risk calculation (fill ratio + rate of rise -> time to overflow)
       2. upsert a Risk entity in Orion-LD (always)
       3. when the level escalates to medium/high/critical: ask the LLM to *explain* the situation
          using only the computed facts, validate the answer, and create an Alert entity in Orion-LD
       POST /ask  -> grounded natural-language Q&A over the current Risk/Alert entities
"""
import json, logging, os, re
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse

ORION = os.getenv("ORION_URL", "http://orion-ld:1026")
CTX = os.getenv("LD_CONTEXT", "https://smart-data-models.github.io/data-models/context.jsonld")
TENANT = os.getenv("NGSILD_TENANT", "")  # must match the tenant where your entities live ("" = default)
LLM_BASE = os.getenv("LLM_BASE_URL", "http://ollama:11434/v1")  # any OpenAI-compatible endpoint
LLM_KEY = os.getenv("LLM_API_KEY", "ollama")
MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")
DEFAULT_CAPACITY = float(os.getenv("DEFAULT_CAPACITY_M3", "100"))
WINDOW = int(os.getenv("WINDOW", "12"))

log = logging.getLogger("ai-agent")
logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Water basin AI agent")

history = defaultdict(lambda: deque(maxlen=WINDOW))  # basin -> [(timestamp, volume)]
last_level = {}
RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

# Closed list of actions the LLM may pick from (it cannot invent procedures).
ACTIONS = {
    "A1": "Enviar equipe de campo para inspecionar a bacia",
    "A2": "Acionar a válvula/comporta de alívio",
    "A3": "Reduzir ou interromper a entrada de água na bacia",
    "A4": "Notificar a Defesa Civil municipal",
}

# ---------------------------------------------------------------- NGSI-LD helpers
def headers(body=False):
    if body:
        h = {"Content-Type": "application/ld+json"}
    else:
        h = {"Link": f'<{CTX}>; rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"'}
    if TENANT:
        h["NGSILD-Tenant"] = TENANT
    return h

def prop(v):
    return {"type": "Property", "value": v}

def dt(d):
    return {"type": "Property", "value": {"@type": "DateTime", "@value": iso(d)}}

def iso(d):
    return d.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def val(entity, name, default=None):
    a = entity.get(name)
    return a.get("value", default) if isinstance(a, dict) else default

def upsert(entities):
    r = httpx.post(f"{ORION}/ngsi-ld/v1/entityOperations/upsert", params={"options": "update"},
                   json=entities, headers=headers(body=True), timeout=10)
    if r.status_code >= 300:
        log.error("Orion upsert failed %s: %s", r.status_code, r.text)

def query(params):
    r = httpx.get(f"{ORION}/ngsi-ld/v1/entities", params=params, headers=headers(), timeout=10)
    return r.json() if r.status_code == 200 else []

# ---------------------------------------------------------------- deterministic risk engine
def compute(basin, volume, capacity, now):
    h = history[basin]
    h.append((now, volume))
    fill = volume / capacity
    rate = eta = None
    if len(h) >= 3:
        (t0, v0), (t1, v1) = h[0], h[-1]
        minutes = (t1 - t0).total_seconds() / 60
        if minutes > 0:
            rate = (v1 - v0) / minutes  # m3/min
            if rate > 0 and volume < capacity:
                eta = (capacity - volume) / rate
    if fill >= 0.95 or (eta is not None and eta <= 30):
        level = "critical"
    elif fill >= 0.85 or (eta is not None and eta <= 120):
        level = "high"
    elif fill >= 0.70:
        level = "medium"
    else:
        level = "low"
    return {
        "basin": basin, "level": level, "volume_m3": round(volume, 1), "capacity_m3": round(capacity, 1),
        "fill_percent": round(fill * 100, 1),
        "rise_rate_m3_per_min": None if rate is None else round(rate, 2),
        "minutes_to_overflow": None if eta is None else round(eta),
    }

# ---------------------------------------------------------------- LLM (explain, never decide)
SYSTEM = """Você é o assistente de operação de uma rede de bacias de captação de água.
O nível de risco JÁ FOI CALCULADO por regras determinísticas. Sua tarefa é apenas EXPLICAR a situação
para o operador e escolher ações de uma lista fechada.

REGRAS:
1. Use SOMENTE os dados do bloco <fatos>. Não invente valores, locais, horários ou causas.
2. Todo número citado deve aparecer literalmente em <fatos>. Se um dado for null, diga "não disponível".
3. Não afirme a causa (chuva, vazamento etc.). Descreva apenas o que os dados mostram.
4. Escolha ações apenas pelos IDs de <acoes_permitidas>.
5. Responda SOMENTE com JSON válido, sem texto extra:
{"description": "<pt-BR, no máximo 400 caracteres>", "actions": ["A1", ...]}"""

def chat(system, user, max_tokens=500, json_mode=False):
    body = {"model": MODEL, "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = httpx.post(f"{LLM_BASE}/chat/completions", json=body,
                   headers={"Authorization": f"Bearer {LLM_KEY}"}, timeout=180)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

def numbers(text):  # compare as floats so "62" matches "62.0"
    return {float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", text)}

def fallback(m):
    eta = m["minutes_to_overflow"]
    d = (f"Bacia {m['basin']} com {m['fill_percent']}% da capacidade ({m['volume_m3']} de {m['capacity_m3']} m³). "
         + (f"Transbordamento estimado em {eta} min." if eta is not None else "Tempo até transbordar: não disponível."))
    return {"description": d, "actions": ["A1", "A4"] if m["level"] == "critical" else ["A1"]}

def explain(m, extra):
    facts = {**m, **extra}
    user = (f"<fatos>\n{json.dumps(facts, ensure_ascii=False)}\n</fatos>\n"
            f"<acoes_permitidas>\n{json.dumps(ACTIONS, ensure_ascii=False)}\n</acoes_permitidas>")
    raw = None
    try:
        raw = chat(SYSTEM, user, 500, json_mode=True)
        out = json.loads(raw)
        assert isinstance(out["description"], str) and len(out["description"]) <= 500, "bad description"
        assert set(out["actions"]) <= set(ACTIONS), "unknown action id"
        extra_nums = numbers(out["description"]) - numbers(json.dumps(facts))
        assert not extra_nums, f"numbers not in facts: {extra_nums}"  # anti-hallucination check
        return out
    except Exception as e:  # invalid JSON, invented number, unknown action, API error...
        log.warning("LLM output rejected (%r); raw output: %r; using template", e, raw)
        return fallback(m)

# ---------------------------------------------------------------- entity builders
def risk_entity(m, entity, now):
    return {"id": f"urn:ngsi-ld:Risk:{m['basin']}", "type": "Risk",
            "name": prop(f"Overflow risk - {m['basin']}"),
            "category": prop("environment"),
            "riskLevel": prop(m["level"]),
            "fillRatio": prop(m["fill_percent"] / 100),
            "minutesToOverflow": prop(m["minutes_to_overflow"] if m["minutes_to_overflow"] is not None else -1),
            "dateModifiedByAgent": dt(now),
            "refBasin": {"type": "Relationship", "object": entity["id"]},
            "location": entity.get("location"),
            "@context": CTX}

def alert_entity(m, entity, out, now):
    # One Alert entity per basin, updated in place. Draco names its tables after the entity id, so an id with a
    # timestamp would create a new table for every alert. The history lives in PostgreSQL (one row per alert).
    return {"id": f"urn:ngsi-ld:Alert:{m['basin']}", "type": "Alert",
            "alertSource": {"type": "Relationship", "object": entity["id"]},
            "category": prop("environment"), "subCategory": prop("floodRisk"),
            "severity": prop(m["level"]),
            "dateIssued": dt(now), "validFrom": dt(now), "validTo": dt(now + timedelta(hours=1)),
            "description": prop(out["description"]),
            "data": prop({**m, "recommendedActions": [ACTIONS[a] for a in out["actions"]], "generatedBy": MODEL}),
            "location": entity.get("location"),
            "@context": CTX}

# ---------------------------------------------------------------- pipeline
def process(entity):
    basin = entity["id"].split(":")[-1]
    volume = val(entity, "waterConsumption")  # ASSUMPTION: treated as current volume in m3
    if volume is None:
        return
    capacity = float(val(entity, "capacity", DEFAULT_CAPACITY))
    now = datetime.now(timezone.utc)
    m = compute(basin, float(volume), capacity, now)
    upsert([risk_entity(m, entity, now)])
    prev = last_level.get(basin, "low")
    last_level[basin] = m["level"]
    if RANK[m["level"]] >= 1 and RANK[m["level"]] > RANK[prev]:  # only on escalation -> no alert spam
        extra = {"max_flow": val(entity, "maxFlow"), "leak_alarm_stops_leaks": val(entity, "alarmStopsLeaks"),
                 "observed_at_utc": iso(now)}
        out = explain(m, extra)
        upsert([alert_entity(m, entity, out, now)])
        log.info("ALERT %s %s: %s", basin, m["level"], out["description"])

@app.post("/notify")
async def notify(req: Request, bg: BackgroundTasks):
    body = await req.json()
    for e in body.get("data", []):
        bg.add_task(process, e)
    return {"ok": True}

# ---------------------------------------------------------------- grounded Q&A
ASK_SYSTEM = """Você responde perguntas de operadores sobre bacias de captação de água.
Responda SOMENTE com base em <contexto> (entidades Risk e Alert do Orion-LD, em JSON).
Se a resposta não estiver no contexto, diga que não há dados suficientes. Nunca invente valores.
Cite o id da bacia ou do alerta quando relevante. Responda em português, de forma curta."""

@app.post("/ask")
def ask(body: dict):
    ctx = {"agora_utc": iso(datetime.now(timezone.utc)),
           "riscos": query({"type": "Risk", "options": "keyValues", "limit": 100}),
           "alertas": query({"type": "Alert", "options": "keyValues", "limit": 30})}
    q = f"<contexto>\n{json.dumps(ctx, ensure_ascii=False)}\n</contexto>\n\nPergunta: {body['question']}"
    return {"answer": chat(ASK_SYSTEM, q, 600)}

# ---------------------------------------------------------------- client view (plain language, no technical noise)
# GET /              -> web page for end users (cards, map, recent alerts, Q&A box)
# GET /api/overview  -> the same data as simple JSON, read from the Risk/Alert entities in Orion-LD
LEVEL_PT = {"low": "Normal", "medium": "Atenção", "high": "Alto", "critical": "Crítico"}
STALE_MIN = int(os.getenv("STALE_MINUTES", "15"))  # no new reading for this long -> shown as "sem dados recentes"

def plain(v):
    """keyValues returns DateTime properties as {'@type': ..., '@value': ...}; unwrap them."""
    return v.get("@value") if isinstance(v, dict) and "@value" in v else v

def parse_iso(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None

def basin_label(entity_id):
    tail = str(entity_id).split(":")[-1]
    m = re.search(r"(\d+)$", tail)
    return f"Bacia {m.group(1)}" if m else (tail or "Bacia")

def latlon(loc):
    """GeoJSON Point [lon, lat] -> [lat, lon] for the map."""
    try:
        lon, lat = loc["coordinates"][:2]
        return [float(lat), float(lon)]
    except Exception:
        return None

def eta_text(mins):
    if mins is None or mins < 0:
        return "Sem previsão de transbordamento"
    if mins < 1:
        return "Menos de 1 minuto"
    if mins < 90:
        return f"Cerca de {round(mins)} min"
    h = round(mins / 60, 1)
    return f"Cerca de {int(h) if h == int(h) else str(h).replace('.', ',')} h"

def friendly(text):
    """Swap internal device ids in the generated text for the name the client sees (Bacia 003)."""
    return re.sub(r"\b(?:bacia\s+)?watermeter(\d+)\b", r"Bacia \1", str(text), flags=re.I)

def overview_data():
    now = datetime.now(timezone.utc)
    risks = query({"type": "Risk", "options": "keyValues", "limit": 100})
    alerts_raw = query({"type": "Alert", "options": "keyValues", "limit": 100})

    alerts = []
    for a in alerts_raw:
        d = a.get("data") if isinstance(a.get("data"), dict) else {}
        issued = plain(a.get("dateIssued"))
        sev = a.get("severity", "medium")
        alerts.append({
            "source": a.get("alertSource"),
            "basin": basin_label(a.get("alertSource") or ""),
            "severity": sev, "severity_label": LEVEL_PT.get(sev, str(sev)),
            "message": friendly(a.get("description", "")),
            "actions": d.get("recommendedActions", []),
            "issued": issued,
            "_ts": parse_iso(issued) or datetime.min.replace(tzinfo=timezone.utc),
        })
    alerts.sort(key=lambda x: x["_ts"], reverse=True)

    basins = []
    for r in risks:
        level = r.get("riskLevel", "low")
        updated = plain(r.get("dateModifiedByAgent"))
        t = parse_iso(updated)
        stale = t is None or (now - t) > timedelta(minutes=STALE_MIN)
        src = r.get("refBasin") or r.get("id", "")
        mins = r.get("minutesToOverflow")
        basins.append({
            "name": basin_label(src), "level": level, "level_label": LEVEL_PT.get(level, str(level)),
            "fill_percent": round(float(r.get("fillRatio") or 0) * 100, 1),
            "eta_text": eta_text(mins), "updated": updated, "stale": stale,
            "location": latlon(r.get("location")),
            # show the latest explanation only while the basin is still above normal
            "alert": next((a["message"] for a in alerts if a["source"] == src), None) if level != "low" else None,
        })
    basins.sort(key=lambda b: (b["stale"], -RANK.get(b["level"], 0), b["name"]))

    live = [b for b in basins if not b["stale"]]
    summary = {
        "total": len(basins),
        "normal": sum(b["level"] == "low" for b in live),
        "attention": sum(b["level"] == "medium" for b in live),
        "alert": sum(b["level"] in ("high", "critical") for b in live),
        "stale": len(basins) - len(live),
    }
    recent = [{k: v for k, v in a.items() if k not in ("source", "_ts")} for a in alerts[:10]]
    return {"generated_at": iso(now), "summary": summary, "basins": basins, "alerts": recent}

@app.get("/api/overview")
def overview():
    return overview_data()

PAGE = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Monitoramento de Bacias</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<style>
:root{
  --bg:#f4f6f8; --card:#ffffff; --text:#16202a; --muted:#5b6b7a; --line:#e2e8ee;
  --ok:#2e7d32; --warn:#8a6100; --high:#c2410c; --crit:#b91c1c; --off:#5b6b7a;
  --ok-bg:#e6f4e7; --warn-bg:#fdf3d8; --high-bg:#fde8dc; --crit-bg:#fde2e2; --off-bg:#eceff2;
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#0f1720; --card:#17212c; --text:#e7edf3; --muted:#9db0c1; --line:#263444;
    --ok:#6fcf74; --warn:#f0c04a; --high:#ff9a63; --crit:#ff7b7b; --off:#9db0c1;
    --ok-bg:#16301a; --warn-bg:#3a2f10; --high-bg:#3a2214; --crit-bg:#3d1a1a; --off-bg:#222e3a;
  }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:16px}
h1{font-size:1.5rem;margin:0}
h2{font-size:1.1rem;margin:26px 0 10px}
.status{color:var(--muted);font-size:.9rem;display:flex;align-items:center;gap:8px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--ok)}
.dot.bad{background:var(--crit)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.tile b{display:block;font-size:1.9rem;line-height:1.1}
.tile span{color:var(--muted);font-size:.9rem}
.tile.alert b{color:var(--crit)}
.main{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:16px;align-items:start}
@media (max-width:820px){.main{grid-template-columns:1fr}}
.cards,.alerts{display:grid;gap:12px}
.lv-low{--c:var(--ok);--cbg:var(--ok-bg)}
.lv-medium{--c:var(--warn);--cbg:var(--warn-bg)}
.lv-high{--c:var(--high);--cbg:var(--high-bg)}
.lv-critical{--c:var(--crit);--cbg:var(--crit-bg)}
.lv-off{--c:var(--off);--cbg:var(--off-bg)}
.card,.alert{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--c);border-radius:12px;padding:14px 16px}
.row{display:flex;justify-content:space-between;align-items:center;gap:8px}
.name{font-weight:650;font-size:1.05rem}
.badge{background:var(--cbg);color:var(--c);border-radius:999px;padding:2px 10px;font-size:.82rem;font-weight:650;white-space:nowrap}
.bar{height:10px;border-radius:6px;background:var(--line);margin:12px 0 6px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--c);border-radius:6px}
.meta{display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:.9rem;flex-wrap:wrap}
.msg{margin-top:10px;font-size:.92rem;border-top:1px solid var(--line);padding-top:8px}
#map{height:340px;border-radius:12px;border:1px solid var(--line);overflow:hidden}
.alert p{margin:8px 0 0}
.alert ul{margin:6px 0 0;padding-left:20px}
.time{color:var(--muted);font-size:.85rem}
.chat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.chat-log{display:flex;flex-direction:column;gap:10px;max-height:340px;overflow-y:auto;padding:2px 2px 6px}
.msg-u,.msg-a{max-width:85%;padding:9px 13px;border-radius:14px;white-space:pre-wrap;overflow-wrap:anywhere}
.msg-u{align-self:flex-end;background:#1f6feb;color:#fff;border-bottom-right-radius:4px}
.msg-a{align-self:flex-start;background:var(--bg);border:1px solid var(--line);border-bottom-left-radius:4px}
.msg-a.err{color:var(--crit)}
.typing span{display:inline-block;width:6px;height:6px;margin-right:4px;border-radius:50%;background:var(--muted);opacity:.6}
@media (prefers-reduced-motion:no-preference){
  .typing span{animation:blink 1.2s infinite}
  .typing span:nth-child(2){animation-delay:.2s}
  .typing span:nth-child(3){animation-delay:.4s}
}
@keyframes blink{0%,80%,100%{opacity:.25}40%{opacity:1}}
.chat form{display:flex;gap:8px;margin-top:12px}
.chat input{flex:1;min-width:0;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit}
.chat button.send{padding:10px 16px;border-radius:8px;border:0;background:#1f6feb;color:#fff;font:inherit;font-weight:600;cursor:pointer}
.chat button:disabled,.chat input:disabled{opacity:.6;cursor:wait}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.chip{border:1px solid var(--line);background:transparent;color:var(--text);border-radius:999px;padding:4px 12px;font:inherit;font-size:.88rem;cursor:pointer}
.empty{color:var(--muted);padding:16px;background:var(--card);border:1px dashed var(--line);border-radius:12px}
footer{margin-top:28px;color:var(--muted);font-size:.85rem}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Monitoramento de Bacias</h1>
    <div class="status"><span class="dot" id="dot"></span><span id="status">Carregando…</span></div>
  </header>

  <section class="tiles" aria-label="Resumo">
    <div class="tile"><b id="t-total">–</b><span>Bacias monitoradas</span></div>
    <div class="tile"><b id="t-ok">–</b><span>Normais</span></div>
    <div class="tile"><b id="t-warn">–</b><span>Em atenção</span></div>
    <div class="tile alert"><b id="t-alert">–</b><span>Em alerta</span></div>
  </section>

  <h2>Situação das bacias</h2>
  <div class="main">
    <div class="cards" id="cards"></div>
    <div id="mapbox"><div id="map"></div></div>
  </div>

  <h2>Assistente</h2>
  <section class="chat" aria-label="Assistente">
    <div class="chat-log" id="log" aria-live="polite"></div>
    <div class="chips" id="chips"></div>
    <form id="askform">
      <input id="q" type="text" placeholder="Pergunte sobre as bacias ou os alertas…" autocomplete="off" aria-label="Sua pergunta">
      <button class="send" id="send" type="submit">Enviar</button>
    </form>
  </section>

  <h2>Alertas recentes</h2>
  <div class="alerts" id="alerts"></div>

  <footer>O nível de risco é calculado por regras fixas a partir das medições. Os textos dos alertas são gerados automaticamente com base nesses dados.</footer>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<script>
const $ = (id) => document.getElementById(id);
const COLORS = {low:'#2e9e4f', medium:'#e0a100', high:'#e8590c', critical:'#d62828', off:'#8896a5'};

function el(tag, cls, text){
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = text;
  return e;
}
function fmt(n){ return Number(n || 0).toLocaleString('pt-BR', {maximumFractionDigits: 1}); }
function ago(iso){
  const t = iso ? new Date(iso).getTime() : NaN;
  if (isNaN(t)) return 'sem registro';
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return 'agora há pouco';
  if (s < 3600) return 'há ' + Math.round(s / 60) + ' min';
  if (s < 86400) return 'há ' + Math.round(s / 3600) + ' h';
  return 'há ' + Math.round(s / 86400) + ' dias';
}
function clock(iso){
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleString('pt-BR', {day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit'});
}

/* ---------- map (hidden if Leaflet or tiles are unavailable) ---------- */
let map = null, layer = null, fitted = false;
function initMap(){
  if (!window.L) { $('mapbox').hidden = true; document.querySelector('.main').style.gridTemplateColumns = '1fr'; return; }
  map = L.map('map').setView([-5.8, -35.2], 11);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {maxZoom: 19, attribution: '© OpenStreetMap'}).addTo(map);
  layer = L.layerGroup().addTo(map);
}
function drawMap(basins){
  if (!map) return;
  layer.clearLayers();
  const pts = [];
  basins.forEach(b => {
    if (!b.location) return;
    const key = b.stale ? 'off' : b.level;
    const m = L.circleMarker(b.location, {radius: 11, color: '#ffffff', weight: 2, fillColor: COLORS[key] || COLORS.off, fillOpacity: 0.95}).addTo(layer);
    const p = el('div');
    p.append(el('b', null, b.name), el('br'),
             document.createTextNode((b.stale ? 'Sem dados recentes' : b.level_label) + ' · ' + fmt(b.fill_percent) + '%'));
    m.bindPopup(p);
    pts.push(b.location);
  });
  if (pts.length && !fitted) { map.fitBounds(pts, {padding: [30, 30], maxZoom: 14}); fitted = true; }
}

/* ---------- rendering ---------- */
function render(data){
  const s = data.summary;
  $('t-total').textContent = s.total;
  $('t-ok').textContent = s.normal;
  $('t-warn').textContent = s.attention;
  $('t-alert').textContent = s.alert;

  const cards = $('cards');
  if (!data.basins.length) {
    cards.replaceChildren(el('div', 'empty', 'Nenhuma bacia monitorada ainda. Os dados aparecem assim que o primeiro sensor enviar uma leitura.'));
  } else {
    cards.replaceChildren(...data.basins.map(b => {
      const key = b.stale ? 'off' : b.level;
      const card = el('div', 'card lv-' + key);
      const top = el('div', 'row');
      top.append(el('span', 'name', b.name), el('span', 'badge', b.stale ? 'Sem dados recentes' : b.level_label));
      const bar = el('div', 'bar'); const fill = el('i');
      fill.style.width = Math.min(100, b.fill_percent) + '%'; bar.append(fill);
      const meta = el('div', 'meta');
      meta.append(el('span', null, 'Nível: ' + fmt(b.fill_percent) + '% da capacidade'), el('span', null, 'Atualizado ' + ago(b.updated)));
      const eta = el('div', 'meta');
      eta.append(el('span', null, b.stale ? 'Aguardando nova leitura' : 'Previsão: ' + b.eta_text));
      card.append(top, bar, meta, eta);
      if (b.alert && !b.stale) card.append(el('div', 'msg', b.alert));
      return card;
    }));
  }
  drawMap(data.basins);

  const box = $('alerts');
  if (!data.alerts.length) {
    box.replaceChildren(el('div', 'empty', 'Nenhum alerta recente.'));
  } else {
    box.replaceChildren(...data.alerts.map(a => {
      const card = el('div', 'alert lv-' + a.severity);
      const top = el('div', 'row');
      top.append(el('span', 'name', a.basin), el('span', 'badge', a.severity_label));
      card.append(top, el('div', 'time', clock(a.issued) + ' · ' + ago(a.issued)), el('p', null, a.message));
      if (a.actions && a.actions.length) {
        card.append(el('div', 'time', 'Ações recomendadas:'));
        const ul = el('ul'); a.actions.forEach(x => ul.append(el('li', null, x))); card.append(ul);
      }
      return card;
    }));
  }
}
function setStatus(ok){
  $('dot').className = 'dot' + (ok ? '' : ' bad');
  $('status').textContent = ok ? 'Atualizado às ' + new Date().toLocaleTimeString('pt-BR') : 'Sem conexão com o servidor';
}
async function refresh(){
  try {
    const r = await fetch('/api/overview');
    if (!r.ok) throw new Error(r.status);
    render(await r.json());
    setStatus(true);
  } catch (e) { setStatus(false); }
}

/* ---------- Assistant (chat) ---------- */
const SUGGESTIONS = ['Quais bacias estão em risco agora?', 'Qual é a bacia mais crítica?', 'Houve algum alerta na última hora?'];
function bubble(cls, text){
  const b = el('div', cls, text);
  $('log').append(b);
  $('log').scrollTop = $('log').scrollHeight;
  return b;
}
async function ask(q){
  $('send').disabled = true; $('q').disabled = true;
  bubble('msg-u', q);
  const wait = bubble('msg-a typing');
  wait.append(el('span'), el('span'), el('span'));
  try {
    const r = await fetch('/ask', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q})});
    if (!r.ok) throw new Error(r.status);
    wait.className = 'msg-a';
    wait.textContent = (await r.json()).answer;
  } catch (e) {
    wait.className = 'msg-a err';
    wait.textContent = 'Não foi possível obter a resposta agora. Tente novamente em instantes.';
  } finally {
    $('send').disabled = false; $('q').disabled = false; $('q').focus();
    $('log').scrollTop = $('log').scrollHeight;
  }
}
$('askform').addEventListener('submit', ev => {
  ev.preventDefault();
  const q = $('q').value.trim();
  if (q) { $('q').value = ''; ask(q); }
});
SUGGESTIONS.forEach(t => {
  const b = el('button', 'chip', t); b.type = 'button';
  b.addEventListener('click', () => ask(t));
  $('chips').append(b);
});
bubble('msg-a', 'Olá! Posso responder perguntas sobre a situação das bacias e os alertas. Escolha uma sugestão abaixo ou escreva a sua.');

initMap();
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
def home():
    return PAGE