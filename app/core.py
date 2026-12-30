from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import requests
from docx import Document
from openai import OpenAI

from app.config import BASE, DATA, DB, OPENAI_API_KEY, OPENAI_MODEL, OUT

REQUEST_TIMEOUT = 20
PLACEHOLDER_PREFIX = "REPLACE_"


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required configuration file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"Expected a JSON object in {path}")
    return value


def profile() -> dict[str, Any]:
    return _read_json(os.path.join(DATA, "profile.json"))


def db() -> sqlite3.Connection:
    os.makedirs(DATA, exist_ok=True)
    connection = sqlite3.connect(DB, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, source TEXT, company TEXT, title TEXT,
            location TEXT, url TEXT, description TEXT, score INTEGER
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS applications(
            id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, status TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '', created TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(job_id) REFERENCES jobs(id)
        )"""
    )
    connection.commit()
    return connection


def ai(prompt: str, system: str = "You are a truthful job-search assistant. Never invent candidate facts.") -> str:
    if not OPENAI_API_KEY:
        raise RuntimeError("AI is not configured. Add OPENAI_API_KEY to .env and restart the server.")
    if not OPENAI_MODEL:
        raise RuntimeError("OPENAI_MODEL is empty. Set an API-supported model in .env.")
    client = OpenAI(api_key=OPENAI_API_KEY)
    response = client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0.25,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    )
    result = response.choices[0].message.content
    if not result:
        raise RuntimeError("The AI provider returned an empty response.")
    return result


def _job_id(company: str, title: str, url: str) -> str:
    return hashlib.sha1(f"{company}|{title}|{url}".encode("utf-8")).hexdigest()[:16]


def _request_json(url: str) -> Any:
    response = requests.get(
        url,
        headers={"User-Agent": "Sau-AI-Career-Agent/0.2 (public-career-board-client)"},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def discover() -> dict[str, Any]:
    config = _read_json(os.path.join(DATA, "company_boards.json"))
    found: list[dict[str, Any]] = []
    errors: list[str] = []
    configured_boards = 0

    for board in config.get("greenhouse", []):
        token = str(board.get("board_token", "")).strip()
        company = str(board.get("company", "")).strip()
        if not token or token.startswith(PLACEHOLDER_PREFIX) or not company or company.lower().startswith("replace"):
            continue
        configured_boards += 1
        try:
            data = _request_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
            for item in data.get("jobs", []):
                location = item.get("location") or {}
                title = str(item.get("title", ""))
                url = str(item.get("absolute_url", ""))
                found.append({
                    "id": _job_id(company, title, url), "source": "Greenhouse",
                    "company": company, "title": title,
                    "location": str(location.get("name", "")),
                    "url": url, "description": str(item.get("content", "")),
                })
        except (requests.RequestException, ValueError, TypeError) as exc:
            errors.append(f"Greenhouse board '{company}': {exc}")

    for board in config.get("lever", []):
        site = str(board.get("site", "")).strip()
        company = str(board.get("company", "")).strip()
        if not site or site.startswith(PLACEHOLDER_PREFIX) or not company or company.lower().startswith("replace"):
            continue
        configured_boards += 1
        try:
            data = _request_json(f"https://api.lever.co/v0/postings/{site}?mode=json")
            if not isinstance(data, list):
                raise ValueError("Unexpected Lever API response")
            for item in data:
                categories = item.get("categories") or {}
                title = str(item.get("text", ""))
                url = str(item.get("hostedUrl", ""))
                description = " ".join(filter(None, [
                    str(item.get("descriptionPlain", "")),
                    str(item.get("additionalPlain", "")),
                ]))
                found.append({
                    "id": _job_id(company, title, url), "source": "Lever",
                    "company": company, "title": title,
                    "location": str(categories.get("location", "")),
                    "url": url, "description": description,
                })
        except (requests.RequestException, ValueError, TypeError) as exc:
            errors.append(f"Lever board '{company}': {exc}")

    candidate = profile()
    skills = candidate.get("skills", [])
    roles = candidate.get("preferences", {}).get("roles", [])
    terms = set(re.findall(r"[a-z0-9+#.]+", " ".join(map(str, skills + roles)).lower()))

    connection = db()
    for job in found:
        searchable = (job["title"] + " " + job["description"]).lower()
        job["score"] = min(100, round(100 * sum(term in searchable for term in terms) / max(1, len(terms))))
        connection.execute(
            """INSERT OR REPLACE INTO jobs
            (id, source, company, title, location, url, description, score)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (job["id"], job["source"], job["company"], job["title"], job["location"],
             job["url"], job["description"], job["score"]),
        )
    connection.commit()
    connection.close()
    return {
        "total_found": len(found),
        "configured_boards": configured_boards,
        "errors": errors,
        "message": None if configured_boards else
            "No company boards configured. Edit data/company_boards.json with public Greenhouse/Lever board IDs.",
    }


def list_jobs(query: str = "", location: str = "") -> list[dict[str, Any]]:
    connection = db()
    rows = [dict(row) for row in connection.execute("SELECT * FROM jobs ORDER BY score DESC, company, title")]
    connection.close()
    query, location = query.casefold().strip(), location.casefold().strip()
    return [
        row for row in rows
        if query in " ".join(str(row[key]) for key in ("title", "description", "company")).casefold()
        and location in " ".join(str(row[key]) for key in ("location", "company")).casefold()
    ]


def get_job(job_id: str) -> dict[str, Any] | None:
    connection = db()
    row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    connection.close()
    return dict(row) if row else None


def save_doc(content: str, name: str) -> str:
    os.makedirs(OUT, exist_ok=True)
    safe_name = Path(name).name
    if not safe_name.endswith(".docx"):
        safe_name += ".docx"
    path = os.path.join(OUT, safe_name)
    document = Document()
    for line in content.splitlines():
        value = line.strip()
        if not value:
            continue
        if value.startswith("# "):
            document.add_heading(value[2:], 0)
        elif value.startswith("## "):
            document.add_heading(value[3:], 1)
        elif value.startswith("### "):
            document.add_heading(value[4:], 2)
        elif value.startswith("- "):
            document.add_paragraph(value[2:], style="List Bullet")
        else:
            document.add_paragraph(value.replace("**", ""))
    document.save(path)
    return os.path.relpath(path, BASE)
