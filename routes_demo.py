"""Demo-only UI and rehearsal routes (disable via ENABLE_DEMO_ROUTES=0 in production)."""
import json
import logging
import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

import config
from abdm_client import build_httpx_client
from store import (
    clear_demo_store,
    get_api_logs,
    get_dashboard_min_log_id,
    get_db_connection,
    hit_breakpoint,
    load_all_m1_linked,
    load_all_m1_tokens,
    load_cache,
    now_iso,
    received,
    sent_requests,
)
from webhook_reader import poll_webhook_site, wait_for_callback

log = logging.getLogger("prodoc-demo")

router = APIRouter()


@router.get("/api/abdm/logs", tags=["Audit & Debug"])
async def list_api_audit_logs(limit: int = 50, log_type: str | None = None, patient_id: str | None = None):
    """
    Audit & Debugging Endpoint:
    Returns what ProDoc sent and what ABDM returned, stored persistently in MySQL table `abha_api_logs`.
    """
    logs = get_api_logs(limit=limit, log_type=log_type, patient_id=patient_id)
    # Parse JSON bodies for readability in API response
    formatted = []
    for l in logs:
        req_b = l.get("RequestBody") or ""
        res_b = l.get("ResponseBody") or ""
        try:
            req_b = json.loads(req_b)
        except Exception:
            pass
        try:
            res_b = json.loads(res_b)
        except Exception:
            pass
        formatted.append({
            "id": l.get("Id"),
            "logType": l.get("LogType"),
            "endpoint": l.get("Endpoint"),
            "method": l.get("Method"),
            "requestId": l.get("RequestId"),
            "patientId": l.get("PatientId"),
            "abhaAddress": l.get("AbhaAddress"),
            "requestBody": req_b,
            "responseBody": res_b,
            "httpStatus": l.get("HttpStatus"),
            "executionTimeMs": l.get("ExecutionTimeMs"),
            "timestamp": l.get("Timestamp"),
        })
    return {
        "success": True,
        "total": len(formatted),
        "logs": formatted
    }


@router.get("/callbacks", tags=["Demo"])
async def list_callbacks():
    consents = []
    sent_combined = dict(sent_requests)
    received_combined = list(received)
    audit_logs = []
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM abha_consent_requests ORDER BY CreatedDate DESC LIMIT 10")
            for r in cur.fetchall():
                arts = json.loads(r["ConsentArtefactIds"]) if r["ConsentArtefactIds"] else []
                consents.append({
                    "consentRequestId": r["ConsentRequestId"],
                    "patientId": r["PatientId"],
                    "patientAbhaAddress": r["PatientAbhaAddress"],
                    "status": r["Status"],
                    "consentArtefactIds": arts,
                    "createdDate": r["CreatedDate"],
                    "updatedDate": r["UpdatedDate"]
                })

            min_log_id = get_dashboard_min_log_id()
            cur.execute("""
                SELECT Id, LogType, Endpoint, Method, RequestId, PatientId, AbhaAddress,
                       RequestBody, ResponseBody, HttpStatus, ExecutionTimeMs, Timestamp
                FROM abha_api_logs
                WHERE Id > %s
                  AND Endpoint NOT IN ('/callbacks', '/dashboard', '/inbox', '/api/abdm/inbox', '/api/abdm/logs', '/api/abdm/notifications/inbox', '/reset-demo', '/bridge-url', '/favicon.ico')
                ORDER BY Id DESC LIMIT 40
            """, (min_log_id,))
            db_logs = cur.fetchall()

            known_req_ids = set(sent_combined.keys())
            known_cb_exact = {(c.get("request_id"), c.get("path"), c.get("received_at")) for c in received_combined}
            known_cb_rid_path = {(c.get("request_id"), c.get("path")) for c in received_combined if c.get("request_id")}

            for row in reversed(db_logs):
                ltype = row["LogType"]
                req_b = row["RequestBody"] or ""
                res_b = row["ResponseBody"] or ""
                try:
                    req_json = json.loads(req_b) if req_b else None
                except Exception:
                    req_json = req_b
                try:
                    res_json = json.loads(res_b) if res_b else None
                except Exception:
                    res_json = res_b

                if ltype == "ABDM_OUTBOUND":
                    rid = row["RequestId"] or f"db-{row['Id']}"
                    if rid not in known_req_ids:
                        known_req_ids.add(rid)
                        sent_combined[rid] = {
                            "label": row["Endpoint"].split("/")[-1] or row["Endpoint"],
                            "method": row["Method"],
                            "url": row["Endpoint"],
                            "payload": req_json,
                            "sent_at": row["Timestamp"],
                            "http_status": row["HttpStatus"],
                            "immediate_response": str(res_b)[:400] if res_b else "",
                        }
                elif ltype == "ABDM_CALLBACK":
                    cb_key = (row["RequestId"], row["Endpoint"], row["Timestamp"])
                    rid_path = (row["RequestId"], row["Endpoint"])
                    if cb_key not in known_cb_exact and (not row["RequestId"] or rid_path not in known_cb_rid_path):
                        known_cb_exact.add(cb_key)
                        if row["RequestId"]:
                            known_cb_rid_path.add(rid_path)
                        received_combined.append({
                            "uid": f"db-cb-{row['Id']}",
                            "source": "mysql-callback-log",
                            "path": row["Endpoint"],
                            "method": row["Method"],
                            "request_id": row["RequestId"],
                            "matched_request": "ABDM Callback (DB)",
                            "received_at": row["Timestamp"],
                            "has_link_token": isinstance(req_json, dict) and bool(req_json.get("linkToken")),
                            "abhaAddress": row["AbhaAddress"] or "",
                            "payload": req_json,
                            "listener_confirmation": "I have received this message",
                        })

            received_combined.sort(key=lambda c: str(c.get("received_at") or ""))

            for row in db_logs[:30]:
                req_b = row["RequestBody"] or ""
                res_b = row["ResponseBody"] or ""
                try:
                    req_json = json.loads(req_b) if req_b else None
                except Exception:
                    req_json = req_b
                try:
                    res_json = json.loads(res_b) if res_b else None
                except Exception:
                    res_json = res_b
                audit_logs.append({
                    "id": row["Id"],
                    "logType": row["LogType"],
                    "method": row["Method"],
                    "endpoint": row["Endpoint"],
                    "patientId": row["PatientId"],
                    "abhaAddress": row["AbhaAddress"],
                    "httpStatus": row["HttpStatus"],
                    "executionTimeMs": row["ExecutionTimeMs"],
                    "timestamp": row["Timestamp"],
                    "requestBody": req_json,
                    "responseBody": res_json,
                })
    except Exception:
        pass
    return {
        "bridge_url": config.WEBHOOK_SITE_URL,
        "sent": sent_combined,
        "received": received_combined,
        "link_tokens": load_cache(),
        "consents": consents,
        "audit_logs": audit_logs,
    }


@router.get("/m1-status", tags=["Demo"])
async def m1_status():
    from store import m1_verifications, m1_otp_txns
    return {
        "otp_transactions": m1_otp_txns,
        "active_verifications": m1_verifications,
        "linked_patients": load_all_m1_linked(),
        "verified_patients": list(load_all_m1_tokens().keys()),
    }


@router.get("/link-token/{abha_address}", tags=["Demo"])
async def get_saved_link_token(abha_address: str):
    """Look up the extracted linkToken saved by Python from MySQL."""
    key = abha_address.strip().lower()
    cached = load_cache()
    if key not in cached:
        raise HTTPException(404, "No link token received yet for this ABHA address")
    return cached[key]


@router.post("/poll-now", tags=["Demo"])
async def poll_now():
    new_count = await poll_webhook_site(force=True)
    return {"new_callbacks": new_count, "total_received": len(received)}


@router.post("/reseed-callbacks", tags=["Demo"])
async def reseed_callbacks():
    """Forces sync of all callbacks from webhook.site, clearing seen_uuids."""
    count = await poll_webhook_site(force=True, clear_seen=True)
    return {"status": "OK", "new_callbacks": count, "total_received": len(received)}


@router.post("/simulate", tags=["Demo"])
async def simulate():
    """Safe rehearsal (no ABDM quota used): sends fake on-generate-token callback to webhook.site."""
    if not config.WEBHOOK_SITE_URL:
        raise HTTPException(400, "WEBHOOK_SITE_TOKEN is required for /simulate")

    rid = str(uuid.uuid4())
    demo_abha = config.DEMO_ABHA_ADDRESS or f"demo.{uuid.uuid4().hex[:6]}@{config.CM_ID}"
    sent_requests[rid] = {
        "label": "simulated generate-token",
        "method": "POST",
        "url": config.GENERATE_TOKEN_URL,
        "payload": {"abhaAddress": demo_abha, "name": "Demo User", "yearOfBirth": 1998, "gender": "M"},
        "sent_at": now_iso(),
        "http_status": 202,
    }
    hit_breakpoint("2", "Simulated sending generate-token to ABDM", request_id=rid)
    hit_breakpoint("3", "Simulated immediate HTTP 202 Accepted", request_id=rid)

    fake_callback = {
        "abhaAddress": demo_abha,
        "linkToken": "DEMO." + uuid.uuid4().hex * 2,
        "response": {"requestId": rid},
    }
    sim_url = f"{config.WEBHOOK_SITE_URL}/api/v3/hip/token/on-generate-token"
    async with build_httpx_client(config.POLL_TIMEOUT, url=sim_url) as client:
        await client.post(sim_url, json=fake_callback)

    cb = await wait_for_callback(rid, timeout_sec=config.SIMULATE_WAIT_SECONDS)
    return {
        "simulated_request_id": rid,
        "callback_read": bool(cb),
        "saved_link_token": load_cache().get(demo_abha),
    }


@router.post("/reset-demo", tags=["Demo"])
async def reset_demo():
    clear_demo_store()
    return {"reset": True}


@router.get("/bridge-url", tags=["Demo"])
async def get_bridge_url():
    """Returns configured webhook bridge URL for quick copying."""
    return {
        "bridge_url": config.WEBHOOK_SITE_URL,
        "webhook_token": config.WEBHOOK_SITE_TOKEN,
        "bridge_endpoint": config.BRIDGE_URL_ENDPOINT,
    }


@router.get("/dashboard", response_class=HTMLResponse, tags=["Demo"])
async def dashboard():
    bridge_url = config.WEBHOOK_SITE_URL
    html = """<!doctype html><html><head><meta charset="utf-8">
<title>ABDM M2: Generate Link Token</title>
<style>
 *{box-sizing:border-box}
 body{font-family:system-ui,Segoe UI,sans-serif;margin:22px;background:#f4f6f9;color:#1e293b}
 h1{margin:0 0 4px} .sub{color:#64748b;font-size:13px;margin-bottom:14px}
 .flow{display:flex;align-items:center;flex-wrap:wrap;gap:6px;background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:12px;margin-bottom:14px;font-size:13px}
 .box{background:#eff6ff;border:1px solid #93c5fd;border-radius:6px;padding:6px 10px}
 .ar{color:#94a3b8;font-weight:700}
 .panel{background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:14px;margin-bottom:14px}
 .form-row{display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin-bottom:10px}
 label{font-size:11px;font-weight:700;color:#475569;display:flex;flex-direction:column;gap:3px}
 input,select{padding:7px 9px;border:1px solid #cbd5e1;border-radius:6px;font-size:13px;min-width:130px}
 .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
 .btn{background:#1d4ed8;color:#fff;border:none;padding:8px 14px;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
 .btn.green{background:#15803d} .btn.gray{background:#475569} .btn.copy{background:#0891b2}
 .btn:disabled{opacity:.5;cursor:wait}
 .cols{display:grid;grid-template-columns:1fr 1fr;gap:14px}
 @media(max-width:900px){.cols{grid-template-columns:1fr}}
 .card{background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:10px;margin-bottom:10px}
 .badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:#dbeafe;color:#1e40af}
 .ok{background:#dcfce7;color:#166534} .err{background:#fee2e2;color:#991b1b} .tok{background:#fffbeb;border-color:#f59e0b}
 pre{background:#0f172a;color:#e2e8f0;padding:8px;border-radius:6px;overflow:auto;font-size:11px;white-space:pre-wrap;word-break:break-all;margin:6px 0 0}
 small{color:#64748b}
 .bridge-box{display:flex;align-items:center;gap:8px;flex-wrap:wrap;background:#f8fafc;border:1px solid #e2e8f0;padding:10px;border-radius:8px;margin-bottom:12px}
</style></head><body>
<h1>ABDM M2: Generate Link Token</h1>
<p class="sub">Auto-refreshes every 2s &nbsp;|&nbsp; <a href="/docs" target="_blank">Swagger /docs</a> &nbsp;|&nbsp; <a href="/callbacks" target="_blank">Raw JSON</a></p>

<div class="flow">
  <div class="box">1. Postman sends Link Token API<br><small>ABDM replies HTTP 202</small></div><span class="ar">--&gt;</span>
  <div class="box">2. ABDM posts callback to webhook.site<br><small>Contains linkToken + requestId</small></div><span class="ar">--&gt;</span>
  <div class="box">3. Python polls &amp; parses webhook<br><small>Matches REQUEST-ID &amp; extracts linkToken</small></div><span class="ar">--&gt;</span>
  <div class="box">4. Shown live below<br><small>Yellow card + full JSON</small></div>
</div>

<div style="background:#f8fafc; padding:12px 16px; border-radius:8px; margin-bottom:14px; border:1px solid #cbd5e1; display:flex; gap:10px; align-items:center; flex-wrap:wrap">
  <span style="font-weight:bold; font-size:13px; color:#1e293b">🌐 Active ABDM Bridge URL:</span>
  <input type="text" id="customBridgeInput" value="__BRIDGE_URL__" placeholder="https://your-bridge-domain" style="padding:8px 12px; border:1px solid #94a3b8; border-radius:6px; font-size:13px; width:380px; font-family:monospace; background:#fff" />
  <button class="btn green" style="background:#15803d; color:#fff" onclick="registerBridgeCustom(this)">Register Bridge URL</button>
  <button class="btn copy" onclick="copyBridgeUrl(this)">📋 Copy</button>
  <button class="btn gray" id="pauseBtn" style="background:#475569; color:#fff" onclick="togglePause(this)">⏸️ Pause Refresh</button>
  <button class="btn gray" style="background:#dc2626; color:#fff" onclick="clearViewAll(this)">🗑️ Clear View (Delete All)</button>
</div>
<div id="msg" style="display:none;margin-bottom:14px;padding:8px 10px;border-radius:6px;font-size:12px"></div>

<div id="consents"></div>
<div id="tok"></div>

<div class="cols">
 <div><h2>1. Requests sent to ABDM</h2><div id="sent"></div></div>
 <div><h2>2. Webhook &amp; Ngrok responses received</h2><div id="recv"></div></div>
</div>

<div style="margin-top:16px">
  <h2>3. All Live Incoming Requests &amp; Responses (Ngrok / Postman / ProDoc)</h2>
  <div id="auditLogs"></div>
</div>

<script>
let BRIDGE_URL = "__BRIDGE_URL__";
let lastSnap = "";
let isPaused = false;
let isPointerDown = false;
let lastUserScrollAt = 0;

document.addEventListener('mousedown', () => { isPointerDown = true; });
document.addEventListener('mouseup', () => { isPointerDown = false; });
document.addEventListener('scroll', () => { lastUserScrollAt = Date.now(); }, true);

function togglePause(btn){
  isPaused = !isPaused;
  btn.innerHTML = isPaused ? '▶️ Resume Live' : '⏸️ Pause Refresh';
  btn.style.background = isPaused ? '#d97706' : '#475569';
  if(!isPaused) load(true);
}

const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
function fmtIST(ts){
  if(!ts) return '-';
  try{
    const d=new Date(ts);
    if(isNaN(d.getTime())) return esc(ts);
    const ist=d.toLocaleString('en-IN',{timeZone:'Asia/Kolkata',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:true});
    return `<b>${ist} IST</b> <span style="color:#94a3b8">(${esc(ts)})</span>`;
  }catch(e){ return esc(ts); }
}

function fallbackCopy(text){
  const ta=document.createElement('textarea');
  ta.value=text;
  ta.style.position='fixed';
  ta.style.left='-9999px';
  document.body.appendChild(ta);
  ta.select();
  try{ document.execCommand('copy'); }catch(e){}
  document.body.removeChild(ta);
}

function copyBridgeUrl(btn){
  const inp = document.getElementById('customBridgeInput');
  const val = (inp && inp.value.trim()) || BRIDGE_URL;
  const orig = btn.innerHTML;
  const done=()=>{
    btn.innerHTML='✅ Copied!';
    const oldBg=btn.style.background;
    btn.style.background='#15803d';
    setTimeout(()=>{ btn.innerHTML=orig; btn.style.background=oldBg; }, 2000);
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(val).then(done).catch(()=>{ fallbackCopy(val); done(); });
  }else{
    fallbackCopy(val);
    done();
  }
}
function copyTextVal(btn, val){
  const orig = btn.innerHTML;
  const done=()=>{
    btn.innerHTML='✅ Copied!';
    const oldBg=btn.style.background;
    btn.style.background='#15803d';
    setTimeout(()=>{ btn.innerHTML=orig; btn.style.background=oldBg; }, 2000);
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(val).then(done).catch(()=>{ fallbackCopy(val); done(); });
  }else{
    fallbackCopy(val);
    done();
  }
}
function copyPreJson(btn, preSelector='pre'){
  const card = btn.closest('.card') || btn.parentElement;
  const pre = card ? card.querySelector(preSelector) : null;
  if(pre){
    const raw = (pre.textContent || pre.innerText || '').replace(/^(REQ|RES):\\s*/,'');
    copyTextVal(btn, raw);
  }
}
function showMsg(ok,text){
  const m=document.getElementById('msg');
  m.style.display='block';
  m.style.background=ok?'#dcfce7':'#fee2e2';
  m.textContent=text;
}
async function registerBridgeCustom(btn){
  const inp = (document.getElementById('customBridgeInput')||{}).value;
  const val = inp ? inp.trim() : '';
  const body = val ? { url: val } : null;
  await callApi('/register-bridge', btn, body);
}
async function clearViewAll(btn){
  await callApi('/reset-demo', btn);
  lastSnap = "";
  ['consents','tok','sent','recv','auditLogs'].forEach(id=>{
    const el=document.getElementById(id);
    if(el) el.innerHTML='';
  });
  await load(true);
}
async function callApi(url,btn,bodyObj=null){
  const t=btn.textContent; btn.disabled=true; btn.textContent='Working...';
  try{
    const opts={method:'POST'};
    if(bodyObj){opts.headers={'Content-Type':'application/json'}; opts.body=JSON.stringify(bodyObj);}
    const r=await fetch(url,opts);
    const d=await r.json();
    showMsg(r.ok, url+' -> HTTP '+r.status+' | '+JSON.stringify(d).slice(0,220));
    lastSnap = "";
    await load(true);
  }catch(e){ showMsg(false,'Error: '+e); }
  finally{ btn.disabled=false; btn.textContent=t; }
}

// Reconcile cards by key so existing cards & <pre> scrollbars are NEVER destroyed!
function reconcileCards(container, items, getKey, getHash, renderCardHtml, emptyHtml){
  if(!container) return;
  if(!items || items.length === 0){
    if(container.getAttribute('data-empty') !== '1'){
      container.innerHTML = emptyHtml;
      container.setAttribute('data-empty', '1');
    }
    return;
  }
  if(container.getAttribute('data-empty') === '1'){
    container.innerHTML = '';
    container.removeAttribute('data-empty');
  }
  const existingMap = new Map();
  Array.from(container.children).forEach(el => {
    const k = el.getAttribute('data-card-key');
    if(k) existingMap.set(k, el);
    else container.removeChild(el);
  });

  const desiredKeys = new Set();
  const orderedNodes = [];
  for(const item of items){
    const key = String(getKey(item));
    const hash = String(getHash(item));
    desiredKeys.add(key);
    let node = existingMap.get(key);
    if(node && node.getAttribute('data-card-hash') === hash){
      orderedNodes.push(node);
    } else {
      const tmp = document.createElement('div');
      tmp.innerHTML = renderCardHtml(item).trim();
      const newNode = tmp.firstElementChild;
      if(newNode){
        newNode.setAttribute('data-card-key', key);
        newNode.setAttribute('data-card-hash', hash);
        if(node){
          // Preserve pre scrollTop when replacing changed card
          const oldPres = node.querySelectorAll('pre');
          const newPres = newNode.querySelectorAll('pre');
          oldPres.forEach((op, idx) => {
            if(newPres[idx] && op.scrollTop > 0) newPres[idx].dataset.restoreScroll = op.scrollTop;
          });
          container.replaceChild(newNode, node);
          newNode.querySelectorAll('pre').forEach(np => {
            if(np.dataset.restoreScroll) np.scrollTop = Number(np.dataset.restoreScroll);
          });
        }
        orderedNodes.push(newNode);
      }
    }
  }
  existingMap.forEach((el, k) => {
    if(!desiredKeys.has(k) && el.parentNode === container){
      container.removeChild(el);
    }
  });
  // Insert only missing/reordered nodes without touching already-ordered nodes
  let refNode = container.firstElementChild;
  for(const node of orderedNodes){
    if(node.parentNode !== container){
      container.insertBefore(node, refNode);
    } else if(node !== refNode){
      container.insertBefore(node, refNode);
    } else {
      refNode = refNode ? refNode.nextElementSibling : null;
    }
  }
}

async function load(force=false){
  try{
    if(!force && (isPaused || isPointerDown || (Date.now() - lastUserScrollAt < 2500))){
      return; // Never interrupt active user scrolling or scrollbar drag!
    }
    const d=await (await fetch('/callbacks?_t=' + Date.now(), {cache:'no-store'})).json();
    if(d.bridge_url && d.bridge_url !== BRIDGE_URL){
      BRIDGE_URL = d.bridge_url;
      const inp = document.getElementById('customBridgeInput');
      if(inp && document.activeElement !== inp) inp.value = BRIDGE_URL;
    }

    const snap = JSON.stringify(d);
    if(!force && snap === lastSnap) return;
    lastSnap = snap;

    const winX = window.scrollX || window.pageXOffset || 0;
    const winY = window.scrollY || window.pageYOffset || 0;

    reconcileCards(
      document.getElementById('consents'),
      d.consents || [],
      c => 'consent_' + c.consentRequestId,
      c => JSON.stringify(c),
      c => `<div class="card" style="border-left: 5px solid ${c.status==='GRANTED'?'#16a34a':'#f59e0b'}; margin-bottom:8px; padding:10px 14px">
        <span class="badge ${c.status==='GRANTED'?'ok':'tok'}" style="float:right; font-size:12px; padding:3px 10px">${esc(c.status)}</span>
        <b>📋 Consent Request: ${esc(c.consentRequestId)}</b> &nbsp;|&nbsp; <b>Patient: ${esc(c.patientAbhaAddress)}</b><br>
        <small>Created: ${fmtIST(c.createdDate)} &nbsp;|&nbsp; 
        <b>Consent Artefact ID:</b> ${c.consentArtefactIds&&c.consentArtefactIds.length ? '<span style="color:#16a34a;font-weight:bold">✅ '+esc(c.consentArtefactIds.join(', '))+'</span>' : '<span style="color:#d97706"><i>⏳ Pending Patient Approval on ABHA App...</i></span>'}</small>
      </div>`,
      ''
    );

    reconcileCards(
      document.getElementById('tok'),
      Object.entries(d.link_tokens || {}),
      ([a, t]) => 'tok_' + a,
      ([a, t]) => JSON.stringify(t),
      ([a, t]) => `<div class="card tok">
        <button class="btn copy" style="float:right;padding:3px 8px;font-size:11px" onclick="copyPreJson(this)">📋 Copy Token</button>
        <b>Link token received for ${esc(a)}</b><br>
        <small>request_id: ${esc(t.request_id)} | ${fmtIST(t.received_at)}</small>
        <pre>${esc(t.linkToken)}</pre></div>`,
      ''
    );

    reconcileCards(
      document.getElementById('sent'),
      Object.entries(d.sent || {}).reverse(),
      ([id, r]) => 'sent_' + id,
      ([id, r]) => JSON.stringify(r),
      ([id, r]) => {
        const ok = r.http_status >= 200 && r.http_status < 300;
        const isBridge = r.label === 'register-bridge' || (r.payload && r.payload.url);
        return `<div class="card">
          <div style="float:right;display:flex;gap:4px">
            ${r.payload ? `<button class="btn copy" style="padding:3px 8px;font-size:11px" onclick="copyPreJson(this)">📋 Copy</button>` : ''}
            ${isBridge ? `<button class="btn copy" style="padding:3px 8px;font-size:11px" onclick="copyBridgeUrl(this)">📋 Copy Bridge URL</button>` : ''}
          </div>
          <b>${esc(r.label)}</b> <span class="badge ${ok?'ok':'err'}">HTTP ${esc(r.http_status??'...')}</span><br>
          <small>${esc(r.method)} ${esc(r.url)}<br>request_id: ${esc(id)}<br>${fmtIST(r.sent_at)}</small>
          ${r.payload?`<pre style="max-height:220px;overflow:auto">${esc(JSON.stringify(r.payload,null,2))}</pre>`:''}
          ${r.immediate_response?`<pre style="max-height:140px;overflow:auto">${esc(r.immediate_response)}</pre>`:''}</div>`;
      },
      '<small>none yet</small>'
    );

    reconcileCards(
      document.getElementById('recv'),
      (d.received || []).slice().reverse(),
      c => 'recv_' + (c.uid || (c.path + '_' + c.received_at + '_' + c.request_id)),
      c => JSON.stringify(c),
      c => `<div class="card" style="border-left: 4px solid #0284c7">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px; flex-wrap:wrap; gap:4px">
          <b>${esc(c.method||'POST')} ${esc(c.path)}</b>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            <button class="btn copy" style="padding:3px 8px;font-size:11px" onclick="copyPreJson(this)">📋 Copy Webhook Response</button>
            <span class="badge ok" style="background:#15803d;color:#fff" title="Senior Requirement 3: Listener confirmed">🔔 ${esc(c.listener_confirmation || 'I have received this message')}</span>
            <span class="badge ${c.matched_request?'ok':'tok'}">${esc(c.matched_request || 'incoming callback')}</span>
            ${c.has_link_token?'<span class="badge ok">linkToken</span>':''}
            ${(c.payload&&c.payload.status)?'<span class="badge ok">'+esc(c.payload.status)+'</span>':''}
            ${c.payload&&c.payload.error?'<span class="badge err">error</span>':''}
          </div>
        </div>
        <small><b>Received:</b> ${fmtIST(c.received_at)} | <b>Request ID:</b> <code>${esc(c.request_id??'-')}</code></small><br>
        ${c.abhaAddress ? `<small><b>ABHA Address:</b> ${esc(c.abhaAddress)}</small><br>` : ''}
        <pre style="margin-top:6px;max-height:220px;overflow:auto">${esc(JSON.stringify(c.payload,null,2))}</pre>
      </div>`,
      '<small style="color:#64748b;font-style:italic">⏳ Waiting for ABDM / Ngrok callbacks...</small>'
    );

    reconcileCards(
      document.getElementById('auditLogs'),
      d.audit_logs || [],
      l => 'aud_' + l.id,
      l => JSON.stringify(l),
      l => {
        const ok = l.httpStatus >= 200 && l.httpStatus < 300;
        return `<div class="card" style="border-left: 4px solid ${l.logType==='ABDM_CALLBACK'?'#0284c7':(l.logType==='ABDM_OUTBOUND'?'#7c3aed':'#15803d')}">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:4px">
            <div>
              <span class="badge ${l.logType==='ABDM_CALLBACK'?'ok':''}">${esc(l.logType)}</span>
              <b>${esc(l.method)} ${esc(l.endpoint)}</b>
              <span class="badge ${ok?'ok':'err'}">HTTP ${esc(l.httpStatus??'-')}</span>
              ${l.patientId ? `<span class="badge">Patient: ${esc(l.patientId)}</span>` : ''}
            </div>
            <div style="display:flex; gap:6px; align-items:center">
              ${l.requestBody ? `<button class="btn copy" style="padding:3px 8px;font-size:11px" onclick="copyPreJson(this,'pre.req-pre')">📋 Copy Request</button>` : ''}
              ${l.responseBody ? `<button class="btn copy" style="padding:3px 8px;font-size:11px;background:#0f766e" onclick="copyPreJson(this,'pre.res-pre')">📋 Copy Response</button>` : ''}
            </div>
          </div>
          <small><b>Time (IST):</b> ${fmtIST(l.timestamp)} ${l.executionTimeMs ? `| <b>Duration:</b> ${esc(l.executionTimeMs)} ms` : ''}</small>
          ${l.requestBody ? `<pre class="req-pre" style="max-height:180px;overflow:auto">REQ: ${esc(typeof l.requestBody==='string'?l.requestBody:JSON.stringify(l.requestBody,null,2))}</pre>` : ''}
          ${l.responseBody ? `<pre class="res-pre" style="max-height:180px;overflow:auto">RES: ${esc(typeof l.responseBody==='string'?l.responseBody:JSON.stringify(l.responseBody,null,2))}</pre>` : ''}
        </div>`;
      },
      '<small>No API logs recorded yet.</small>'
    );

    window.scrollTo(winX, winY);
  }catch(e){ console.error('Dashboard load error:', e); }
}
load(true);setInterval(()=>load(false),__DASHBOARD_REFRESH_MS__);
</script></body></html>"""
    return html.replace("__BRIDGE_URL__", bridge_url).replace("__DASHBOARD_REFRESH_MS__", str(config.DASHBOARD_REFRESH_INTERVAL_MS))


