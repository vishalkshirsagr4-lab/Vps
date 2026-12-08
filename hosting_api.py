"""Authenticated control-plane API for VPS hosting workers.

This module manages worker registration, heartbeats and deployment jobs.
It deliberately does NOT execute customer code or download customer projects.
A separately hardened worker runtime is required for that.
"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from flask import jsonify, request
from sqlalchemy import DateTime, Integer, String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

log = logging.getLogger("vps-hosting-api")

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
if not DATABASE_URL:
    DATABASE_URL = "sqlite:///./users.db"

engine_options = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite"):
    engine_options["connect_args"] = {"check_same_thread": False}
engine = create_engine(DATABASE_URL, **engine_options)
Session = sessionmaker(bind=engine, expire_on_commit=False)


class HostingBase(DeclarativeBase):
    pass


class Worker(HostingBase):
    __tablename__ = "hosting_workers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    runtimes: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    cpu_limit: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    memory_mb: Mapped[int] = mapped_column(Integer, default=512, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="online", nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Deployment(HostingBase):
    __tablename__ = "hosting_deployments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime: Mapped[str] = mapped_column(String(16), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_ref: Mapped[str] = mapped_column(Text, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DeploymentJob(HostingBase):
    __tablename__ = "hosting_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    deployment_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    result: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


HostingBase.metadata.create_all(engine)


def _now():
    return datetime.now(timezone.utc)


def _is_recent(last_seen, now):
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    return (now - last_seen).total_seconds() < 180


def _json(value):
    try:
        return json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def _manager_authorized():
    configured = os.getenv("MANAGER_API_KEY", "").strip()
    supplied = request.headers.get("Authorization", "")
    if len(configured) < 32 or not supplied.startswith("Bearer "):
        return False
    return hmac.compare_digest(supplied[7:].strip(), configured)


def _worker_from_request(session):
    supplied = request.headers.get("Authorization", "")
    if not supplied.startswith("Bearer "):
        return None
    digest = hashlib.sha256(supplied[7:].strip().encode()).hexdigest()
    return session.scalar(select(Worker).where(Worker.token_hash == digest))


def _error(message, status):
    return jsonify({"ok": False, "error": message}), status


def _valid_github_source(value):
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname != "github.com":
        return False
    if parsed.username or parsed.password or not parsed.path.strip("/"):
        return False
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    return len(parts) >= 2 and all(part not in (".", "..") for part in parts)


def register_hosting_routes(app):
    @app.get("/api/v1/manager/overview")
    def hosting_overview():
        if not _manager_authorized():
            return _error("Unauthorized", 401)
        now = _now()
        with Session() as session:
            workers = session.scalars(select(Worker)).all()
            deployments = session.scalars(select(Deployment)).all()
            jobs = session.scalars(select(DeploymentJob)).all()
            return jsonify({
                "ok": True,
                "workers": {
                    "total": len(workers),
                    "online": sum(1 for w in workers if w.last_seen and _is_recent(w.last_seen, now)),
                },
                "deployments": {
                    "total": len(deployments),
                    "queued": sum(1 for d in deployments if d.status == "queued"),
                    "running": sum(1 for d in deployments if d.status == "running"),
                    "failed": sum(1 for d in deployments if d.status == "failed"),
                },
                "jobs": {"queued": sum(1 for j in jobs if j.status == "queued")},
            })

    @app.post("/api/v1/workers/register")
    def register_worker():
        if not _manager_authorized():
            return _error("Unauthorized", 401)
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip()
        runtimes = body.get("runtimes", [])
        if not name or len(name) > 64:
            return _error("name must contain 1-64 characters", 400)
        if not isinstance(runtimes, list) or not runtimes or any(x not in ("python", "node") for x in runtimes):
            return _error("runtimes must contain python and/or node", 400)
        try:
            cpu_limit = int(body.get("cpu_limit", 1))
            memory_mb = int(body.get("memory_mb", 512))
        except (TypeError, ValueError):
            return _error("cpu_limit and memory_mb must be integers", 400)
        if not 1 <= cpu_limit <= 64 or not 256 <= memory_mb <= 262144:
            return _error("worker capacity is outside accepted limits", 400)

        worker_id = str(uuid.uuid4())
        worker_token = secrets.token_urlsafe(36)
        now = _now()
        worker = Worker(
            id=worker_id,
            name=name,
            token_hash=hashlib.sha256(worker_token.encode()).hexdigest(),
            runtimes=json.dumps(sorted(set(runtimes))),
            cpu_limit=cpu_limit,
            memory_mb=memory_mb,
            status="online",
            last_seen=now,
            created_at=now,
        )
        with Session.begin() as session:
            session.add(worker)
        return jsonify({
            "ok": True,
            "worker_id": worker_id,
            "worker_token": worker_token,
            "warning": "Save this token securely. It is shown only once.",
        }), 201

    @app.post("/api/v1/workers/heartbeat")
    def worker_heartbeat():
        with Session.begin() as session:
            worker = _worker_from_request(session)
            if worker is None:
                return _error("Unauthorized worker", 401)
            worker.last_seen = _now()
            worker.status = "online"
            body = request.get_json(silent=True) or {}
            if isinstance(body.get("status"), str) and body["status"] in ("online", "busy", "maintenance"):
                worker.status = body["status"]
            return jsonify({"ok": True, "worker_id": worker.id, "status": worker.status})

    @app.get("/api/v1/worker/jobs")
    def worker_jobs():
        with Session.begin() as session:
            worker = _worker_from_request(session)
            if worker is None:
                return _error("Unauthorized worker", 401)
            worker.last_seen = _now()
            job = session.scalar(
                select(DeploymentJob)
                .where(DeploymentJob.worker_id == worker.id, DeploymentJob.status == "queued")
                .order_by(DeploymentJob.created_at)
                .limit(1)
            )
            if job is None:
                return jsonify({"ok": True, "job": None})
            job.status = "running"
            job.updated_at = _now()
            deployment = session.get(Deployment, job.deployment_id)
            if deployment:
                deployment.status = "running" if job.action == "deploy" else deployment.status
                deployment.updated_at = _now()
            return jsonify({
                "ok": True,
                "job": {
                    "id": job.id,
                    "deployment_id": job.deployment_id,
                    "action": job.action,
                    "payload": _json(job.payload),
                },
            })

    @app.post("/api/v1/worker/jobs/<job_id>/result")
    def worker_job_result(job_id):
        body = request.get_json(silent=True) or {}
        status = body.get("status")
        if status not in ("completed", "failed"):
            return _error("status must be completed or failed", 400)
        result_text = str(body.get("result", ""))[:4000]
        with Session.begin() as session:
            worker = _worker_from_request(session)
            if worker is None:
                return _error("Unauthorized worker", 401)
            job = session.get(DeploymentJob, job_id)
            if job is None or job.worker_id != worker.id:
                return _error("Job not found", 404)
            if job.status != "running":
                return _error("Job is not running", 409)
            job.status = status
            job.result = result_text
            job.updated_at = _now()
            deployment = session.get(Deployment, job.deployment_id)
            if deployment:
                deployment.status = "failed" if status == "failed" else ("running" if job.action == "deploy" else "stopped")
                deployment.updated_at = _now()
            return jsonify({"ok": True, "job_id": job.id, "status": job.status})

    @app.post("/api/v1/deployments")
    def create_deployment():
        if not _manager_authorized():
            return _error("Unauthorized", 401)
        body = request.get_json(silent=True) or {}
        owner_id = str(body.get("owner_id", "")).strip()
        name = str(body.get("name", "")).strip()
        runtime = body.get("runtime")
        source_type = body.get("source_type")
        source_ref = str(body.get("source_ref", "")).strip()
        if not owner_id.isdigit():
            return _error("owner_id must be a numeric Telegram user ID", 400)
        if not name or len(name) > 64:
            return _error("name must contain 1-64 characters", 400)
        if runtime not in ("python", "node"):
            return _error("runtime must be python or node", 400)
        if source_type not in ("github", "telegram_file"):
            return _error("source_type must be github or telegram_file", 400)
        if not source_ref or len(source_ref) > 500:
            return _error("source_ref is required and must be at most 500 characters", 400)
        if source_type == "github" and not _valid_github_source(source_ref):
            return _error("source_ref must be an HTTPS github.com repository URL", 400)
        if source_type == "telegram_file" and len(source_ref) > 200:
            return _error("invalid Telegram file reference", 400)

        now = _now()
        with Session.begin() as session:
            workers = session.scalars(select(Worker).where(Worker.status == "online")).all()
            eligible = []
            for worker in workers:
                if not _is_recent(worker.last_seen, now):
                    continue
                if runtime in _json(worker.runtimes if worker.runtimes.startswith("[") else "[]"):
                    eligible.append(worker)
            if not eligible:
                return _error("No online worker supports this runtime. Register a worker first.", 409)
            worker = max(eligible, key=lambda w: w.cpu_limit * w.memory_mb)
            deployment_id = str(uuid.uuid4())
            job_id = str(uuid.uuid4())
            deployment = Deployment(
                id=deployment_id, owner_id=owner_id, name=name, runtime=runtime,
                source_type=source_type, source_ref=source_ref, worker_id=worker.id,
                status="queued", created_at=now, updated_at=now,
            )
            job = DeploymentJob(
                id=job_id, worker_id=worker.id, deployment_id=deployment_id,
                action="deploy",
                payload=json.dumps({"runtime": runtime, "source_type": source_type, "source_ref": source_ref, "name": name}),
                status="queued", result="", created_at=now, updated_at=now,
            )
            session.add_all([deployment, job])
        return jsonify({
            "ok": True,
            "deployment_id": deployment_id,
            "job_id": job_id,
            "worker_id": worker.id,
            "status": "queued",
            "note": "Queued only. Customer code is not executed until a hardened worker runtime is installed.",
        }), 202

    @app.get("/api/v1/deployments")
    def list_deployments():
        if not _manager_authorized():
            return _error("Unauthorized", 401)
        owner_id = request.args.get("owner_id", "").strip()
        with Session() as session:
            query = select(Deployment).order_by(Deployment.created_at.desc()).limit(100)
            if owner_id:
                query = query.where(Deployment.owner_id == owner_id)
            rows = session.scalars(query).all()
            return jsonify({"ok": True, "deployments": [{
                "id": d.id, "owner_id": d.owner_id, "name": d.name,
                "runtime": d.runtime, "worker_id": d.worker_id,
                "status": d.status, "created_at": d.created_at.isoformat(),
            } for d in rows]})
