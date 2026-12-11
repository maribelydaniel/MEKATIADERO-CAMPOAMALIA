#!/bin/bash
cd "$(dirname "$0")"
[ -d venv ] || python3 -m venv venv
source venv/bin/activate
python -c "import flask" 2>/dev/null || pip install -q -r requirements.txt
python app.py
