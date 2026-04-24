"""
Telnyx Roadside Assistance - Dashboard + Webhook Backend
Real-time case tracking dashboard with WebSocket updates.

Flow:
1. Caller dials language-specific number → AI Assistant handles conversation
2. Assistant calls webhook tool → creates/updates case in our backend
3. Backend stores case + pushes update to dashboard via WebSocket
4. Dashboard shows live cases, call recordings, insights
"""

import json
import os
import sqlite3
import uuid
import logging
import urllib.request
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

# ── Config ──────────────────────────────────────────────────────────────────

TELNYX_API_KEY = os.environ.get("TELNYX_API_KEY", "")
PUBLIC_URL_BASE = os.environ.get("PUBLIC_URL_BASE", "http://localhost:8075")
PORT = int(os.environ.get("PORT", "8075"))


def _load_clawds():
    """Load clawd config from environment variables."""
    _meta = {
        "en": {"name": "Jacqueline", "voice": "Jacqueline - Reassuring Agent"},
        "nl": {"name": "Noa", "voice": "Noa - Reassuring Responder"},
        "fr": {"name": "Eloise", "voice": "Eloise - Dialogue Anchor"},
        "de": {"name": "Oskar", "voice": "Oskar - Steady Advisor"},
        "es": {"name": "Alondra", "voice": "Alondra - Reassuring Sister"},
        "it": {"name": "Marco", "voice": "Marco - Friendly Conversationalist"},
        "tr": {"name": "Azra", "voice": "Azra - Service Specialist"},
    }
    result = {}
    for lang, meta in _meta.items():
        aid = os.environ.get(f"ASSISTANT_ID_{lang.upper()}", "")
        phone = os.environ.get(f"ASSISTANT_PHONE_{lang.upper()}", "") or None
        if aid:
            result[lang] = {"id": aid, "phone": phone, **meta}
    if "en" not in result:
        result["en"] = {"id": "", "phone": None, **_meta["en"]}
    return result


ASSISTANTS = _load_clawds()

# ── Database ─────────────────────────────────────────────────────────────────

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cases.db")

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS cases (
            case_id TEXT PRIMARY KEY,
            status TEXT DEFAULT 'in_progress',
            created_at TEXT,
            updated_at TEXT,
            closed_at TEXT,
            language TEXT,
            caller_name TEXT,
            phone_number TEXT,
            location TEXT,
            vehicle TEXT,
            issue_type TEXT,
            issue_description TEXT,
            resolution_method TEXT,
            membership_id TEXT,
            clawd_name TEXT,
            call_session_id TEXT,
            conversation_id TEXT,
            events TEXT DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            clawd_id TEXT,
            created_at TEXT,
            last_message_at TEXT,
            called_tools TEXT,
            caller_from TEXT,
            caller_to TEXT,
            call_session_id TEXT,
            call_channel TEXT,
            synced_at TEXT
        );
    """)
    conn.commit()
    conn.close()

init_db()

logger = logging.getLogger("arc-europe")

# ── State ────────────────────────────────────────────────────────────────────

cases: dict = {}           # case_id → case data (in-memory cache)
call_sessions: dict = {}   # call_session_id → case_id
ws_clients: list = []      # active WebSocket connections

def load_cases_from_db():
    """Load all cases from SQLite into memory."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM cases ORDER BY created_at DESC").fetchall()
    conn.close()
    for row in rows:
        d = dict(row)
        d['events'] = json.loads(d.get('events', '[]'))
        cases[d['case_id']] = d
    logger.info(f"Loaded {len(cases)} cases from DB")

def save_case_to_db(case_data: dict):
    """Persist a case to SQLite."""
    conn = get_db()
    events_json = json.dumps(case_data.get('events', []))
    conn.execute(
        """INSERT OR REPLACE INTO cases
        (case_id, status, created_at, updated_at, closed_at, language,
         caller_name, phone_number, location, vehicle, issue_type,
         issue_description, resolution_method, membership_id,
         clawd_name, call_session_id, conversation_id, events)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            case_data.get('case_id'), case_data.get('status'), case_data.get('created_at'),
            case_data.get('updated_at'), case_data.get('closed_at'), case_data.get('language'),
            case_data.get('caller_name'), case_data.get('phone_number'), case_data.get('location'),
            case_data.get('vehicle'), case_data.get('issue_type'), case_data.get('issue_description'),
            case_data.get('resolution_method'), case_data.get('membership_id'),
            case_data.get('clawd_name'), case_data.get('call_session_id'),
            case_data.get('conversation_id'), events_json,
        )
    )
    conn.commit()
    conn.close()

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def generate_case_id():
    """Generate case ID: TRA-2026-A59D9"""
    year = datetime.now().strftime('%Y')
    suffix = uuid.uuid4().hex[:5].upper()
    return f"TRA-{year}-{suffix}"

async def broadcast(event: dict):
    """Push event to all connected dashboard clients."""
    dead = []
    for i, ws in enumerate(ws_clients):
        try:
            await ws.send_json(event)
        except Exception:
            dead.append(i)
    for i in reversed(dead):
        ws_clients.pop(i)

def telnyx_api_get(path: str, params: dict = None) -> dict:
    """Make an authenticated GET request to the Telnyx API."""
    api_key = os.environ.get("TELNYX_API_KEY", "")
    if not api_key:
        return {"error": "TELNYX_API_KEY not set"}
    url = "https://api.telnyx.com" + path
    if params:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        url = url + "?" + qs
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {api_key}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except Exception as e:
        logger.error(f"Telnyx API error: {e}")
        return {"error": str(e)}

def clawd_id_to_lang(asst_id: str) -> str:
    """Map clawd_id back to language code."""
    for lang, cfg in ASSISTANTS.items():
        if cfg.get("id") == asst_id:
            return lang
    return "unknown"

def list_conversations():
    """Fetch recent conversations from Telnyx Conversations API."""
    result = telnyx_api_get("/v2/ai/conversations")
    if "error" in result:
        return result
    convos = result.get("data", [])
    our_ids = {cfg["id"] for cfg in ASSISTANTS.values() if cfg.get("id")}
    filtered = []
    for c in convos:
        meta = c.get("metadata", {})
        asst_id = meta.get("clawd_id", "")
        if asst_id not in our_ids:
            continue
        lang = clawd_id_to_lang(asst_id)
        filtered.append({
            "id": c.get("id"),
            "created_at": c.get("created_at"),
            "last_message_at": c.get("last_message_at"),
            "language": lang,
            "clawd_name": ASSISTANTS.get(lang, {}).get("name", ""),
            "called_tools": meta.get("called_tools", []),
            "caller_from": meta.get("from", ""),
            "caller_to": meta.get("to", ""),
            "call_channel": meta.get("telnyx_conversation_channel", ""),
            "call_session_id": meta.get("call_session_id", ""),
        })
    total = result.get("metadata", {}).get("total", len(filtered))
    return {"data": filtered, "total": total}

def get_conversation_messages(conversation_id: str):
    """Fetch messages for a specific conversation."""
    result = telnyx_api_get(f"/v2/ai/conversations/{conversation_id}/messages")
    if "error" in result:
        return result
    messages = result.get("data", [])
    filtered = []
    for m in messages:
        msg = {
            "role": m.get("role"),
            "text": m.get("text", ""),
            "created_at": m.get("created_at") or m.get("sent_at"),
            "tool_calls": m.get("tool_calls", []),
        }
        meta = m.get("metadata", {})
        msg["latency_ms"] = meta.get("end_user_perceived_latency_ms") or meta.get("latency_ms")
        msg["transcription_ms"] = meta.get("transcription_duration_ms") or meta.get("transcription_ms")
        filtered.append(msg)
    return {"data": filtered}

def sync_conversations():
    """Sync conversations from Telnyx API into local DB."""
    result = telnyx_api_get("/v2/ai/conversations")
    if "error" in result:
        return result
    our_ids = {cfg["id"] for cfg in ASSISTANTS.values() if cfg.get("id")}
    synced = 0
    conn = get_db()
    for c in result.get("data", []):
        meta = c.get("metadata", {})
        asst_id = meta.get("clawd_id", "")
        if asst_id not in our_ids:
            continue
        conv_id = c.get("id")
        called_tools = json.dumps(meta.get("called_tools", []))
        conn.execute(
            """INSERT OR REPLACE INTO conversations
            (conversation_id, clawd_id, created_at, last_message_at,
             called_tools, caller_from, caller_to, call_session_id,
             call_channel, synced_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                conv_id, asst_id, c.get("created_at"), c.get("last_message_at"),
                called_tools, meta.get("from", ""), meta.get("to", ""),
                meta.get("call_session_id", ""), meta.get("telnyx_conversation_channel", ""),
                now_iso(),
            )
        )
        synced += 1
    conn.commit()
    conn.close()
    return {"synced": synced}

def get_active_calls():
    """Get currently active and recently ended calls from Telnyx Conversations + Call Control APIs."""
    result = telnyx_api_get("/v2/ai/conversations")
    if "error" in result:
        return result
    our_ids = {cfg["id"] for cfg in ASSISTANTS.values() if cfg.get("id")}
    calls = []
    now = datetime.now(timezone.utc)
    for c in result.get("data", []):
        meta = c.get("metadata", {})
        asst_id = meta.get("clawd_id", "")
        if asst_id not in our_ids:
            continue
        last_msg = c.get("last_message_at") or c.get("created_at")
        created = c.get("created_at", "")
        recent = False
        last_dt = None
        created_dt = None
        try:
            last_dt = datetime.fromisoformat(last_msg.replace("Z", "+00:00"))
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            recent = (now - last_dt).total_seconds() < 300
        except Exception:
            pass
        if not recent:
            continue
        lang = clawd_id_to_lang(asst_id)
        call_alive = False
        call_end_time = None
        call_duration = None
        call_control_id = meta.get("call_control_id", "")
        if call_control_id:
            cc_result = telnyx_api_get(f"/v2/calls/{call_control_id}")
            if "error" not in cc_result:
                cc_data = cc_result.get("data", {})
                call_alive = cc_data.get("is_alive", False)
                end_dt = cc_data.get("end_time")
                call_end_time = end_dt
                duration_s = cc_data.get("call_duration")
                if duration_s is not None:
                    call_duration = int(duration_s)
                elif created_dt:
                    ref = datetime.fromisoformat(end_dt.replace("Z", "+00:00")) if end_dt else now
                    call_duration = int((ref - created_dt).total_seconds())
        calls.append({
            "id": c.get("id"),
            "language": lang,
            "clawd_name": ASSISTANTS.get(lang, {}).get("name", ""),
            "voice": ASSISTANTS.get(lang, {}).get("voice", ""),
            "duration_seconds": call_duration,
            "called_tools": meta.get("called_tools", []),
            "caller_from": meta.get("from", ""),
            "caller_to": meta.get("to", ""),
            "call_channel": meta.get("telnyx_conversation_channel", ""),
            "call_session_id": meta.get("call_session_id", ""),
            "call_alive": call_alive,
            "call_end_time": call_end_time,
            "status": "active" if call_alive else "ended",
        })
    total = result.get("metadata", {}).get("total", len(calls))
    return {"data": calls, "total": total}

def list_members():
    """List all demo members."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM members ORDER BY created_at DESC").fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        conn.close()
        return []

def lookup_member(identifier: str):
    """Look up a member by phone number, membership ID, or name."""
    conn = get_db()
    row = conn.execute("SELECT * FROM members WHERE phone = ?", (identifier,)).fetchone()
    if not row:
        row = conn.execute("SELECT * FROM members WHERE membership_id = ?", (identifier,)).fetchone()
    if not row:
        row = conn.execute("SELECT * FROM members WHERE name LIKE ?", (f"%{identifier}%",)).fetchone()
    conn.close()
    if not row:
        return {"error": "Member not found", "identifier": identifier}
    return dict(row)

# ── FastAPI App ──────────────────────────────────────────────────────────────

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Telnyx Roadside Assistance</title>
    <style>
        :root {
            --telnyx-purple: #8850F9;
            --telnyx-purple-dark: #6B35D4;
            --telnyx-orange: #FE7443;
            --telnyx-teal: #00E3AB;
            --telnyx-blue: #3434EE;
            --telnyx-lime: #D3FFA6;
            --bg: #0A0A12;
            --bg2: #12121E;
            --card: #1A1A2E;
            --card-border: #2A2A3E;
            --text: #F0F0F5;
            --muted: #8888AA;
            --success: #00E3AB;
            --warning: #FE7443;
            --danger: #FF4466;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: var(--bg); color: var(--text); overflow-x: hidden; }

        /* ── Header ── */
        .header {
            background: linear-gradient(135deg, #1A1A2E 0%, #2A1A3E 100%);
            border-bottom: 1px solid var(--card-border);
            padding: 1rem 2rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .header h1 { font-size: 1.4rem; font-weight: 700; display: flex; align-items: center; gap: 0.5rem; }
        .header .logo-icon { font-size: 1.8rem; }
        .header .subtitle { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }
        .header-right { display: flex; align-items: center; gap: 1rem; }
        .system-status {
            display: flex; align-items: center; gap: 0.5rem;
            background: rgba(0,227,171,0.1); border: 1px solid rgba(0,227,171,0.3);
            padding: 0.4rem 0.8rem; border-radius: 999px; font-size: 0.8rem; color: var(--success);
        }
        .system-status .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--success); animation: pulse 2s infinite; }
        @keyframes pulse { 0%,100% { opacity:1; } 50% { opacity:0.4; } }

        /* ── Stats bar ── */
        .stats-bar {
            display: grid; grid-template-columns: repeat(4, 1fr);
            gap: 1rem; padding: 1rem 2rem;
        }
        .stat-card {
            background: var(--card); border: 1px solid var(--card-border); border-radius: 12px;
            padding: 1.25rem; position: relative; overflow: hidden;
        }
        .stat-card::before {
            content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
        }
        .stat-card.purple::before { background: var(--telnyx-purple); }
        .stat-card.orange::before { background: var(--telnyx-orange); }
        .stat-card.teal::before { background: var(--telnyx-teal); }
        .stat-card.blue::before { background: var(--telnyx-blue); }
        .stat-card .label { font-size: 0.7rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; }
        .stat-card .value { font-size: 2rem; font-weight: 800; margin-top: 0.25rem; }
        .stat-card.purple .value { color: var(--telnyx-purple); }
        .stat-card.orange .value { color: var(--telnyx-orange); }
        .stat-card.teal .value { color: var(--telnyx-teal); }
        .stat-card.blue .value { color: var(--telnyx-blue); }

        /* ── Phone numbers ── */
        .numbers-bar {
            display: flex; gap: 0.5rem; padding: 0 2rem 1rem;
            overflow-x: auto;
        }
        .number-chip {
            display: flex; align-items: center; gap: 0.5rem;
            padding: 0.5rem 0.85rem; border-radius: 8px;
            background: var(--card); border: 1px solid var(--card-border);
            font-size: 0.85rem; cursor: pointer; transition: all 0.2s;
        }
        .number-chip:hover { border-color: var(--telnyx-purple); background: #1F1A2E; }
        .number-chip.ringing { border-color: var(--telnyx-orange); animation: ringPulse 1s infinite; }
        @keyframes ringPulse { 0%,100% { box-shadow: 0 0 0 0 rgba(254,116,67,0.4); } 50% { box-shadow: 0 0 15px 5px rgba(254,116,67,0.15); } }
        .number-chip .flag { font-size: 1.3rem; }
        .number-chip .lang { font-weight: 700; color: var(--telnyx-purple); }
        .number-chip .phone { color: var(--muted); font-family: monospace; font-size: 0.75rem; }

        /* ── Main layout ── */
        .main { padding: 0 2rem 2rem; display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; }

        /* ── Active call card ── */
        .active-call-card {
            grid-column: 1 / -1;
            background: var(--card); border: 1px solid var(--card-border); border-radius: 16px;
            padding: 0; overflow: hidden; display: none;
        }
        .active-call-card.visible { display: block; animation: slideDown 0.5s ease; }
        @keyframes slideDown { from { opacity: 0; transform: translateY(-20px); } to { opacity: 1; transform: translateY(0); } }

        .ac-header {
            background: linear-gradient(135deg, var(--telnyx-purple-dark), var(--telnyx-purple));
            padding: 1rem 1.5rem; display: flex; align-items: center; justify-content: space-between;
        }
        .ac-header .live-badge {
            display: inline-flex; align-items: center; gap: 0.4rem;
            background: rgba(255,255,255,0.15); padding: 0.3rem 0.7rem;
            border-radius: 999px; font-size: 0.75rem; font-weight: 700; color: white;
        }
        .ac-header .live-badge .dot { width: 8px; height: 8px; border-radius: 50%; background: #FF4466; animation: pulse 1s infinite; }
        .ac-header .case-id { font-weight: 700; font-size: 1.1rem; }

        .ac-body { padding: 1.5rem; display: grid; grid-template-columns: 1fr 2fr; gap: 1.5rem; }

        /* Caller info */
        .caller-info { display: flex; flex-direction: column; gap: 0.75rem; }
        .caller-avatar {
            width: 64px; height: 64px; border-radius: 50%;
            background: linear-gradient(135deg, var(--telnyx-purple), var(--telnyx-blue));
            display: flex; align-items: center; justify-content: center;
            font-size: 1.5rem; font-weight: 700; color: white;
        }
        .caller-name { font-size: 1.2rem; font-weight: 700; }
        .caller-detail { font-size: 0.85rem; color: var(--muted); display: flex; align-items: center; gap: 0.4rem; }

        /* Call flow visualization */
        .call-flow { display: flex; flex-direction: column; gap: 0; }
        .flow-step {
            display: flex; align-items: center; gap: 1rem;
            padding: 0.75rem 1rem; border-radius: 10px;
            transition: all 0.5s ease; opacity: 0.3;
        }
        .flow-step.active { opacity: 1; }
        .flow-step.completed { opacity: 0.7; }
        .flow-step.highlight { opacity: 1; background: rgba(136,80,249,0.1); border: 1px solid rgba(136,80,249,0.3); }

        .flow-icon {
            width: 40px; height: 40px; border-radius: 10px;
            display: flex; align-items: center; justify-content: center;
            font-size: 1.2rem; flex-shrink: 0;
            background: var(--bg2); border: 2px solid var(--card-border);
            transition: all 0.5s;
        }
        .flow-step.completed .flow-icon { border-color: var(--success); background: rgba(0,227,171,0.15); }
        .flow-step.active .flow-icon { border-color: var(--telnyx-orange); background: rgba(254,116,67,0.15); animation: iconPulse 2s infinite; }
        .flow-step.highlight .flow-icon { border-color: var(--telnyx-purple); background: rgba(136,80,249,0.15); }
        @keyframes iconPulse { 0%,100% { box-shadow: 0 0 0 0 rgba(254,116,67,0.3); } 50% { box-shadow: 0 0 10px 3px rgba(254,116,67,0.15); } }

        .flow-label { font-weight: 600; font-size: 0.9rem; }
        .flow-sublabel { font-size: 0.75rem; color: var(--muted); }
        .flow-connector { width: 2px; height: 12px; background: var(--card-border); margin-left: 20px; }
        .flow-connector.active { background: var(--telnyx-purple); }

        /* ── Cases list ── */
        .cases-panel { grid-column: 1 / -1; }
        .cases-panel h2 { font-size: 1rem; margin-bottom: 0.75rem; color: var(--telnyx-purple); display: flex; align-items: center; gap: 0.5rem; }

        .case-cards { display: flex; flex-direction: column; gap: 0.75rem; }
        .case-card {
            background: var(--card); border: 1px solid var(--card-border); border-radius: 12px;
            padding: 1rem 1.25rem; display: grid; grid-template-columns: auto 1fr auto auto auto;
            gap: 1rem; align-items: center; transition: all 0.3s;
        }
        .case-card:hover { border-color: var(--telnyx-purple); }
        .case-card.new { animation: cardPop 0.6s ease; }
        @keyframes cardPop { 0% { transform: scale(0.95); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }
        .case-card.transfer-active { border-color: var(--telnyx-orange); box-shadow: 0 0 20px rgba(254,116,67,0.15); }

        .cc-id { font-weight: 700; font-size: 0.95rem; font-family: monospace; }
        .cc-id .time { font-size: 0.7rem; color: var(--muted); font-weight: 400; display: block; }
        .cc-info { display: flex; flex-direction: column; gap: 0.2rem; }
        .cc-caller { font-weight: 600; }
        .cc-vehicle { font-size: 0.8rem; color: var(--muted); }

        .badge {
            display: inline-flex; align-items: center; gap: 0.3rem;
            padding: 0.25rem 0.65rem; border-radius: 999px;
            font-size: 0.72rem; font-weight: 600; white-space: nowrap;
        }
        .badge-in_progress { background: rgba(136,80,249,0.15); color: var(--telnyx-purple); }
        .badge-dispatched { background: rgba(254,116,67,0.15); color: var(--telnyx-orange); }
        .badge-resolved { background: rgba(0,227,171,0.15); color: var(--success); }
        .badge-escalated { background: rgba(255,68,102,0.15); color: var(--danger); }

        .issue-badge {
            padding: 0.2rem 0.5rem; border-radius: 6px; font-size: 0.72rem; font-weight: 600;
            background: var(--bg2); color: var(--muted);
        }

        .cc-events { display: flex; flex-direction: column; gap: 0.15rem; min-width: 180px; }
        .cc-event { font-size: 0.75rem; color: var(--muted); display: flex; gap: 0.4rem; }
        .cc-event .ev-time { font-family: monospace; font-size: 0.65rem; color: #666; min-width: 55px; }
        .cc-event .ev-icon { font-size: 0.8rem; }
        .cc-event.ev-transfer { color: var(--telnyx-orange); font-weight: 600; }
        .cc-event.ev-close { color: var(--success); font-weight: 600; }

        /* Transfer animation overlay */
        .transfer-overlay {
            display: none; position: fixed; top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(0,0,0,0.7); z-index: 1000;
            align-items: center; justify-content: center;
        }
        .transfer-overlay.active { display: flex; animation: fadeIn 0.3s; }
        @keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
        .transfer-card {
            background: var(--card); border: 2px solid var(--telnyx-orange);
            border-radius: 20px; padding: 2rem 3rem; text-align: center;
            animation: scaleIn 0.4s ease;
        }
        @keyframes scaleIn { from { transform: scale(0.8); opacity: 0; } to { transform: scale(1); opacity: 1; } }
        .transfer-card .big-icon { font-size: 3rem; margin-bottom: 1rem; }
        .transfer-card h2 { font-size: 1.5rem; margin-bottom: 0.5rem; }
        .transfer-card .sub { color: var(--muted); }
        .transfer-anim {
            display: flex; align-items: center; justify-content: center; gap: 1.5rem;
            margin-top: 1.5rem;
        }
        .transfer-anim .ta-box {
            padding: 0.75rem 1.25rem; border-radius: 12px; font-weight: 700;
        }
        .transfer-anim .ta-ai { background: rgba(136,80,249,0.15); border: 1px solid var(--telnyx-purple); color: var(--telnyx-purple); }
        .transfer-anim .ta-arrow { font-size: 1.5rem; color: var(--telnyx-orange); animation: arrowMove 1s infinite; }
        @keyframes arrowMove { 0%,100% { transform: translateX(0); } 50% { transform: translateX(8px); } }
        .transfer-anim .ta-human { background: rgba(0,227,171,0.15); border: 1px solid var(--success); color: var(--success); }

        /* Empty state */
        .empty-state {
            text-align: center; padding: 3rem; color: var(--muted);
            background: var(--card); border: 1px solid var(--card-border); border-radius: 12px;
        }
        .empty-state .icon { font-size: 3rem; margin-bottom: 1rem; }

        /* WS status */
        .ws-status {
            position: fixed; bottom: 1rem; right: 1rem;
            padding: 0.4rem 0.7rem; border-radius: 8px;
            font-size: 0.72rem; font-weight: 600; z-index: 100;
        }
        .ws-status.connected { background: rgba(0,227,171,0.15); color: var(--success); border: 1px solid rgba(0,227,171,0.3); }
        .ws-status.disconnected { background: rgba(255,68,102,0.15); color: var(--danger); border: 1px solid rgba(255,68,102,0.3); }

        /* Transcript modal */
        .transcript-msg { margin-bottom: 1rem; }
        .transcript-msg.user { text-align: left; }
        .transcript-msg.assistant { text-align: left; }
        .transcript-msg.tool { text-align: left; opacity: 0.6; font-size: 0.85rem; }
        .transcript-bubble {
            display: inline-block; max-width: 85%; padding: 0.6rem 1rem;
            border-radius: 12px; font-size: 0.9rem; line-height: 1.5;
        }
        .transcript-msg.user .transcript-bubble { background: rgba(136,80,249,0.15); color: var(--text); border-bottom-left-radius: 4px; }
        .transcript-msg.assistant .transcript-bubble { background: var(--bg2); color: var(--text); border-bottom-right-radius: 4px; }
        .transcript-msg.tool .transcript-bubble { background: rgba(254,116,67,0.1); color: var(--telnyx-orange); font-family: monospace; font-size: 0.75rem; border-radius: 8px; }
        .transcript-meta { font-size: 0.7rem; color: var(--muted); margin-top: 0.2rem; }
        .transcript-latency { font-size: 0.65rem; color: var(--telnyx-teal); }

        .sync-btn {
            background: var(--telnyx-purple); color: white; border: none;
            padding: 0.4rem 0.8rem; border-radius: 6px; cursor: pointer;
            font-size: 0.8rem; font-weight: 600; transition: background 0.2s;
        }
        .sync-btn:hover { background: var(--telnyx-purple-dark); }
        .clear-btn {
            background: rgba(255,68,102,0.15); color: var(--danger); border: 1px solid rgba(255,68,102,0.3);
            padding: 0.4rem 0.8rem; border-radius: 6px; cursor: pointer;
            font-size: 0.8rem; font-weight: 600; transition: all 0.2s; margin-left: 0.5rem;
        }
        .clear-btn:hover { background: rgba(255,68,102,0.25); }

        .convo-card {
            background: var(--card); border: 1px solid var(--card-border); border-radius: 12px;
            padding: 1rem 1.25rem; display: grid; grid-template-columns: auto 1fr auto auto auto;
            gap: 1rem; align-items: center; cursor: pointer; transition: all 0.3s;
        }
        .convo-card:hover { border-color: var(--telnyx-purple); }
        .convo-tools { display: flex; gap: 0.3rem; flex-wrap: wrap; }
        .convo-tool-badge {
            font-size: 0.65rem; padding: 0.15rem 0.4rem; border-radius: 4px;
            background: rgba(136,80,249,0.15); color: var(--telnyx-purple); font-weight: 600;
        }
        .convo-play { font-size: 1.2rem; color: var(--telnyx-purple); transition: color 0.2s; }
        .convo-play:hover { color: var(--telnyx-orange); }

        /* Responsive */
        @media (max-width: 768px) {
            .main { grid-template-columns: 1fr; }
            .stats-bar { grid-template-columns: repeat(2, 1fr); }
            .ac-body { grid-template-columns: 1fr; }
            .case-card, .convo-card { grid-template-columns: auto 1fr auto; }
            .cc-events, .convo-tools { display: none; }
        }

        /* Active calls cards */
        .active-call-live-card {
            background: var(--card); border: 2px solid var(--telnyx-orange);
            border-radius: 14px; padding: 1.25rem; min-width: 320px; max-width: 400px;
            position: relative; overflow: hidden;
            animation: cardPop 0.5s ease;
        }
        .active-call-live-card::before {
            content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
            background: linear-gradient(90deg, var(--telnyx-orange), var(--telnyx-purple));
        }
        .active-call-live-card .acl-header {
            display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.75rem;
        }
        .active-call-live-card .acl-live {
            display: inline-flex; align-items: center; gap: 0.4rem;
            background: rgba(254,116,67,0.15); border: 1px solid rgba(254,116,67,0.3);
            padding: 0.2rem 0.6rem; border-radius: 999px; font-size: 0.7rem;
            font-weight: 700; color: var(--telnyx-orange);
        }
        .active-call-live-card .acl-live .dot {
            width: 6px; height: 6px; border-radius: 50%; background: var(--telnyx-orange);
            animation: pulse 1s infinite;
        }
        .active-call-live-card .acl-duration {
            font-family: monospace; font-size: 1.2rem; font-weight: 700; color: var(--text);
        }
        .active-call-live-card .acl-lang {
            font-size: 1.5rem; margin-right: 0.25rem;
        }
        .active-call-live-card .acl-assistant {
            font-size: 0.85rem; color: var(--telnyx-purple); font-weight: 600;
        }
        .active-call-live-card .acl-voice {
            font-size: 0.72rem; color: var(--muted); margin-top: 0.15rem;
        }
        .active-call-live-card .acl-caller {
            font-size: 0.85rem; color: var(--text); margin-top: 0.75rem;
            display: flex; align-items: center; gap: 0.4rem;
        }
        .active-call-live-card .acl-tools {
            margin-top: 0.75rem; display: flex; gap: 0.3rem; flex-wrap: wrap;
        }
        .active-call-live-card .acl-tool-badge {
            font-size: 0.65rem; padding: 0.15rem 0.4rem; border-radius: 4px;
            background: rgba(136,80,249,0.15); color: var(--telnyx-purple); font-weight: 600;
        }
        .active-call-live-card .acl-transcript-btn {
            margin-top: 0.75rem; background: rgba(136,80,249,0.15); color: var(--telnyx-purple);
            border: 1px solid rgba(136,80,249,0.3); padding: 0.3rem 0.7rem;
            border-radius: 6px; cursor: pointer; font-size: 0.8rem; font-weight: 600;
            transition: all 0.2s;
        }
        .active-call-live-card .acl-transcript-btn:hover { background: rgba(136,80,249,0.25); }
        .active-call-ended-card {
            background: var(--card); border: 2px solid var(--muted);
            border-radius: 14px; padding: 1.25rem; min-width: 320px; max-width: 400px;
            position: relative; overflow: hidden; opacity: 0.7;
            animation: cardPop 0.5s ease;
        }
        .active-call-ended-card::before {
            content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
            background: linear-gradient(90deg, var(--muted), rgba(255,255,255,0.1));
        }
        .active-call-ended-card .acl-header {
            display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.75rem;
        }
        .active-call-ended-card .acl-ended {
            display: inline-flex; align-items: center; gap: 0.4rem;
            background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.15);
            padding: 0.2rem 0.6rem; border-radius: 999px; font-size: 0.7rem;
            font-weight: 700; color: var(--muted); letter-spacing: 0.05em;
        }
        .active-call-ended-card .acl-duration {
            font-family: monospace; font-size: 1.2rem; font-weight: 700; color: var(--muted);
        }
        .active-call-ended-card .acl-lang { font-size: 1.5rem; margin-right: 0.25rem; }
        .active-call-ended-card .acl-assistant { font-size: 0.85rem; color: var(--muted); font-weight: 600; }
        .active-call-ended-card .acl-voice { font-size: 0.72rem; color: var(--muted); margin-top: 0.15rem; }
        .active-call-ended-card .acl-caller {
            font-size: 0.85rem; color: var(--muted); margin-top: 0.75rem;
            display: flex; align-items: center; gap: 0.4rem;
        }
        .active-call-ended-card .acl-tools { margin-top: 0.75rem; display: flex; gap: 0.3rem; flex-wrap: wrap; }
        .active-call-ended-card .acl-tool-badge {
            font-size: 0.65rem; padding: 0.15rem 0.4rem; border-radius: 4px;
            background: rgba(255,255,255,0.05); color: var(--muted); font-weight: 600;
        }
        .active-call-ended-card .acl-transcript-btn {
            margin-top: 0.75rem; background: rgba(255,255,255,0.05); color: var(--muted);
            border: 1px solid rgba(255,255,255,0.15); padding: 0.3rem 0.7rem;
            border-radius: 6px; cursor: pointer; font-size: 0.8rem; font-weight: 600;
            transition: all 0.2s;
        }
        .active-call-ended-card .acl-transcript-btn:hover { background: rgba(255,255,255,0.1); }
    </style>
</head>
<body>

<div class="header">
    <div>
        <h1><span class="logo-icon">🚗</span> Telnyx Roadside Assistance</h1>
        <div class="subtitle">AI-Powered Multi-Language Triage · Full Demo Experience</div>
    </div>
    <div class="header-right">
        <button class="sync-btn" onclick="syncConversations()">🔄 Sync History</button>
        <button class="clear-btn" onclick="clearDemoData()">🗑️ Clear Demo</button>
        <div class="system-status">
            <div class="dot"></div>
            <span>System Online</span>
        </div>
    </div>
</div>

<div class="stats-bar">
    <div class="stat-card purple">
        <div class="label">Total Cases</div>
        <div class="value" id="statTotal">0</div>
    </div>
    <div class="stat-card orange">
        <div class="label">Active Calls</div>
        <div class="value" id="statActive">0</div>
    </div>
    <div class="stat-card teal">
        <div class="label">Resolved (Help on Phone)</div>
        <div class="value" id="statResolved">0</div>
    </div>
    <div class="stat-card blue">
        <div class="label">Dispatched / Transferred</div>
        <div class="value" id="statDispatched">0</div>
    </div>
</div>

<div class="numbers-bar" id="numbersBar"></div>

<!-- Active Calls Panel -->
<div class="active-calls-panel" id="activeCallsPanel" style="padding:0 2rem 1rem;">
    <h2 style="font-size:1rem;margin-bottom:0.75rem;color:var(--telnyx-orange);display:flex;align-items:center;gap:0.5rem;">📞 Active Calls <span id="activeCallsCount" style="font-size:0.8rem;color:var(--muted);font-weight:400;">(checking...)</span></h2>
    <div id="activeCallsContainer">
        <div class="empty-state" id="activeCallsEmpty" style="padding:1.5rem;">
            <div class="icon" style="font-size:1.5rem;">📡</div>
            <p style="font-size:0.85rem;">No active calls right now</p>
        </div>
        <div id="activeCallsCards" style="display:flex;gap:1rem;flex-wrap:wrap;"></div>
    </div>
</div>

<!-- Active Call Card -->
<div class="active-call-card" id="activeCallCard">
    <div class="ac-header">
        <div style="display:flex;align-items:center;gap:1rem;">
            <span class="live-badge"><span class="dot"></span> LIVE CALL</span>
            <span class="case-id" id="acCaseId">—</span>
        </div>
        <span id="acLang" style="font-size:1.3rem;"></span>
    </div>
    <div class="ac-body">
        <div class="caller-info">
            <div class="caller-avatar" id="acAvatar">?</div>
            <div class="caller-name" id="acCaller">Unknown Caller</div>
            <div class="caller-detail">📍 <span id="acLocation">—</span></div>
            <div class="caller-detail">🚗 <span id="acVehicle">—</span></div>
            <div class="caller-detail">📞 <span id="acPhone">—</span></div>
            <div class="caller-detail" style="margin-top:0.5rem;">
                <span class="badge badge-in_progress" id="acIssueBadge">—</span>
            </div>
        </div>
        <div class="call-flow" id="callFlow">
            <div class="flow-step completed" id="step-ringing">
                <div class="flow-icon">📞</div>
                <div><div class="flow-label">Incoming Call</div><div class="flow-sublabel">AI Assistant answers</div></div>
            </div>
            <div class="flow-connector active"></div>
            <div class="flow-step completed" id="step-triage">
                <div class="flow-icon">🤖</div>
                <div><div class="flow-label">AI Triage</div><div class="flow-sublabel" id="stepTriageSub">Gathering information...</div></div>
            </div>
            <div class="flow-connector"></div>
            <div class="flow-step" id="step-case">
                <div class="flow-icon">📋</div>
                <div><div class="flow-label">Case Created</div><div class="flow-sublabel" id="stepCaseSub">Waiting...</div></div>
            </div>
            <div class="flow-connector"></div>
            <div class="flow-step" id="step-diagnosis">
                <div class="flow-icon">🔍</div>
                <div><div class="flow-label">Diagnosis</div><div class="flow-sublabel" id="stepDiagSub">Waiting...</div></div>
            </div>
            <div class="flow-connector"></div>
            <div class="flow-step" id="step-resolution">
                <div class="flow-icon">✅</div>
                <div><div class="flow-label" id="stepResLabel">Resolution</div><div class="flow-sublabel" id="stepResSub">Waiting...</div></div>
            </div>
        </div>
    </div>
</div>

<!-- Transfer overlay -->
<div class="transfer-overlay" id="transferOverlay">
    <div class="transfer-card">
        <div class="big-icon">🔀</div>
        <h2>Warm Transfer in Progress</h2>
        <div class="sub" id="transferSub">Connecting caller to live agent...</div>
        <div class="transfer-anim">
            <div class="ta-box ta-ai">🤖 AI Assistant</div>
            <div class="ta-arrow">→</div>
            <div class="ta-box ta-human">👤 Dutch Dispatch</div>
        </div>
    </div>
</div>

<!-- Main content -->
<div class="main">
    <div class="cases-panel" style="grid-column: 1 / -1;">
        <h2>📋 Live Cases</h2>
        <div id="casesContainer">
            <div class="empty-state" id="emptyState">
                <div class="icon">📞</div>
                <p>No cases yet. Call one of the numbers above to start!</p>
            </div>
            <div class="case-cards" id="caseCards"></div>
        </div>
    </div>
</div>

<!-- Conversation History Panel -->
<div class="main" style="padding-top:0;">
    <div class="cases-panel" style="grid-column: 1 / -1;">
        <h2>📞 Call History <span style="font-weight:400;font-size:0.8rem;color:var(--muted);">from Telnyx Conversations API</span></h2>
        <div id="convosContainer">
            <div class="empty-state" id="convosEmpty">
                <div class="icon">🔄</div>
                <p>Click "Sync" to load call history from Telnyx</p>
            </div>
            <div class="case-cards" id="convosCards"></div>
        </div>
    </div>
</div>

<!-- Transcript Modal -->
<div class="transfer-overlay" id="transcriptModal" style="align-items:flex-start;padding-top:3rem;overflow-y:auto;">
    <div style="background:var(--card);border:1px solid var(--card-border);border-radius:16px;width:90%;max-width:700px;max-height:80vh;display:flex;flex-direction:column;">
        <div style="padding:1rem 1.5rem;border-bottom:1px solid var(--card-border);display:flex;justify-content:space-between;align-items:center;">
            <div><strong id="transcriptTitle">Call Transcript</strong><br><small style="color:var(--muted)" id="transcriptMeta"></small></div>
            <button onclick="closeTranscript()" style="background:none;border:none;color:var(--muted);font-size:1.5rem;cursor:pointer;">✕</button>
        </div>
        <div id="transcriptBody" style="padding:1.5rem;overflow-y:auto;flex:1;"></div>
    </div>
</div>

<div class="ws-status disconnected" id="wsStatus">Connecting...</div>

<script>
// ── State ──────────────────────────────────────────────────────
let cases = {};
let activeCaseId = null;
let ws = null;

const FLAGS = { en:'🇬🇧', nl:'🇧🇪', fr:'🇫🇷', de:'🇩🇪', es:'🇪🇸', it:'🇮🇹', tr:'🇹🇷' };
const LANG_NAMES = { en:'English', nl:'Dutch', fr:'French', de:'German', es:'Spanish', it:'Italian', tr:'Turkish' };
const ISSUE_ICONS = { flat_tire:'🔧', battery:'🔋', lockout:'🔑', fuel:'⛽', engine:'🏎️', ev:'🔌', accident:'🚨', other:'❓' };

// ── WebSocket ────────────────────────────────────────────────
function connectWS() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
        document.getElementById('wsStatus').textContent = '🟢 Live';
        document.getElementById('wsStatus').className = 'ws-status connected';
    };
    ws.onclose = () => {
        document.getElementById('wsStatus').textContent = '🔴 Disconnected';
        document.getElementById('wsStatus').className = 'ws-status disconnected';
        setTimeout(connectWS, 3000);
    };
    ws.onmessage = (event) => {
        const msg = JSON.parse(event.data);
        if (msg.type === 'init') {
            msg.cases.forEach(c => cases[c.case_id] = c);
        } else if (msg.type === 'case_created') {
            cases[msg.data.case_id] = msg.data;
            activeCaseId = msg.data.case_id;
            playNotif();
        } else if (msg.type === 'case_updated') {
            cases[msg.data.case_id] = msg.data;
        } else if (msg.type === 'case_closed') {
            cases[msg.data.case_id] = msg.data;
            // Check if transfer
            const evts = msg.data.events || [];
            const lastEvts = evts.slice(-2);
            const hasTransfer = lastEvts.some(e => e.event === 'transfer_initiated' || (e.detail || '').toLowerCase().includes('transfer'));
            if (hasTransfer) showTransferOverlay(msg.data);
            setTimeout(() => { activeCaseId = null; }, 5000);
        }
        render();
    };
}

function playNotif() {
    try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator(); const gain = ctx.createGain();
        osc.connect(gain); gain.connect(ctx.destination);
        osc.frequency.value = 880; osc.type = 'sine';
        gain.gain.setValueAtTime(0.1, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.3);
        osc.start(ctx.currentTime); osc.stop(ctx.currentTime + 0.3);
    } catch(e) {}
}

// ── Transfer overlay ─────────────────────────────────────────
function showTransferOverlay(caseData) {
    const overlay = document.getElementById('transferOverlay');
    document.getElementById('transferSub').textContent = `Transferring ${caseData.caller_name || 'caller'} to Dutch Dispatch Center...`;
    overlay.classList.add('active');
    setTimeout(() => overlay.classList.remove('active'), 4000);
}

// ── Render ────────────────────────────────────────────────────
function render() {
    const caseList = Object.values(cases).sort((a,b) => new Date(b.created_at) - new Date(a.created_at));

    // Stats
    const total = caseList.length;
    const active = caseList.filter(c => c.status === 'in_progress').length;
    const resolved = caseList.filter(c => c.status === 'resolved').length;
    const dispatched = caseList.filter(c => c.status === 'dispatched' || c.status === 'escalated').length;
    document.getElementById('statTotal').textContent = total;
    document.getElementById('statActive').textContent = active;
    document.getElementById('statResolved').textContent = resolved;
    document.getElementById('statDispatched').textContent = dispatched;

    // Active call card
    const activeCases = caseList.filter(c => c.status === 'in_progress');
    const acCard = document.getElementById('activeCallCard');
    if (activeCases.length > 0) {
        const ac = activeCases[0];
        acCard.classList.add('visible');
        document.getElementById('acCaseId').textContent = ac.case_id;
        document.getElementById('acAvatar').textContent = (ac.caller_name || '?')[0] || '?';
        document.getElementById('acCaller').textContent = ac.caller_name || 'Unknown';
        document.getElementById('acLocation').textContent = ac.location || '—';
        document.getElementById('acVehicle').textContent = ac.vehicle || '—';
        document.getElementById('acPhone').textContent = ac.phone_number || '—';
        document.getElementById('acLang').textContent = FLAGS[ac.language] || '';
        document.getElementById('acIssueBadge').textContent = (ac.issue_type || '—').replace(/_/g, ' ');

        // Highlight the calling number chip
        document.querySelectorAll('.number-chip').forEach(chip => chip.classList.remove('ringing'));
        const matchingChip = document.querySelector(`.number-chip[data-lang="${ac.language}"]`);
        if (matchingChip) matchingChip.classList.add('ringing');

        // Update call flow steps based on events
        updateCallFlow(ac);
    } else {
        acCard.classList.remove('visible');
        document.querySelectorAll('.number-chip').forEach(chip => chip.classList.remove('ringing'));
    }

    // Cases list
    const empty = document.getElementById('emptyState');
    const cards = document.getElementById('caseCards');
    if (caseList.length === 0) {
        empty.style.display = '';
        cards.innerHTML = '';
        return;
    }
    empty.style.display = 'none';

    cards.innerHTML = caseList.map(c => {
        const flag = FLAGS[c.language] || '🌐';
        const icon = ISSUE_ICONS[c.issue_type] || '❓';
        const statusClass = `badge-${c.status}`;
        const statusText = c.status ? c.status.replace(/_/g, ' ') : '—';
        const isTransfer = (c.events || []).some(e => e.event === 'transfer_initiated' || (e.detail||'').toLowerCase().includes('transfer'));
        const isActive = c.status === 'in_progress';

        const events = (c.events || []).slice(-4).map(e => {
            let evClass = '';
            let evIcon = '•';
            if ((e.detail||'').toLowerCase().includes('transfer')) { evClass = 'ev-transfer'; evIcon = '🔀'; }
            else if (e.event === 'case_closed') { evClass = 'ev-close'; evIcon = '✅'; }
            else if (e.event === 'case_created') { evIcon = '📋'; }
            else if ((e.detail||'').toLowerCase().includes('dispatch')) { evIcon = '🚛'; }
            return `<div class="cc-event ${evClass}"><span class="ev-time">${new Date(e.time).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit',second:'2-digit'})}</span><span class="ev-icon">${evIcon}</span>${e.detail}</div>`;
        }).join('');

        return `<div class="case-card ${isActive ? 'new' : ''} ${isTransfer ? 'transfer-active' : ''}">
            <div class="cc-id">${c.case_id}<span class="time">${new Date(c.created_at).toLocaleTimeString()}</span></div>
            <div class="cc-info">
                <div class="cc-caller">${flag} ${c.caller_name || 'Unknown'}</div>
                <div class="cc-vehicle">${icon} ${(c.issue_type||'—').replace(/_/g,' ')} · ${c.vehicle || '—'}</div>
            </div>
            <span class="badge ${statusClass}">${statusText}</span>
            <span class="issue-badge">${c.resolution_method === 'hop' ? '📞 Help on Phone' : c.resolution_method === 'dispatch' ? '🚛 Dispatched' : '—'}</span>
            <div class="cc-events">${events}</div>
        </div>`;
    }).join('');
}

function updateCallFlow(ac) {
    const events = ac.events || [];
    const hasCreate = events.some(e => e.event === 'case_created');
    const hasUpdate = events.some(e => e.event === 'case_updated');
    const hasClose = events.some(e => e.event === 'case_closed');
    const hasTransfer = events.some(e => e.event === 'transfer_initiated' || (e.detail||'').toLowerCase().includes('transfer'));

    // Steps: ringing, triage, case, diagnosis, resolution
    const steps = ['step-ringing', 'step-triage', 'step-case', 'step-diagnosis', 'step-resolution'];
    const connectors = document.querySelectorAll('.flow-connector');

    // Reset all
    steps.forEach(id => {
        const el = document.getElementById(id);
        el.className = 'flow-step';
    });
    connectors.forEach(c => c.className = 'flow-connector');

    // Step 1 & 2 always done if case exists
    document.getElementById('step-ringing').classList.add('completed');
    document.getElementById('step-triage').classList.add('completed');
    connectors[0].classList.add('active');
    document.getElementById('stepTriageSub').textContent = ac.issue_type ? `${(ac.issue_type||'').replace(/_/g,' ')} reported` : 'Gathering information...';

    if (hasCreate) {
        document.getElementById('step-case').classList.add('completed');
        connectors[1].classList.add('active');
        document.getElementById('stepCaseSub').textContent = ac.case_id;
    } else {
        document.getElementById('step-case').classList.add('active');
        document.getElementById('stepCaseSub').textContent = 'Creating...';
    }

    if (hasUpdate) {
        document.getElementById('step-diagnosis').classList.add('completed');
        connectors[2].classList.add('active');
        const updateDetail = events.find(e => e.event === 'case_updated');
        document.getElementById('stepDiagSub').textContent = updateDetail ? updateDetail.detail : 'Issue diagnosed';
    } else if (hasCreate) {
        document.getElementById('step-diagnosis').classList.add('active');
        document.getElementById('stepDiagSub').textContent = 'Diagnosing...';
    }

    if (hasTransfer) {
        document.getElementById('step-resolution').classList.add('highlight');
        document.getElementById('stepResLabel').textContent = '🔀 Warm Transfer';
        document.getElementById('stepResSub').textContent = 'Connecting to Dutch Dispatch Center...';
        connectors[3].classList.add('active');
    } else if (hasClose) {
        document.getElementById('step-resolution').classList.add('completed');
        connectors[3].classList.add('active');
        const resMethod = ac.resolution_method;
        document.getElementById('stepResLabel').textContent = resMethod === 'hop' ? '📞 Help on Phone' : resMethod === 'dispatch' ? '🚛 Dispatched' : '✅ Resolved';
        document.getElementById('stepResSub').textContent = 'Case closed';
    } else if (hasUpdate) {
        document.getElementById('step-resolution').classList.add('active');
        document.getElementById('stepResSub').textContent = 'Determining resolution...';
    }
}

// ── Conversations API ──────────────────────────────────────────
let conversations = [];

async function syncConversations() {
    try {
        const resp = await fetch('/api/conversations');
        const data = await resp.json();
        conversations = data.data || [];
        renderConversations();
    } catch(e) { console.error('Sync failed:', e); }
}

async function clearDemoData() {
    if (!confirm('Clear all cases and demo data?')) return;
    await fetch('/api/clear-demo-data', { method: 'POST' });
    cases = {};
    render();
}

function renderConversations() {
    const empty = document.getElementById('convosEmpty');
    const cards = document.getElementById('convosCards');
    
    if (conversations.length === 0) {
        empty.style.display = '';
        cards.innerHTML = '';
        return;
    }
    empty.style.display = 'none';
    
    cards.innerHTML = conversations.map(c => {
        const flag = FLAGS[c.language] || '🌐';
        const langName = LANG_NAMES[c.language] || c.language;
        const tools = (c.called_tools || []).map(t => `<span class="convo-tool-badge">${t}</span>`).join('');
        const time = new Date(c.created_at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
        const duration = c.last_message_at ? Math.round((new Date(c.last_message_at) - new Date(c.created_at)) / 1000) : '?';
        const durStr = duration !== '?' ? `${Math.floor(duration/60)}m${duration%60}s` : '?';
        
        return `<div class="convo-card" onclick="openTranscript('${c.id}')">
            <div class="cc-id">${flag} ${time}<span class="time">${durStr}</span></div>
            <div class="cc-info">
                <div class="cc-caller">${c.assistant_name || 'Assistant'} → ${c.caller_from || 'Unknown'}</div>
                <div class="cc-vehicle">${c.call_channel === 'phone_call' ? '📞 Voice Call' : '💬 Chat'} · ${c.caller_to || ''}</div>
            </div>
            <div class="convo-tools">${tools}</div>
            <span class="convo-play">🔊</span>
        </div>`;
    }).join('');
}

async function openTranscript(convId) {
    const modal = document.getElementById('transcriptModal');
    const body = document.getElementById('transcriptBody');
    const title = document.getElementById('transcriptTitle');
    const meta = document.getElementById('transcriptMeta');
    
    const convo = conversations.find(c => c.id === convId);
    if (convo) {
        title.textContent = `${FLAGS[convo.language] || ''} Call Transcript`;
        meta.textContent = `${convo.assistant_name || 'Assistant'} · ${new Date(convo.created_at).toLocaleString()}`;
    }
    
    body.innerHTML = '<div style="text-align:center;color:var(--muted);padding:2rem;">Loading transcript...</div>';
    modal.classList.add('active');
    
    try {
        const resp = await fetch(`/api/conversations/${convId}/messages`);
        const data = await resp.json();
        const messages = data.data || [];
        
        body.innerHTML = messages.reverse().map(m => {
            if (m.role === 'tool') {
                let toolName = 'Tool';
                if (m.tool_calls && m.tool_calls[0]) {
                    toolName = m.tool_calls[0].function?.name || 'Tool';
                }
                return `<div class="transcript-msg tool">
                    <div class="transcript-bubble">🔧 ${toolName}: ${m.text.substring(0, 200)}${m.text.length > 200 ? '...' : ''}</div>
                </div>`;
            }
            const cls = m.role === 'user' ? 'user' : 'assistant';
            const label = m.role === 'user' ? '👤 Caller' : '🤖 Assistant';
            let latency = '';
            if (m.latency_ms) latency = `<span class="transcript-latency">${m.latency_ms}ms latency</span>`;
            return `<div class="transcript-msg ${cls}">
                <div class="transcript-bubble">${m.text || '(silent)'}</div>
                <div class="transcript-meta">${label} · ${new Date(m.sent_at || m.created_at).toLocaleTimeString()} ${latency}</div>
            </div>`;
        }).join('');
    } catch(e) {
        body.innerHTML = '<div style="color:var(--danger);text-align:center;padding:2rem;">Failed to load transcript</div>';
    }
}

function closeTranscript() {
    document.getElementById('transcriptModal').classList.remove('active');
}

// ── Init ──────────────────────────────────────────────────────
// ── Active Calls Polling ──────────────────────────────────────────
let activeCalls = [];
let activeCallTimers = {};

async function pollActiveCalls() {
    try {
        const resp = await fetch('/api/active-calls');
        const data = await resp.json();
        const prevIds = new Set(activeCalls.map(c => c.id));
        activeCalls = data.data || [];
        const newIds = new Set(activeCalls.map(c => c.id));
        
        // Play notification for new calls
        for (const call of activeCalls) {
            if (!prevIds.has(call.id)) playNotif();
        }
        
        // Clean up timers for ended calls
        for (const id of Object.keys(activeCallTimers)) {
            if (!newIds.has(id)) {
                clearInterval(activeCallTimers[id]);
                delete activeCallTimers[id];
            }
        }
        
        renderActiveCalls();
        document.getElementById('activeCallsCount').textContent = activeCalls.length > 0 ? `(${activeCalls.length} live)` : '(none)';
    } catch(e) { console.error('Active calls poll failed:', e); }
}

function formatDuration(seconds) {
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    return `${m.toString().padStart(2,'0')}:${s.toString().padStart(2,'0')}`;
}

function renderActiveCalls() {
    const empty = document.getElementById('activeCallsEmpty');
    const cards = document.getElementById('activeCallsCards');
    
    if (activeCalls.length === 0) {
        empty.style.display = '';
        cards.innerHTML = '';
        document.getElementById('statActive').textContent = '0';
        return;
    }
    empty.style.display = 'none';
    const liveCount = activeCalls.filter(c => c.call_alive !== false).length;
    document.getElementById('statActive').textContent = liveCount;
    
    cards.innerHTML = activeCalls.map(c => {
        const flag = FLAGS[c.language] || '🌐';
        const langName = LANG_NAMES[c.language] || c.language;
        const tools = (c.called_tools || []).map(t => `<span class="acl-tool-badge">${t}</span>`).join('');
        const durId = `dur-${c.id.substring(0,8)}`;
        const isAlive = c.call_alive !== false;
        const callStatus = isAlive ? 'live' : 'ended';
        
        // Only start timer for live calls
        if (isAlive && !activeCallTimers[c.id]) {
            const startTs = new Date(c.created_at).getTime();
            activeCallTimers[c.id] = setInterval(() => {
                const el = document.getElementById(durId);
                if (el) {
                    const elapsed = Math.floor((Date.now() - startTs) / 1000);
                    el.textContent = formatDuration(elapsed);
                }
            }, 1000);
        }
        // Clear timer for ended calls
        if (!isAlive && activeCallTimers[c.id]) {
            clearInterval(activeCallTimers[c.id]);
            delete activeCallTimers[c.id];
        }
        
        const initDur = formatDuration(c.duration_seconds || 0);
        const statusBadge = isAlive
            ? '<span class="acl-live"><span class="dot"></span> LIVE</span>'
            : '<span class="acl-ended">ENDED</span>';
        const cardClass = isAlive ? 'active-call-live-card' : 'active-call-ended-card';
        
        return `<div class="${cardClass}">
            <div class="acl-header">
                <div style="display:flex;align-items:center;gap:0.5rem;">
                    ${statusBadge}
                    <span class="acl-lang">${flag}</span>
                    <div>
                        <div class="acl-assistant">${c.assistant_name || 'Assistant'}</div>
                        <div class="acl-voice">${c.voice || ''}</div>
                    </div>
                </div>
                <div class="acl-duration" id="${durId}">${initDur}</div>
            </div>
            <div class="acl-caller">📞 ${c.caller_from || 'Unknown'} → ${c.caller_to || ''}</div>
            ${tools ? `<div class="acl-tools">${tools}</div>` : ''}
            <button class="acl-transcript-btn" onclick="openTranscript('${c.id}')">📝 View Transcript</button>
        </div>`;
    }).join('');
    
    // Highlight ringing number chip for live calls only
    document.querySelectorAll('.number-chip').forEach(chip => chip.classList.remove('ringing'));
    for (const call of activeCalls.filter(c => c.call_alive !== false)) {
        const matchingChip = document.querySelector(`.number-chip[data-lang="${call.language}"]`);
        if (matchingChip) matchingChip.classList.add('ringing');
    }
}

async function init() {
    try {
        const resp = await fetch('/api/numbers');
        const numbers = await resp.json();
        const bar = document.getElementById('numbersBar');
        bar.innerHTML = numbers.map(n =>
            `<div class="number-chip" data-lang="${n.language}">
                <span class="flag">${FLAGS[n.language]}</span>
                <span class="lang">${n.language.toUpperCase()}</span>
                <span class="phone">${n.phone_number || 'No number'}</span>
            </div>`
        ).join('');
    } catch(e) {}

    try {
        const resp = await fetch('/api/cases');
        const caseList = await resp.json();
        caseList.forEach(c => cases[c.case_id] = c);
        render();
    } catch(e) {}

    connectWS();
    syncConversations();
    pollActiveCalls();
    setInterval(pollActiveCalls, 5000);  // Poll every 5 seconds
}

init();
</script>
</body>
</html>"""

app = FastAPI(title="Telnyx Roadside Assistance Dashboard")

load_cases_from_db()

@app.get("/api/conversations")
async def api_list_conversations():
    return list_conversations()

@app.get("/api/conversations/{conversation_id}/messages")
async def api_get_conversation_messages(conversation_id: str):
    return get_conversation_messages(conversation_id)

@app.post("/api/sync-conversations")
async def api_sync_conversations():
    return sync_conversations()

@app.get("/api/active-calls")
async def api_get_active_calls():
    return get_active_calls()

@app.get("/api/members")
async def api_list_members():
    return list_members()

@app.get("/api/members/{identifier}")
async def api_lookup_member(identifier: str):
    return lookup_member(identifier)

@app.post("/api/clear-demo-data")
async def clear_demo_data():
    """Clear all cases and conversation cache for a clean demo."""
    conn = get_db()
    conn.execute("DELETE FROM cases")
    conn.execute("DELETE FROM conversations")
    conn.commit()
    conn.close()
    cases.clear()
    call_sessions.clear()
    await broadcast({"type": "init", "cases": []})
    return {"status": "ok", "message": "All demo data cleared"}

@app.get("/")
async def dashboard():
    return HTMLResponse(DASHBOARD_HTML)

@app.get("/api/cases")
async def list_cases():
    return sorted(cases.values(), key=lambda c: c.get("created_at", ""), reverse=True)

@app.get("/api/cases/{case_id}")
async def get_case(case_id: str):
    if case_id not in cases:
        return JSONResponse({"error": "not found"}, status_code=404)
    return cases[case_id]

@app.get("/api/numbers")
async def list_numbers():
    """List all configured phone numbers and their languages."""
    result = []
    for lang, cfg in ASSISTANTS.items():
        result.append({
            "language": lang,
            "phone_number": cfg.get("phone"),
            "clawd_name": cfg.get("name"),
            "clawd_id": cfg.get("id"),
        })
    return result

@app.get("/api/stats")
async def get_stats():
    total = len(cases)
    by_status = {}
    by_lang = {}
    by_issue = {}
    for c in cases.values():
        s = c.get("status", "unknown")
        l = c.get("language", "unknown")
        i = c.get("issue_type", "unknown")
        by_status[s] = by_status.get(s, 0) + 1
        by_lang[l] = by_lang.get(l, 0) + 1
        by_issue[i] = by_issue.get(i, 0) + 1
    return {
        "total_cases": total,
        "by_status": by_status,
        "by_language": by_lang,
        "by_issue_type": by_issue,
        "active_calls": sum(1 for c in cases.values() if c.get("status") == "in_progress"),
    }

@app.post("/webhooks/case")
async def case_webhook(request: Request):
    """
    Webhook called by AI Assistant tools.

    The clawd calls this with structured case data:
    - create_case: Initial case creation (when call starts)
    - update_case: Case update (diagnosis, dispatch, etc.)
    - close_case: Case closure (resolved or dispatched)
    """
    body = await request.json()
    logger.info(f"Case webhook: {json.dumps(body)[:200]}")

    action = body.get("action")

    if action == "create_case":
        case_id = generate_case_id()
        lang = body.get("language", "en")
        case_data = {
            "case_id": case_id,
            "status": body.get("status", "in_progress"),
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "closed_at": None,
            "language": lang,
            "caller_name": body.get("caller_name"),
            "phone_number": body.get("phone_number"),
            "location": body.get("location"),
            "vehicle": body.get("vehicle"),
            "issue_type": body.get("issue_type"),
            "issue_description": body.get("issue_description"),
            "resolution_method": body.get("resolution_method"),
            "membership_id": body.get("membership_id"),
            "clawd_name": ASSISTANTS.get(lang, {}).get("name"),
            "call_session_id": body.get("call_session_id"),
            "events": [
                {
                    "time": now_iso(),
                    "event": "case_created",
                    "detail": "Case created by AI Assistant",
                }
            ],
        }
        cases[case_id] = case_data
        if body.get("call_session_id"):
            call_sessions[body["call_session_id"]] = case_id
        save_case_to_db(case_data)
        await broadcast({"type": "data", "ok": True, "case_id": case_id, **case_data})
        return {"ok": True, "case_id": case_id}

    elif action == "update_case":
        case_id = body.get("case_id")
        if not case_id:
            csid = body.get("call_session_id", "")
            case_id = call_sessions.get(csid)
        if not case_id:
            open_cases = sorted(
                [c for c in cases.values() if c.get("status") == "in_progress"],
                key=lambda c: c.get("created_at", ""),
                reverse=True,
            )
            open_any = sorted(
                cases.values(),
                key=lambda c: c.get("created_at", ""),
                reverse=True,
            )
            case_id = open_cases[0]["case_id"] if open_cases else (open_any[0]["case_id"] if open_any else None)
        if not case_id or case_id not in cases:
            return JSONResponse({"error": "No open case found"}, status_code=404)

        case_data = cases[case_id]
        update_fields = ["location", "vehicle", "issue_type", "issue_description",
                         "resolution_method", "membership_id", "status", "call_session_id", "conversation_id"]
        for field in update_fields:
            if body.get(field) is not None:
                case_data[field] = body[field]
        case_data["updated_at"] = now_iso()
        event_detail = body.get("event_detail", f"Case updated")
        case_data["events"].append({
            "time": now_iso(),
            "event": body.get("event_type", "case_updated"),
            "detail": event_detail,
        })
        save_case_to_db(case_data)
        await broadcast({"type": "data", "ok": True, "case_id": case_id, **case_data})
        return {"ok": True, "case_id": case_id}

    elif action == "close_case":
        case_id = body.get("case_id")
        if not case_id:
            csid = body.get("call_session_id", "")
            case_id = call_sessions.get(csid)
        if not case_id:
            open_cases = sorted(
                [c for c in cases.values() if c.get("status") == "in_progress"],
                key=lambda c: c.get("created_at", ""),
                reverse=True,
            )
            case_id = open_cases[0]["case_id"] if open_cases else None
        if not case_id or case_id not in cases:
            return JSONResponse({"error": "No open case found"}, status_code=404)

        case_data = cases[case_id]
        case_data["status"] = body.get("final_status", "resolved")
        case_data["closed_at"] = now_iso()
        case_data["updated_at"] = now_iso()
        close_detail = body.get("close_detail", "Case closed")
        case_data["events"].append({
            "time": now_iso(),
            "event": "case_closed",
            "detail": close_detail,
        })
        save_case_to_db(case_data)
        await broadcast({"type": "data", "ok": True, "case_id": case_id, **case_data})
        return {"ok": True, "case_id": case_id}

    return JSONResponse({"error": "Unknown action"}, status_code=400)

@app.post("/webhooks/voice")
async def voice_webhook(request: Request):
    """
    Handle Telnyx Call Control webhooks.
    Used for call transfer and SIP refer functionality.
    """
    body = await request.json()
    event_type = body.get("data", {}).get("event_type", "")
    payload = body.get("data", {}).get("payload", {})
    call_control_id = payload.get("call_control_id", "")
    logger.info(f"Voice webhook: {event_type} | call={call_control_id[:20]}...")

    if event_type == "call.initiated":
        api_key = os.environ.get("TELNYX_API_KEY")
        client_state = payload.get("client_state", "")
        if client_state == "arc-europe-fde":
            url = f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/answer"
            data = json.dumps({}).encode()
            req = urllib.request.Request(url, data=data, method="POST")
            req.add_header("Authorization", f"Bearer {api_key}")
            req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req) as resp:
                    pass
            except Exception as e:
                logger.error(f"Failed to answer call: {e}")

    return JSONResponse({"ok": True})

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    ws_clients.append(websocket)
    try:
        await websocket.send_json({"type": "init", "cases": list(cases.values())})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in ws_clients:
            ws_clients.remove(websocket)

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "Telnyx Roadside Assistance",
        "cases": len(cases),
        "active_calls": sum(1 for c in cases.values() if c.get("status") == "in_progress"),
        "languages": list(ASSISTANTS.keys()),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, reload=False)
