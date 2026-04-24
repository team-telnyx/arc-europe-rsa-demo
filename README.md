# ARC Europe Roadside Assistance — Telnyx AI Demo

A production-grade multilingual AI voice agent for roadside assistance — built on **Telnyx AI Assistants** with a live ops dashboard.

**What it does:**
- Answers calls in the caller's language (EN/NL/FR/DE/ES/IT/TR)
- Guides drivers through Help on Phone (HoP) triage — flat tire, dead battery, lockout, EV, accident
- Dispatches a service provider when remote resolution isn't possible
- Sends SMS with case reference and ETA updates
- Transfers to a live agent when needed
- AI Insights: structured data extraction (vehicle, location, issue type, membership ID)

**Live dashboard:** Real-time case tracking, WebSocket updates, call transcripts, AI insights.

---

## 🎧 Try the Live Demo

Call any of these numbers — the AI answers in that language:

| Language | Number |
|----------|--------|
| 🇬🇧 English | +1 206 480 9621 |
| 🇳🇱 Dutch | +1 573 963 8322 |
| 🇫🇷 French | +1 864 613 0113 |
| 🇩🇪 German | +1 223 343 1148 |
| 🇪🇸 Spanish | +1 270 560 9110 |
| 🇮🇹 Italian | +1 270 279 9398 |

Live dashboard: [https://arc-europe-rsa.telnyxcompute.com](https://arc-europe-rsa.telnyxcompute.com)

---

## Prerequisites

- [Telnyx account](https://telnyx.com/sign-up) with AI Assistants enabled
- Python 3.9+
- A public URL for webhooks:
  - Local: [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (`cloudflared tunnel --url http://localhost:8075`)
  - Production: [Telnyx Edge Compute](https://developers.telnyx.com/docs/edge-compute) (no tunnel needed)

---

## Setup (15 minutes)

### 1. Clone

```bash
git clone https://github.com/team-telnyx/arc-europe-rsa-demo.git
cd arc-europe-rsa-demo
```

### 2. Configure

```bash
cp .env.example .env
```

Edit `.env`:
- Set `TELNYX_API_KEY` to your API key from [portal.telnyx.com](https://portal.telnyx.com)
- Set `PUBLIC_URL_BASE` to your tunnel URL (see Prerequisites)

### 3. Provision Telnyx resources

```bash
python3 setup.py
```

This will:
1. Purchase phone numbers (one per language)
2. Create AI Assistants with prompts from `AI_ASSISTANT_PROMPTS.md`
3. Update `.env` with all the generated IDs

### 4. Start

```bash
chmod +x start.sh && ./start.sh
```

Open [http://localhost:8075](http://localhost:8075) for the live dashboard.

### 5. Call it

Call the number for your language. The AI clawd will answer and guide you through a roadside assistance scenario.

---

## How It Works

```
Caller dials number → Telnyx AI Assistant handles conversation
                              ↓
              AI triage: Help on Phone or Dispatch?
                              ↓
              AI calls webhook → our backend creates case
                              ↓
              Backend sends SMS + pushes to dashboard via WebSocket
```

**Telnyx products used:**
- **AI Assistants** — multilingual voice agents with tool calling
- **Call Control** — call routing, transfer, recording
- **SMS** — case references and ETA updates

---

## Project Structure

```
arc-europe-rsa-demo/
├── dashboard.py             # Main app — FastAPI backend + live dashboard UI
├── setup.py                 # Provisions Telnyx resources (numbers + clawds)
├── start.sh                 # Quick start script
├── AI_ASSISTANT_PROMPTS.md  # Prompts for each language clawd
├── func.toml                # Edge Compute config
├── .env.example             # Config template
└── README.md
```

---

## Language Assistants

| Language | Name | Persona |
|----------|------|---------|
| English | Jacqueline | Reassuring Agent |
| Dutch | Noa | Reassuring Responder |
| French | Eloise | Dialogue Anchor |
| German | Oskar | Steady Advisor |
| Spanish | Alondra | Reassuring Sister |
| Italian | Marco | Friendly Conversationalist |
| Turkish | Azra | Service Specialist |

Prompts are in `AI_ASSISTANT_PROMPTS.md`. Edit them to customize behavior or add languages.

---

## Dashboard Features

- **Active calls** — real-time per-language status with ringing indicator
- **Cases** — all cases with status, vehicle, location, issue type, resolution
- **Conversations** — full AI transcript per call
- **AI Insights** — structured data extracted from each conversation (make, model, VIN, location, membership)
- **WebSocket** — live updates pushed to all connected browsers

---

## Deploy to Telnyx Edge Compute (Always-On, No Tunnel)

```bash
# Install the CLI
npm install -g @telnyx/edge

# Login
telnyx-edge login

# Set all secrets
telnyx-edge secrets add TELNYX_API_KEY KEYxxxxx
telnyx-edge secrets add ASSISTANT_ID_EN clawd-xxxx
telnyx-edge secrets add ASSISTANT_PHONE_EN +1XXXXXXXXXX
# ... repeat for other languages

# Deploy
telnyx-edge deploy
```

The function URL from the deploy output becomes your `PUBLIC_URL_BASE`.

---

## Troubleshooting

**AI not answering?**
Check the phone number is assigned to the AI Assistant in the [Telnyx portal](https://portal.telnyx.com).

**Cases not appearing in dashboard?**
The AI clawd must call the `create_case` webhook tool. Check that `PUBLIC_URL_BASE` is reachable from the internet.

**Webhook not receiving events?**
Make sure your tunnel is running and `PUBLIC_URL_BASE` in `.env` matches the tunnel URL.

**SMS not sending?**
Verify your API key has Messaging permissions in the portal.

---

## License

MIT
