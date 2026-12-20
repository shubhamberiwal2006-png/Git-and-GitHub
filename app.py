"""Workshop registration with a file-backed API and MongoDB storage."""

import json
import os
import re
import secrets
import sys
import warnings
from datetime import datetime, timezone
from functools import lru_cache
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from pymongo import MongoClient
from pymongo.errors import PyMongoError

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")


def configure_terminal(app):
    """Read a password only in the terminal, never at import or inside a request."""
    template_path = ROOT / "atlas.local"
    uri = app.config["MONGODB_URI"]
    if not uri and template_path.is_file():
        uri = template_path.read_text(encoding="utf-8").strip()
    if not uri:
        return
    if "<db_password>" in uri:
        if not sys.stdin.isatty():
            raise SystemExit("Run in a terminal or set MONGODB_URI privately.")
        parts = urlsplit(uri)
        if (parts.scheme != "mongodb+srv" or not parts.hostname
                or not parts.hostname.endswith(".mongodb.net")
                or parts.password != "<db_password>" or uri.count("<db_password>") != 1):
            raise SystemExit("Check the Atlas driver URI template.")
        print("MongoDB Atlas host:", parts.hostname)
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            try:
                password = getpass("Database password (hidden, Enter to skip): ")
            except (EOFError, KeyboardInterrupt, GetPassWarning):
                raise SystemExit("Password entry cancelled.") from None
        if not password:
            app.config["MONGODB_URI"] = ""
            print("Database disabled. The form and /api are available for preview.")
            return
        uri = uri.replace("<db_password>", quote_plus(password))
    app.config["MONGODB_URI"] = uri


def read_workshops(path):
    """Read a fresh copy so a file edit is visible on the next request."""
    with Path(path).open(encoding="utf-8") as source:
        items = json.load(source)
    if not isinstance(items, list) or not items:
        raise ValueError("Expected a list of workshops")
    seen = set()
    for item in items:
        if not (isinstance(item, dict) and isinstance(item.get("id"), str)
                and item["id"] and item["id"] not in seen
                and isinstance(item.get("title"), str) and item["title"]
                and type(item.get("minutes")) is int and item["minutes"] > 0):
            raise ValueError("Invalid workshop")
        seen.add(item["id"])
    return items


@lru_cache(maxsize=1)
def mongo_client(uri):
    # Reuse PyMongo's connection pool instead of reconnecting for every form.
    # Allow up to 5 seconds to find or reach a server and 10 seconds for the write.
    # This keeps the interactive form responsive when the lab database is offline.
    return MongoClient(uri, appname="DevOpsWorkshop", serverSelectionTimeoutMS=5000,
                       connectTimeoutMS=5000, timeoutMS=10000)


def registrations(app):
    uri = app.config["MONGODB_URI"]
    if not uri:
        raise ValueError("Missing database configuration")
    database = mongo_client(uri)[app.config["MONGODB_DATABASE"]]
    return database[app.config["MONGODB_COLLECTION"]]


def validate(values, choices):
    if not 2 <= len(values["name"]) <= 80:
        return "Enter a name between 2 and 80 characters."
    email = values["email"]
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "Enter a valid email address."
    if values["workshop"] not in choices:
        return "Choose a workshop from the list."
    return None


def create_app(config=None, *, collection=None):
    """Use PyMongo by default or a connected collection supplied by the caller."""
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
        WORKSHOPS_FILE=ROOT / "data" / "workshops.json",
        MONGODB_URI=os.getenv("MONGODB_URI", "").strip(),
        MONGODB_DATABASE=os.getenv("MONGODB_DATABASE") or "devops_lab",
        MONGODB_COLLECTION=os.getenv("MONGODB_COLLECTION") or "registrations",
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if config:
        app.config.update(config)

    @app.get("/api")
    def api():
        try:
            return jsonify(read_workshops(app.config["WORKSHOPS_FILE"]))
        except (OSError, ValueError):
            return jsonify(error="The workshop list is unavailable."), 500

    @app.route("/", methods=["GET", "POST"])
    def register():
        fields = ("name", "email", "workshop")
        values = {field: request.form.get(field, "").strip() for field in fields}
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(24)
        workshops = []

        def form(error=None, status=200):
            return render_template("form.html", workshops=workshops,
                                   values=values, error=error), status

        try:
            workshops = read_workshops(app.config["WORKSHOPS_FILE"])
        except (OSError, ValueError):
            return form("The workshop list is unavailable. Please try again later.", 500)
        if request.method == "GET":
            return form()

        token = request.form.get("csrf", "")
        if not token.isascii() or not secrets.compare_digest(token, session["csrf"]):
            return form("The form expired. Please submit it again.", 400)
        choices = {item["id"]: item["title"] for item in workshops}
        error = validate(values, choices)
        if error:
            return form(error, 400)

        record = {
            "name": values["name"],
            "email": values["email"].lower(),
            "workshop": values["workshop"],
            "submitted_at": datetime.now(timezone.utc),
        }
        if collection is None and not app.config["MONGODB_URI"]:
            return form("Database not configured. Set MONGODB_URI and restart Flask.", 503)
        try:
            target = registrations(app) if collection is None else collection
            result = target.insert_one(record)
            if not result.acknowledged:
                return form("The database did not confirm your registration.", 503)
        except (PyMongoError, ValueError, TypeError) as exc:
            # Never show connection strings or raw driver errors on the page.
            app.logger.warning("Registration failed (%s)", type(exc).__name__)
            return form("Could not save your registration. Please try again later.", 503)

        session["registered"] = choices[values["workshop"]]
        session.pop("csrf", None)
        return redirect(url_for("success"), code=303)

    @app.get("/success")
    def success():
        workshop = session.pop("registered", None)
        if not workshop:
            return redirect(url_for("register"))
        return render_template("success.html", workshop=workshop)

    @app.get("/todo")
    def todo():
        return render_template("todo.html", error=None)

    @app.post("/submittodoitem")
    def submit_todo_item():
        payload = request.get_json(silent=True) if request.is_json else request.form
        if not isinstance(payload, (dict,)) and not hasattr(payload, "get"):
            return jsonify(error="Invalid request."), 400
        item_name = payload.get("itemName", "")
        description = payload.get("itemDescription", "")
        def error(message, code):
            if request.is_json:
                return jsonify(error=message), code
            return render_template("todo.html", error=message), code
        if not isinstance(item_name, str) or not isinstance(description, str):
            return error("Enter valid item details.", 400)
        item_name, description = item_name.strip(), description.strip()
        if not item_name or not description or len(item_name)>120 or len(description)>1000:
            return error("Enter a name and description within the allowed lengths.", 400)

        record = {"itemName": item_name, "itemDescription": description,
                  "createdAt": datetime.now(timezone.utc)}
        for field in ("itemId", "itemUuid", "itemHash"):
            value = payload.get(field, "")
            if not isinstance(value, str) or len(value) > 128:
                return error("Invalid optional item field.", 400)
            if value.strip():
                record[field] = value.strip()
        try:
            if not app.config["MONGODB_URI"] and collection is None:
                raise ValueError("Database not configured")
            target = mongo_client(app.config["MONGODB_URI"])[app.config["MONGODB_DATABASE"]]["todo_items"] if collection is None else collection
            result = target.insert_one(record)
            if not result.acknowledged:
                return error("Database did not confirm the save.", 503)
        except (PyMongoError, TypeError, ValueError):
            return error("Could not save item. Check the database connection.", 503)
        return jsonify(message="Item submitted successfully", id=str(result.inserted_id)), 201

    return app


app = create_app()

if __name__ == "__main__":
    configure_terminal(app)
    app.run(host="127.0.0.1", port=5000, debug=False)
