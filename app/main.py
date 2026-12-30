from __future__ import annotations

import json
import os
from enum import Enum
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.config import OPENAI_API_KEY, OPENAI_MODEL, OUT
from app.core import ai, db, discover, get_job, list_jobs, profile, save_doc

app = FastAPI(
    title="Sau AI Career Agent",
    version="0.2.0",
    description="Find public career-board jobs, prepare application materials, and track applications.",
)


class Search(BaseModel):
    query: str = ""
    location: str = ""


class JobAction(BaseModel):
    job_id: str | None = None


class ApplicationStatus(str, Enum):
    saved = "saved"
    prepared = "prepared"
    applied = "applied"
    interview = "interview"
    rejected = "rejected"
    offer = "offer"


class Track(BaseModel):
    job_id: str = Field(min_length=1)
    status: ApplicationStatus = ApplicationStatus.prepared
    notes: str = Field(default="", max_length=2000)


@app.get("/")
def home() -> dict[str, Any]:
    return {
        "name": "Sau AI Career Agent",
        "version": app.version,
        "message": "Open /docs to use the API dashboard.",
        "docs": "/docs",
        "health": "/api/health",
    }


@app.get("/api/health")
def health() -> dict[str, Any]:
    try:
        connection = db()
        connection.execute("SELECT 1")
        connection.close()
        database_status = "ok"
    except Exception as exc:
        database_status = f"error: {exc}"
    return {
        "status": "ok" if database_status == "ok" else "degraded",
        "database": database_status,
        "ai_configured": bool(OPENAI_API_KEY),
        "model_configured": bool(OPENAI_MODEL),
        "note": "AI endpoints need a valid provider API key and model. Job discovery needs configured public company boards.",
    }


@app.get("/api/profile")
def get_profile() -> dict[str, Any]:
    try:
        return profile()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/jobs/refresh")
def refresh(search: Search) -> dict[str, Any]:
    try:
        result = discover()
        result["jobs"] = list_jobs(search.query, search.location)
        return result
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/jobs")
def jobs(query: str = "", location: str = "") -> list[dict[str, Any]]:
    return list_jobs(query, location)


def require_job(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found. Configure a company board and refresh jobs first.")
    return job


def validate_action_id(path_id: str, action: JobAction) -> None:
    if action.job_id and action.job_id != path_id:
        raise HTTPException(status_code=422, detail="job_id in request body must match the URL job ID.")


def run_ai(prompt: str, system: str) -> str:
    try:
        return ai(prompt, system)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"AI generation failed: {exc}") from exc


@app.post("/api/jobs/{job_id}/tailor")
def tailor(job_id: str, action: JobAction) -> dict[str, Any]:
    validate_action_id(job_id, action)
    job, candidate = require_job(job_id), profile()
    prompt = (
        f"Candidate profile facts: {json.dumps(candidate, ensure_ascii=False)}\n"
        f"Job: {job['title']} at {job['company']}\n"
        f"Description: {job['description'][:10000]}\n"
        "Write an ATS-friendly resume in Markdown, then a match analysis and missing-skills list. "
        "Mark uncertain details [VERIFY]. Never invent candidate facts."
    )
    output = run_ai(prompt, "Create truthful resumes. Never invent dates, skills, metrics, employers, qualifications or achievements.")
    path = save_doc(output, f"resume_{job_id}.docx")
    return {"resume_draft": output, "docx_file": path, "warning": "Review every detail and all [VERIFY] fields before use."}


@app.post("/api/jobs/{job_id}/prep")
def prep(job_id: str, action: JobAction) -> dict[str, Any]:
    validate_action_id(job_id, action)
    job, candidate = require_job(job_id), profile()
    prompt = (
        f"Candidate profile: {json.dumps(candidate, ensure_ascii=False)}\n"
        f"Job: {job['title']} at {job['company']}\n"
        f"Description: {job['description'][:9000]}\n"
        "Create technical and HR interview questions, answer outlines, study resources and a 5-day study plan. "
        "Label questions as predicted; do not claim they were previously asked without a verifiable source."
    )
    output = run_ai(prompt, "You are a transparent interview preparation researcher.")
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"interview_prep_{job_id}.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(output)
    return {"preparation": output, "file": os.path.relpath(path, os.path.dirname(os.path.dirname(__file__)))}


@app.post("/api/jobs/{job_id}/application-pack")
def application_pack(job_id: str, action: JobAction) -> dict[str, Any]:
    validate_action_id(job_id, action)
    job, candidate = require_job(job_id), profile()
    prompt = (
        f"Candidate: {json.dumps(candidate, ensure_ascii=False)}\n"
        f"Job: {job['title']} at {job['company']}\n"
        f"Official job URL: {job['url']}\n"
        "Draft a concise professional HR application email. Do not invent a contact name or email address."
    )
    draft = run_ai(prompt, "Write a truthful professional recruiter email.")
    content = (
        "# Application checklist\n"
        f"Company: {job['company']}\nRole: {job['title']}\nOfficial application page: {job['url']}\n\n"
        "- [ ] Verify the job is active and eligibility matches\n"
        "- [ ] Review resume and all details\n"
        "- [ ] Review every application form answer\n"
        "- [ ] Submit manually on the official site\n"
        "- [ ] Save confirmation\n\n"
        f"# HR email draft\n{draft}"
    )
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"application_pack_{job_id}.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return {
        "application_pack": content,
        "file": os.path.relpath(path, os.path.dirname(os.path.dirname(__file__))),
        "submission": "Not submitted. Human review and submission are required.",
    }


@app.post("/api/applications")
def track(application: Track) -> dict[str, bool]:
    connection = db()
    exists = connection.execute("SELECT 1 FROM jobs WHERE id = ?", (application.job_id,)).fetchone()
    if not exists:
        connection.close()
        raise HTTPException(status_code=404, detail="Unknown job ID. Refresh jobs before tracking an application.")
    connection.execute(
        "INSERT INTO applications(job_id, status, notes) VALUES (?, ?, ?)",
        (application.job_id, application.status.value, application.notes),
    )
    connection.commit()
    connection.close()
    return {"saved": True}


@app.get("/api/applications")
def applications() -> list[dict[str, Any]]:
    connection = db()
    rows = [dict(row) for row in connection.execute("SELECT * FROM applications ORDER BY created DESC")]
    connection.close()
    return rows
