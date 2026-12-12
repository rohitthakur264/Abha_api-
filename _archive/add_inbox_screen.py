import os

with open("routes_demo.py", "r", encoding="utf-8") as f:
    content = f.read()

inbox_code = '''

# ==============================================================================
# ProDoc ABDM Live Notification Center & Pending Request Inbox (UI + API)
# ==============================================================================

@router.get("/api/abdm/notifications/inbox", tags=["ProDoc Inbox"])
async def get_notifications_inbox():
    """
    Returns structured pending requests and incoming webhook data for ProDoc HMIS (VB.NET).
    Provides table-ready data for DataGridView in frmABDMNotifications.
    """
    pending = []
    completed = []
    
    # 1. Fetch Consent Requests from MySQL
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT c.ConsentRequestId, c.PatientId, c.PatientAbhaAddress, c.Status, 
                       c.ConsentArtefactIds, c.CreatedDate, c.UpdatedDate,
                       p.PatientName
                FROM abha_consent_requests c
                LEFT JOIN abha_patient_mapping p ON c.PatientId = p.PatientId
                ORDER BY c.UpdatedDate DESC, c.CreatedDate DESC LIMIT 50
            """)
            for r in cur.fetchall():
                is_pending = (r["Status"] == "REQUESTED")
                arts = json.loads(r["ConsentArtefactIds"]) if r["ConsentArtefactIds"] else []
                item = {
                    "id": r["ConsentRequestId"],
                    "timestamp": r["UpdatedDate"] or r["CreatedDate"],
                    "category": "CONSENT_REQUEST",
                    "title": "Patient Consent Request" if not is_pending else "Consent Awaiting Patient Approval",
                    "patientId": r["PatientId"],
                    "patientName": r.get("PatientName") or "Patient",
                    "abhaAddress": r["PatientAbhaAddress"],
                    "status": r["Status"],
                    "isPending": is_pending,
                    "artefacts": arts,
                    "summary": f"Consent request for {r['PatientAbhaAddress']} ({r['Status']})",
                    "actionHint": "Awaiting citizen approval on ABHA Mobile App" if is_pending else "Consent Granted. Ready for Records Fetch"
                }
                if is_pending:
                    pending.append(item)
                else:
                    completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error querying consents: %s", exc)

    # 2. Fetch Health Info Transfers from MySQL
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT TransactionId, PatientId, ConsentArtefactId, Status, RecordCount, ReceivedAt, CreatedDate
                FROM abha_health_information_transfers
                ORDER BY CreatedDate DESC LIMIT 30
            """)
            for r in cur.fetchall():
                is_pending = (r["Status"] in ("REQUESTED", "IN_PROGRESS"))
                item = {
                    "id": r["TransactionId"],
                    "timestamp": r["ReceivedAt"] or r["CreatedDate"],
                    "category": "HEALTH_DATA_TRANSFER",
                    "title": "Health Records Transfer",
                    "patientId": r["PatientId"],
                    "patientName": f"Patient {r['PatientId']}",
                    "abhaAddress": "",
                    "status": r["Status"],
                    "isPending": is_pending,
                    "recordCount": r.get("RecordCount", 0),
                    "summary": f"Health record transfer session {r['TransactionId']} ({r['Status']})",
                    "actionHint": "Encrypted FHIR transfer in progress" if is_pending else f"Delivered {r.get('RecordCount', 0)} Records"
                }
                if is_pending:
                    pending.append(item)
                else:
                    completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error querying transfers: %s", exc)

    # 3. Format incoming webhook events
    from webhook_reader import received
    incoming_feed = []
    for c in reversed(received[-40:]):
        path = c.get("path", "")
        method = c.get("method", "POST")
        cat = "WEBHOOK_EVENT"
        if "consent" in path:
            cat = "CONSENT_CALLBACK"
        elif "care-context" in path or "carecontext" in path:
            cat = "CARE_CONTEXT_CALLBACK"
        elif "health-information" in path or "data" in path:
            cat = "DATA_FLOW_CALLBACK"

        incoming_feed.append({
            "requestId": c.get("request_id") or "-",
            "timestamp": c.get("received_at") or "",
            "method": method,
            "path": path,
            "category": cat,
            "matchedRequest": c.get("matched_request") or "Incoming ABDM Webhook",
            "listenerConfirmation": c.get("listener_confirmation") or "I have received this message",
            "abhaAddress": c.get("abhaAddress") or "",
            "payload": c.get("payload")
        })

    return {
        "summary": {
            "totalPending": len(pending),
            "totalCompleted": len(completed),
            "totalReceivedCallbacks": len(received),
            "timestamp": now_iso()
        },
        "pendingRequests": pending,
        "completedRequests": completed,
        "incomingWebhookFeed": incoming_feed
    }


@router.get("/inbox", response_class=HTMLResponse, tags=["ProDoc Inbox"])
@router.get("/api/abdm/inbox", response_class=HTMLResponse, tags=["ProDoc Inbox"])
async def get_inbox_ui():
    """
    Renders the dedicated hospital screen for ProDoc HMIS.
    Can be embedded inside ProDoc WinForms using WebView2/WebBrowser or opened in browser.
    """
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>ProDoc ABDM Notification Center</title>
<style>
  :root {
    --primary: #0F4C81;
    --primary-light: #EFF6FF;
    --success: #15803d;
    --warning: #b45309;
    --danger: #b91c1c;
    --dark: #0f172a;
    --border: #e2e8f0;
  }
  * { box-sizing: border-box; margin:0; padding:0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background: #f1f5f9; color: #1e293b; padding: 16px; }
  
  .header {
    background: #fff;
    padding: 16px 20px;
    border-radius: 10px;
    border: 1px solid var(--border);
    margin-bottom: 16px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.05);
  }
  .title-area h1 { font-size: 20px; color: var(--primary); font-weight: 700; display:flex; align-items:center; gap:8px; }
  .title-area p { font-size: 13px; color: #64748b; margin-top: 2px; }
  
  .badge-live {
    background: #dcfce7;
    color: #15803d;
    padding: 6px 12px;
    border-radius: 20px;
    font-size: 12px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    border: 1px solid #bbf7d0;
  }
  .dot { width: 8px; height: 8px; background: #16a34a; border-radius: 50%; animation: pulse 1.5s infinite; }
  @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }

  .stats-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .stat-card {
    background: #fff;
    padding: 14px 18px;
    border-radius: 8px;
    border: 1px solid var(--border);
    box-shadow: 0 1px 2px rgba(0,0,0,0.03);
  }
  .stat-card.warn { border-left: 4px solid #f59e0b; }
  .stat-card.green { border-left: 4px solid #10b981; }
  .stat-card.blue { border-left: 4px solid #3b82f6; }
  .stat-card.purple { border-left: 4px solid #8b5cf6; }
  .stat-num { font-size: 24px; font-weight: 800; color: var(--dark); }
  .stat-label { font-size: 12px; color: #64748b; font-weight: 500; text-transform: uppercase; letter-spacing: 0.5px; }

  .tabs-bar {
    display: flex;
    gap: 8px;
    margin-bottom: 14px;
    border-bottom: 2px solid #cbd5e1;
    padding-bottom: 2px;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
  }
  .tab-btn {
    padding: 8px 16px;
    background: none;
    border: none;
    font-size: 14px;
    font-weight: 600;
    color: #64748b;
    cursor: pointer;
    border-radius: 6px 6px 0 0;
  }
  .tab-btn.active {
    color: var(--primary);
    border-bottom: 3px solid var(--primary);
    background: #fff;
  }
  .tab-count {
    background: #e2e8f0;
    padding: 2px 7px;
    border-radius: 12px;
    font-size: 11px;
    margin-left: 4px;
  }
  .tab-btn.active .tab-count { background: var(--primary-light); color: var(--primary); }

  .filter-input {
    padding: 6px 12px;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    font-size: 12px;
    width: 220px;
  }

  .content-section { display: none; }
  .content-section.active { display: block; }

  .item-card {
    background: #fff;
    border-radius: 8px;
    border: 1px solid var(--border);
    padding: 14px 16px;
    margin-bottom: 10px;
    transition: all 0.2s;
    box-shadow: 0 1px 2px rgba(0,0,0,0.03);
  }
  .item-card:hover { border-color: #94a3b8; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.06); }
  .item-card.pending { border-left: 5px solid #f59e0b; }
  .item-card.completed { border-left: 5px solid #16a34a; }
  .item-card.feed { border-left: 5px solid #0284c7; }

  .item-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    margin-bottom: 6px;
    flex-wrap: wrap;
    gap: 6px;
  }
  .item-title { font-size: 15px; font-weight: 700; color: #1e293b; }
  .item-meta { font-size: 12px; color: #64748b; }
  .badge {
    padding: 3px 8px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 700;
    display: inline-block;
  }
  .badge.pending { background: #fef3c7; color: #b45309; }
  .badge.success { background: #dcfce7; color: #15803d; }
  .badge.blue { background: #e0f2fe; color: #0369a1; }
  
  .details-box {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 6px;
    padding: 8px 12px;
    margin-top: 8px;
    font-size: 12px;
  }
  pre.json-view {
    background: #0f172a;
    color: #e2e8f0;
    padding: 10px 12px;
    border-radius: 6px;
    font-size: 11px;
    font-family: Consolas, monospace;
    overflow-x: auto;
    max-height: 220px;
    margin-top: 8px;
  }
  .toggle-btn {
    background: none;
    border: none;
    color: #0284c7;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    margin-top: 6px;
    display: inline-block;
  }
  .toggle-btn:hover { text-decoration: underline; }

  .empty-state {
    text-align: center;
    padding: 40px 20px;
    background: #fff;
    border-radius: 8px;
    border: 1px dashed #cbd5e1;
    color: #64748b;
  }
</style>
</head>
<body>

<div class="header">
  <div class="title-area">
    <h1>🏥 ProDoc HMIS ↔ ABDM Notification Center</h1>
    <p>Facility: <b>Your Healthcare Facility (&lt;HIP_ID&gt;)</b> | Middleware: <b>Python Event-Driven (Zero Polling)</b></p>
  </div>
  <div style="display:flex; gap:10px; align-items:center">
    <div class="badge-live"><div class="dot"></div> WEBHOOK LIVE</div>
    <button onclick="refreshData()" style="padding:6px 14px; background:var(--primary); color:#fff; border:none; border-radius:6px; font-size:12px; font-weight:600; cursor:pointer">🔄 Refresh</button>
  </div>
</div>

<div class="stats-grid">
  <div class="stat-card warn">
    <div class="stat-num" id="statPending">0</div>
    <div class="stat-label">⏳ Pending Actions</div>
  </div>
  <div class="stat-card green">
    <div class="stat-num" id="statCompleted">0</div>
    <div class="stat-label">✅ Granted & Linked</div>
  </div>
  <div class="stat-card blue">
    <div class="stat-num" id="statFeed">0</div>
    <div class="stat-label">📥 Webhook Callbacks</div>
  </div>
  <div class="stat-card purple">
    <div class="stat-num">100%</div>
    <div class="stat-label">⚡ System Latency (0 Polling)</div>
  </div>
</div>

<div class="tabs-bar">
  <div>
    <button class="tab-btn active" onclick="switchTab('pendingTab', this)">⏳ Pending Requests <span class="tab-count" id="countPendingTab">0</span></button>
    <button class="tab-btn" onclick="switchTab('feedTab', this)">📥 Live Webhook Data Feed <span class="tab-count" id="countFeedTab">0</span></button>
    <button class="tab-btn" onclick="switchTab('completedTab', this)">✅ Completed / Granted <span class="tab-count" id="countCompletedTab">0</span></button>
  </div>
  <div>
    <input type="text" id="searchInput" class="filter-input" placeholder="🔍 Search patient, ABHA, ref..." onkeyup="filterItems()"/>
  </div>
</div>

<!-- Tab 1: Pending -->
<div id="pendingTab" class="content-section active">
  <div id="pendingList"></div>
</div>

<!-- Tab 2: Live Feed -->
<div id="feedTab" class="content-section">
  <div id="feedList"></div>
</div>

<!-- Tab 3: Completed -->
<div id="completedTab" class="content-section">
  <div id="completedList"></div>
</div>

<script>
let globalData = null;

function esc(s){ return String(s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }

function switchTab(tabId, btn){
  document.querySelectorAll('.tab-btn').forEach(b=>b.classList.remove('active'));
  document.querySelectorAll('.content-section').forEach(s=>s.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById(tabId).classList.add('active');
}

function toggleJson(id){
  const el = document.getElementById(id);
  if(el) el.style.display = (el.style.display==='none'?'block':'none');
}

async function refreshData(){
  try {
    const res = await fetch('/api/abdm/notifications/inbox');
    globalData = await res.json();
    renderData();
  } catch(e) {
    console.error("Error refreshing inbox:", e);
  }
}

function renderData(){
  if(!globalData) return;
  const d = globalData;
  const sum = d.summary || {};

  document.getElementById('statPending').textContent = sum.totalPending || 0;
  document.getElementById('statCompleted').textContent = sum.totalCompleted || 0;
  document.getElementById('statFeed').textContent = sum.totalReceivedCallbacks || 0;

  document.getElementById('countPendingTab').textContent = (d.pendingRequests||[]).length;
  document.getElementById('countFeedTab').textContent = (d.incomingWebhookFeed||[]).length;
  document.getElementById('countCompletedTab').textContent = (d.completedRequests||[]).length;

  // 1. Render Pending
  const pList = document.getElementById('pendingList');
  if((d.pendingRequests||[]).length === 0){
    pList.innerHTML = `<div class="empty-state"><h3>🎉 Zero Pending Action Items!</h3><p style="margin-top:4px">All incoming patient consent requests and care context transfers are fully processed.</p></div>`;
  } else {
    pList.innerHTML = d.pendingRequests.map((p, idx)=>`
      <div class="item-card pending search-target">
        <div class="item-header">
          <div>
            <div class="item-title">⚠️ ${esc(p.title)}</div>
            <div class="item-meta">Patient: <b>${esc(p.patientName)}</b> (ID: <code>${esc(p.patientId)}</code>) | ABHA: <b>${esc(p.abhaAddress)}</b></div>
          </div>
          <div>
            <span class="badge pending">${esc(p.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Summary:</b> ${esc(p.summary)}<br>
          <span style="color:#b45309"><b>Action Required:</b> ${esc(p.actionHint)}</span>
          <div style="font-size:11px; color:#64748b; margin-top:4px">Request ID: <code>${esc(p.id)}</code> | Timestamp: ${esc(p.timestamp)}</div>
        </div>
      </div>
    `).join('');
  }

  // 2. Render Webhook Feed
  const fList = document.getElementById('feedList');
  if((d.incomingWebhookFeed||[]).length === 0){
    fList.innerHTML = `<div class="empty-state"><h3>⏳ Waiting for Webhook Calls...</h3><p style="margin-top:4px">Incoming ABDM Gateway callbacks will appear here in real time.</p></div>`;
  } else {
    fList.innerHTML = d.incomingWebhookFeed.map((f, idx)=>`
      <div class="item-card feed search-target">
        <div class="item-header">
          <div>
            <div class="item-title">📥 ${esc(f.method)} <code>${esc(f.path)}</code></div>
            <div class="item-meta">Received: <b>${esc(f.timestamp)}</b> | Request ID: <code>${esc(f.requestId)}</code></div>
          </div>
          <div>
            <span class="badge success">🔔 ${esc(f.listenerConfirmation)}</span>
            <span class="badge blue">${esc(f.matchedRequest)}</span>
          </div>
        </div>
        ${f.abhaAddress ? `<div style="font-size:12px; margin-top:2px"><b>ABHA Address:</b> ${esc(f.abhaAddress)}</div>` : ''}
        <button class="toggle-btn" onclick="toggleJson('json_feed_${idx}')">👁️ View Raw Webhook JSON</button>
        <pre id="json_feed_${idx}" class="json-view" style="display:none">${esc(JSON.stringify(f.payload, null, 2))}</pre>
      </div>
    `).join('');
  }

  // 3. Render Completed
  const cList = document.getElementById('completedList');
  if((d.completedRequests||[]).length === 0){
    cList.innerHTML = `<div class="empty-state"><h3>No completed history yet</h3></div>`;
  } else {
    cList.innerHTML = d.completedRequests.map((c, idx)=>`
      <div class="item-card completed search-target">
        <div class="item-header">
          <div>
            <div class="item-title">✅ ${esc(c.title)}</div>
            <div class="item-meta">Patient: <b>${esc(c.patientName)}</b> (ID: <code>${esc(c.patientId)}</code>) | ABHA: <b>${esc(c.abhaAddress)}</b></div>
          </div>
          <div>
            <span class="badge success">${esc(c.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Details:</b> ${esc(c.summary)}<br>
          <span style="color:#15803d"><b>Status:</b> ${esc(c.actionHint)}</span>
          ${c.artefacts&&c.artefacts.length ? `<br><b>Artefact ID(s):</b> <code>${esc(c.artefacts.join(', '))}</code>` : ''}
          <div style="font-size:11px; color:#64748b; margin-top:4px">ID: <code>${esc(c.id)}</code> | Updated: ${esc(c.timestamp)}</div>
        </div>
      </div>
    `).join('');
  }
}

function filterItems(){
  const query = (document.getElementById('searchInput').value||'').toLowerCase();
  document.querySelectorAll('.search-target').forEach(el=>{
    const txt = el.innerText.toLowerCase();
    el.style.display = txt.includes(query) ? 'block' : 'none';
  });
}

refreshData();
setInterval(refreshData, 2000);
</script>
</body>
</html>"""
    return html

'''

content += inbox_code

with open("routes_demo.py", "w", encoding="utf-8") as f:
    f.write(content)

print("routes_demo.py updated with notification center endpoints!")
