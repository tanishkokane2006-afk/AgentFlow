from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.db import close_client, get_db, ping_supabase
from app.tools.document_search import LocalVectorStore, ollama_embed_text

CANDIDATES = [
    {"name": "Aarav Demo", "email": "aarav.demo@example.com", "skills": ["Python", "FastAPI", "MongoDB"], "cgpa": 8.9, "branch": "CSE", "year": 2026, "experience_months": 6},
    {"name": "Meera Sample", "email": "meera.sample@example.com", "skills": ["Python", "Django", "SQL", "Docker"], "cgpa": 8.4, "branch": "CSE", "year": 2026, "experience_months": 4},
    {"name": "Rohan Testuser", "email": "rohan.testuser@example.com", "skills": ["JavaScript", "React", "Node.js"], "cgpa": 8.1, "branch": "IT", "year": 2026, "experience_months": 5},
    {"name": "Priya Mock", "email": "priya.mock@example.com", "skills": ["Python", "Machine Learning", "Pandas", "SQL"], "cgpa": 9.2, "branch": "AI&DS", "year": 2026, "experience_months": 8},
    {"name": "Kabir Example", "email": "kabir.example@example.com", "skills": ["Java", "Spring Boot", "PostgreSQL"], "cgpa": 7.8, "branch": "CSE", "year": 2025, "experience_months": 12},
    {"name": "Ananya Placeholder", "email": "ananya.placeholder@example.com", "skills": ["Python", "LangGraph", "FastAPI", "React"], "cgpa": 8.6, "branch": "IT", "year": 2026, "experience_months": 6},
    {"name": "Vikram Fake", "email": "vikram.fake@example.com", "skills": ["C++", "Python", "Linux"], "cgpa": 7.2, "branch": "ECE", "year": 2026, "experience_months": 2},
    {"name": "Diya Fictional", "email": "diya.fictional@example.com", "skills": ["React", "TypeScript", "Tailwind", "Next.js"], "cgpa": 8.3, "branch": "CSE", "year": 2026, "experience_months": 7},
    {"name": "Arjun Synth", "email": "arjun.synth@example.com", "skills": ["Python", "Flask", "MongoDB", "Redis"], "cgpa": 7.6, "branch": "IT", "year": 2026, "experience_months": 3},
    {"name": "Neha Dummy", "email": "neha.dummy@example.com", "skills": ["Java", "Kotlin", "Android"], "cgpa": 8.0, "branch": "ECE", "year": 2026, "experience_months": 4},
    {"name": "Siddharth Sim", "email": "siddharth.sim@example.com", "skills": ["Python", "PyTorch", "NLP"], "cgpa": 9.0, "branch": "AI&DS", "year": 2026, "experience_months": 9},
    {"name": "Kavya Trial", "email": "kavya.trial@example.com", "skills": ["SQL", "Excel", "Power BI", "Python"], "cgpa": 7.4, "branch": "ME", "year": 2026, "experience_months": 3},
    {"name": "Ishaan Lab", "email": "ishaan.lab@example.com", "skills": ["Go", "Docker", "Kubernetes", "AWS"], "cgpa": 8.5, "branch": "CSE", "year": 2025, "experience_months": 10},
    {"name": "Sneha Sandbox", "email": "sneha.sandbox@example.com", "skills": ["Python", "React", "MongoDB", "Git"], "cgpa": 8.2, "branch": "CSE", "year": 2026, "experience_months": 5},
    {"name": "Dev Virtual", "email": "dev.virtual@example.com", "skills": ["JavaScript", "HTML", "CSS", "Vue"], "cgpa": 6.9, "branch": "IT", "year": 2026, "experience_months": 1},
    {"name": "Riya Proto", "email": "riya.proto@example.com", "skills": ["Python", "FastAPI", "PostgreSQL", "Pytest"], "cgpa": 7.9, "branch": "CSE", "year": 2026, "experience_months": 6},
    {"name": "Karan Mockdata", "email": "karan.mockdata@example.com", "skills": ["C", "Embedded Systems", "RTOS"], "cgpa": 7.7, "branch": "ECE", "year": 2026, "experience_months": 4},
    {"name": "Tanya Fixture", "email": "tanya.fixture@example.com", "skills": ["React", "JavaScript", "Figma", "CSS"], "cgpa": 8.7, "branch": "IT", "year": 2026, "experience_months": 6},
    {"name": "Nikhil Stub", "email": "nikhil.stub@example.com", "skills": ["Python", "Data Engineering", "Spark", "SQL"], "cgpa": 8.1, "branch": "AI&DS", "year": 2026, "experience_months": 5},
    {"name": "Pooja Sampledata", "email": "pooja.sampledata@example.com", "skills": ["Testing", "Selenium", "Python", "Jira"], "cgpa": 7.1, "branch": "ME", "year": 2026, "experience_months": 3},
]

JOB_POSTINGS = [
    {"code": "JOB-101", "title": "Junior Python Backend Engineer", "department": "Engineering", "location": "Bengaluru", "employment_type": "Full-time", "status": "open", "skills_required": ["Python", "FastAPI", "MongoDB"], "min_cgpa": 7.5},
    {"code": "JOB-102", "title": "Frontend React Developer", "department": "Product", "location": "Remote", "employment_type": "Full-time", "status": "open", "skills_required": ["React", "JavaScript", "CSS"], "min_cgpa": 7.0},
    {"code": "JOB-103", "title": "AI / ML Engineer Intern", "department": "Applied AI", "location": "Hyderabad", "employment_type": "Internship", "status": "open", "skills_required": ["Python", "Machine Learning", "NLP"], "min_cgpa": 8.0},
    {"code": "JOB-104", "title": "Full-Stack Engineer (Python + React)", "department": "Engineering", "location": "Pune", "employment_type": "Full-time", "status": "open", "skills_required": ["Python", "React", "MongoDB"], "min_cgpa": 7.5},
    {"code": "JOB-105", "title": "Data Analyst Intern", "department": "Analytics", "location": "Remote", "employment_type": "Internship", "status": "open", "skills_required": ["SQL", "Python", "Power BI"], "min_cgpa": 7.0},
    {"code": "JOB-106", "title": "Cloud & DevOps Trainee", "department": "Platform", "location": "Bengaluru", "employment_type": "Full-time", "status": "open", "skills_required": ["Docker", "Kubernetes", "Linux"], "min_cgpa": 7.5},
    {"code": "JOB-107", "title": "Android Developer", "department": "Mobile", "location": "Gurugram", "employment_type": "Full-time", "status": "closed", "skills_required": ["Java", "Kotlin", "Android"], "min_cgpa": 7.0},
    {"code": "JOB-108", "title": "Embedded Firmware Engineer", "department": "Hardware", "location": "Chennai", "employment_type": "Full-time", "status": "closed", "skills_required": ["C", "Embedded Systems", "RTOS"], "min_cgpa": 7.2},
]

SAMPLE_DOCUMENTS = [
    {
        "id": "doc-policy-eligibility",
        "title": "Campus Hiring Eligibility Policy",
        "category": "policy",
        "content": (
            "Candidates applying for Engineering and Applied AI roles must have a minimum CGPA of 7.5 "
            "for full-time backend and full-stack openings, and 8.0 for AI/ML internships. "
            "Frontend and Data Analyst roles accept candidates with a minimum CGPA of 7.0. "
            "Candidates from CSE, IT, AI&DS, and ECE branches are prioritized for technical roles, "
            "though strong project portfolios from any branch may be reviewed by the hiring panel."
        ),
    },
    {
        "id": "doc-policy-interviews",
        "title": "Interview Process Guidelines",
        "category": "policy",
        "content": (
            "Our standard hiring loop has three stages: (1) a 45-minute technical screening covering "
            "data structures, core language fundamentals, and one past project walkthrough; "
            "(2) a 60-minute practical task or system design round aligned with the target role; "
            "and (3) a 30-minute hiring manager conversation covering collaboration and expectations. "
            "Feedback must be submitted within 48 hours of each interview."
        ),
    },
    {
        "id": "doc-policy-outreach",
        "title": "Candidate Email Outreach Policy",
        "category": "policy",
        "content": (
            "All automated candidate outreach emails MUST remain in draft status until a human "
            "recruiter explicitly approves them. Never send unreviewed emails, never include "
            "unapproved compensation figures, and always specify the role title, next steps, "
            "and an opt-out contact line in every outreach message."
        ),
    },
    {
        "id": "doc-faq-remote",
        "title": "Remote Work and Internship FAQ",
        "category": "faq",
        "content": (
            "Q: Are internships remote or on-site? "
            "A: Data Analyst internships and Frontend roles support remote work across India. "
            "AI/ML internships are hybrid in Hyderabad (two days on-site per week). "
            "Q: Do interns receive a completion certificate and PPO opportunity? "
            "A: Yes, interns completing at least 12 weeks are eligible for a pre-placement offer review."
        ),
    },
    {
        "id": "doc-faq-privacy",
        "title": "Candidate Data Privacy FAQ",
        "category": "faq",
        "content": (
            "Q: How is candidate data stored in AgentFlow? "
            "A: AgentFlow is read-only for candidate and job queries. The assistant cannot modify or "
            "delete candidate records. Only synthetic demo data using @example.com addresses is used "
            "in local development. Real personal data must never be seeded into test environments."
        ),
    },
]


def seed_supabase(reset: bool = False) -> tuple[int, int]:
    ok, err = ping_supabase()
    if not ok:
        raise RuntimeError(err or "Could not connect to Supabase.")

    db = get_db()

    if reset:
        db.table("candidates").delete().neq("email", "").execute()
        db.table("job_postings").delete().neq("code", "").execute()

    db.table("candidates").upsert(CANDIDATES, on_conflict="email").execute()
    db.table("job_postings").upsert(JOB_POSTINGS, on_conflict="code").execute()

    cand_resp = db.table("candidates").select("id", count="exact").execute()
    job_resp = db.table("job_postings").select("id", count="exact").execute()
    return int(cand_resp.count or len(cand_resp.data or [])), int(job_resp.count or len(job_resp.data or []))


def seed_vectors(skip_vectors: bool = False) -> int:
    if skip_vectors:
        return 0
    store = LocalVectorStore(settings.vector_store_path)
    return store.build_and_save(
        SAMPLE_DOCUMENTS,
        embed_fn=ollama_embed_text,
        model_name=settings.ollama_embed_model,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed AgentFlow Supabase Postgres tables and local vector store.")
    parser.add_argument("--reset", action="store_true", help="Clear candidates and job_postings before seeding (destructive).")
    parser.add_argument("--skip-vectors", action="store_true", help="Skip generating document embeddings.")
    parser.add_argument(
        "--vectors-only",
        action="store_true",
        help="Generate only the local vector store using Ollama (does not require Supabase).",
    )
    args = parser.parse_args(argv)

    if args.vectors_only and args.skip_vectors:
        parser.error("--vectors-only cannot be combined with --skip-vectors.")
    if args.vectors_only and args.reset:
        parser.error("--vectors-only cannot be combined with --reset.")

    try:
        if args.vectors_only:
            vec_count = seed_vectors(skip_vectors=False)
            print(f"[OK] Vector store saved to {settings.vector_store_path}: {vec_count} documents")
            return 0

        cand_count, job_count = seed_supabase(reset=args.reset)
        print(f"[OK] Supabase seeded: {cand_count} candidates, {job_count} job postings")

        vec_count = seed_vectors(skip_vectors=args.skip_vectors)
        if not args.skip_vectors:
            print(f"[OK] Vector store saved to {settings.vector_store_path}: {vec_count} documents")
        return 0
    except Exception as exc:
        print(f"[ERROR] Seeding failed: {exc}")
        return 1
    finally:
        if not args.vectors_only:
            close_client()


if __name__ == "__main__":
    raise SystemExit(main())
