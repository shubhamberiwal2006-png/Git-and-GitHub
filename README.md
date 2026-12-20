# Git-and-GitHub
Flask application with JSON API, registration form, and MongoDB integration.

On Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Set MONGODB_URI in .env to a private MongoDB URI.
python3 app.py
```

Open http://127.0.0.1:5000/ or /api. Never commit .env or SSH private keys.
