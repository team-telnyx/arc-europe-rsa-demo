#!/usr/bin/env python3
"""
ARC Europe FDE — Setup Script
Provisions all Telnyx resources for the demo:
1. Buy a European phone number
2. Create a Call Control application
3. Create AI Assistants (EN, DE, FR, NL, PL)
4. Configure the number with the application
5. Update .env with all IDs
"""

import os
import sys
import json
import httpx

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # Manual .env loading
    env_path = os.path.join(os.path.dirname(__file__), '.env')
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, _, value = line.partition('=')
                    os.environ.setdefault(key.strip(), value.strip())

TELNYX_API_KEY = os.environ.get("TELNYX_API_KEY", "")
PUBLIC_URL_BASE = os.environ.get("PUBLIC_URL_BASE", "http://localhost:8075")

if not TELNYX_API_KEY:
    print("❌ TELNYX_API_KEY not set. Create a .env file from .env.example")
    sys.exit(1)

TELNYX_API = "https://api.telnyx.com/v2"

def telnyx(method, path, data=None):
    """Make a Telnyx API request."""
    url = f"{TELNYX_API}{path}"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=30) as client:
        if method == "GET":
            resp = client.get(url, headers=headers, params=data)
        elif method == "POST":
            resp = client.post(url, headers=headers, json=data)
        elif method == "PATCH":
            resp = client.patch(url, headers=headers, json=data)
        else:
            raise ValueError(f"Unsupported method: {method}")
        return resp

def load_prompt(language):
    """Load the AI assistant prompt for a given language."""
    prompts_file = os.path.join(os.path.dirname(__file__), "AI_ASSISTANT_PROMPTS.md")
    with open(prompts_file) as f:
        content = f.read()

    # Find the section for this language
    marker = f"## {language}"
    start = content.find(marker)
    if start == -1:
        return None

    # Find the next ## or end of file
    start = content.find("```", start) + 3
    end = content.find("```", start)
    if end == -1:
        end = len(content)

    return content[start:end].strip()

def step1_buy_number():
    """Step 1: Buy a Belgian phone number."""
    print("\n📞 Step 1: Searching for Belgian phone numbers...")

    # Search for available numbers
    resp = telnyx("GET", "/available_phone_numbers", {
        "filter[country_code]": "BE",
        "filter[features]": "voice,sms",
        "filter[limit]": 5,
    })
    numbers = resp.json().get("data", [])

    if not numbers:
        print("  ❌ No Belgian numbers available. Trying Dutch numbers...")
        resp = telnyx("GET", "/available_phone_numbers", {
            "filter[country_code]": "NL",
            "filter[features]": "voice,sms",
            "filter[limit]": 5,
        })
        numbers = resp.json().get("data", [])

    if not numbers:
        print("  ❌ No European numbers available!")
        return None

    chosen = numbers[0]["phone_number"]
    print(f"  Found: {chosen}")

    # Purchase
    print(f"  Purchasing {chosen}...")
    resp = telnyx("POST", "/phone_numbers", {"phone_number": chosen})
    if resp.status_code in (200, 201):
        number_id = resp.json().get("data", {}).get("id", "")
        print(f"  ✅ Purchased {chosen} (ID: {number_id})")
        return chosen
    else:
        print(f"  ❌ Purchase failed: {resp.text[:200]}")
        return None

def step2_create_app():
    """Step 2: Create a Call Control application."""
    print("\n🔧 Step 2: Creating Call Control application...")

    resp = telnyx("POST", "/call_control_applications", {
        "application_name": "ARC Europe Roadside Assistance",
        "webhook_event_url": f"{PUBLIC_URL_BASE}/webhooks/voice",
    })

    if resp.status_code in (200, 201):
        app_data = resp.json().get("data", {})
        app_id = app_data.get("id", "")
        print(f"  ✅ Created application: {app_id}")
        return app_id
    else:
        print(f"  ❌ Failed: {resp.text[:200]}")
        return None

def step3_create_assistant(language, prompt):
    """Step 3: Create an AI Assistant for a language."""
    lang_names = {
        "en": "English",
        "de": "German",
        "fr": "French",
        "nl": "Dutch",
        "pl": "Polish",
    }

    print(f"  Creating {lang_names.get(language, language)} assistant...")

    # Use the Telnyx AI Assistants API
    resp = telnyx("POST", "/ai_assistants", {
        "name": f"ARC Europe RSA - {lang_names.get(language, language)}",
        "description": f"ARC Europe Roadside Assistance agent ({language.upper()})",
        "instructions": prompt,
        "language": language,
        "tools": [
            {
                "type": "send_sms",
                "name": "send_sms",
                "description": "Send an SMS to the caller's phone number with case details, references, or instructions"
            },
            {
                "type": "transfer_call",
                "name": "transfer_call",
                "description": "Transfer the call to a live human agent when the situation requires human judgment or the customer requests it"
            },
            {
                "type": "function",
                "name": "dispatch_provider",
                "description": "Dispatch a roadside assistance service provider to the caller's location",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "description": "Caller's current location"},
                        "issue_type": {"type": "string", "description": "Type of issue: flat_tire, battery, lockout, fuel, engine, ev, accident"},
                        "vehicle_make": {"type": "string", "description": "Vehicle make"},
                        "vehicle_model": {"type": "string", "description": "Vehicle model"},
                        "priority": {"type": "string", "enum": ["standard", "urgent", "emergency"], "description": "Priority level"}
                    },
                    "required": ["location", "issue_type"]
                }
            },
            {
                "type": "function",
                "name": "lookup_membership",
                "description": "Look up a customer's membership or contract details",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "membership_id": {"type": "string", "description": "ARC membership ID (e.g., ARC-DE-44721)"}
                    },
                    "required": ["membership_id"]
                }
            }
        ],
        "ai_insights": {
            "enabled": True,
            "instructions": "Extract the following structured data from the conversation: vehicle make, vehicle model, vehicle registration/plate, VIN (if provided), caller name, location, issue type (flat_tire/battery/lockout/fuel/engine/ev/accident), membership ID, resolution method (HoP/dispatch). Also provide a brief summary and sentiment assessment."
        }
    })

    if resp.status_code in (200, 201):
        assistant_id = resp.json().get("data", {}).get("id", "")
        print(f"  ✅ Created {language.upper()} assistant: {assistant_id}")
        return assistant_id
    else:
        print(f"  ❌ Failed to create {language} assistant: {resp.text[:200]}")
        return None

def step4_configure_number(phone_number, app_id):
    """Step 4: Configure the phone number with the Call Control app."""
    print(f"\n📱 Step 4: Configuring {phone_number}...")

    # Get the number ID
    resp = telnyx("GET", "/phone_numbers", {
        "filter[phone_number]": phone_number,
    })
    numbers = resp.json().get("data", [])
    if not numbers:
        print("  ❌ Number not found")
        return False

    number_id = numbers[0]["id"]

    # Update the number with the Call Control app
    resp = telnyx("PATCH", f"/phone_numbers/{number_id}", {
        "connection_id": app_id,
    })

    if resp.status_code in (200, 201):
        print(f"  ✅ Number configured with Call Control app")
        return True
    else:
        print(f"  ❌ Configuration failed: {resp.text[:200]}")
        return False

def update_env(updates):
    """Update the .env file with new values."""
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    lines = []

    # Read existing .env
    if os.path.exists(env_path):
        with open(env_path) as f:
            lines = f.readlines()

    # Update values
    for key, value in updates.items():
        found = False
        for i, line in enumerate(lines):
            if line.strip().startswith(f"{key}="):
                lines[i] = f"{key}={value}\n"
                found = True
                break
        if not found:
            lines.append(f"{key}={value}\n")

    with open(env_path, "w") as f:
        f.writelines(lines)

    print(f"  ✅ Updated .env with {len(updates)} values")

def main():
    print("🚗 ARC Europe FDE — Setup")
    print("=" * 50)

    # Step 1: Buy number
    phone_number = step1_buy_number()
    if not phone_number:
        print("\n⚠️  Skipping number purchase. Set TELNYX_FROM_NUMBER manually in .env")
        phone_number = os.environ.get("TELNYX_FROM_NUMBER", "")

    # Step 2: Create Call Control app
    app_id = step2_create_app()

    # Step 3: Create AI Assistants
    print("\n🤖 Step 3: Creating AI Assistants...")
    assistants = {}
    languages = ["en", "de", "fr", "nl", "pl"]

    for lang in languages:
        prompt = load_prompt(lang.capitalize() if lang != "en" else "English")
        if prompt:
            assistant_id = step3_create_assistant(lang, prompt)
            if assistant_id:
                assistants[lang] = assistant_id
        else:
            print(f"  ⚠️  No prompt found for {lang}, skipping")

    # Step 4: Configure number
    if phone_number and app_id:
        step4_configure_number(phone_number, app_id)

    # Step 5: Update .env
    print("\n📝 Step 5: Updating .env...")
    env_updates = {}
    if phone_number:
        env_updates["TELNYX_FROM_NUMBER"] = phone_number
    if app_id:
        env_updates["TELNYX_CONNECTION_ID"] = app_id
    for lang, aid in assistants.items():
        env_updates[f"AI_ASSISTANT_{lang.upper()}"] = aid

    if env_updates:
        update_env(env_updates)

    # Summary
    print("\n" + "=" * 50)
    print("✅ Setup Complete!")
    print(f"\n📞 Phone Number: {phone_number or 'NOT SET'}")
    print(f"🔧 Call Control App: {app_id or 'NOT SET'}")
    print(f"🤖 AI Assistants: {len(assistants)}/{len(languages)} created")
    for lang, aid in assistants.items():
        print(f"   {lang.upper()}: {aid}")
    print(f"\n🚀 Start the server with: ./start.sh")

if __name__ == "__main__":
    main()
