#!/bin/bash
# ARC Europe Roadside Assistance — Start
set -e
cd "$(dirname "$0")"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}🚗 ARC Europe Roadside Assistance Demo${NC}"
echo ""

if [ ! -f .env ]; then
    echo -e "${YELLOW}⚠ No .env found. Run:${NC}"
    echo "  cp .env.example .env"
    echo "  # Edit .env with your TELNYX_API_KEY"
    echo "  python3 setup.py"
    exit 1
fi
source .env

if [ -z "$TELNYX_API_KEY" ]; then
    echo -e "${RED}✗ TELNYX_API_KEY not set in .env${NC}"
    exit 1
fi
echo -e "${GREEN}✓ API key configured${NC}"

echo -e "${BLUE}Installing dependencies...${NC}"
pip install fastapi "uvicorn[standard]" httpx python-dotenv 2>/dev/null || \
pip3 install fastapi "uvicorn[standard]" httpx python-dotenv 2>/dev/null
echo -e "${GREEN}✓ Dependencies ready${NC}"

PORT=${PORT:-8075}
echo ""
echo -e "${GREEN}Starting server...${NC}"
echo -e "  Dashboard: ${BLUE}http://localhost:${PORT}${NC}"
echo -e "  Webhook:   ${BLUE}${PUBLIC_URL_BASE}/webhook${NC}"
echo ""

python3 dashboard.py
