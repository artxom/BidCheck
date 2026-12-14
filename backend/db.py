"""SQLite repository (WAL mode) for projects, checklist checkpoints, chat messages, token ledger, and settings."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from backend.config import (
    AST_CACHE_DIR,
    DB_PATH,
    IS_FROZEN,
    MEDIA_CACHE_DIR,
    PROVIDER_PRESETS,
    REPORTS_DIR,
    ROLE_DEFINITIONS,
    UPLOADS_DIR,
    ensure_data_dirs,
)
from backend.schemas import (
    ActiveModelStat,
    AppSettings,
    ChatMessage,
    ChecklistItem,
    DocumentSummary,
    InspectionReport,
    ProjectDetail,
    ProviderConfig,
    RoleRouteConfig,
    ScoringCriterionItem,
    ScoringDocSummary,
    ScoringPlan,
    SetupStatus,
    TelemetrySnapshot,
)

_DB_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    ensure_data_dirs()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    with _DB_LOCK:
        conn = get_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'idle',
                target_lot TEXT NOT NULL DEFAULT '',
                tender_doc_json TEXT,
                response_doc_json TEXT,
                scoring_doc_json TEXT,
                scoring_plan_json TEXT,
                report_json TEXT,
                telemetry_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checklist_items (
                project_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                order_index INTEGER NOT NULL DEFAULT 0,
                data_json TEXT NOT NULL,
                PRIMARY KEY (project_id, item_id),
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT UNIQUE NOT NULL,
                project_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                msg_type TEXT NOT NULL DEFAULT 'text',
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS token_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                agent_role TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0.0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );
            """
        )
        # Forward-compatible migration for pre-v0.8.0 SQLite databases
        existing_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "scoring_doc_json" not in existing_cols:
            conn.execute("ALTER TABLE projects ADD COLUMN scoring_doc_json TEXT")
        if "scoring_plan_json" not in existing_cols:
            conn.execute("ALTER TABLE projects ADD COLUMN scoring_plan_json TEXT")
        conn.commit()
        conn.close()


REQUIRED_ROLES: tuple[str, ...] = ("master", "text_worker", "report_assembler")
_ROLE_LABEL_MAP: dict[str, str] = {r["role"]: r["label"] for r in ROLE_DEFINITIONS}


def _is_valid_base_url(url: str) -> bool:
    clean = (url or "").strip().lower()
    return clean.startswith("http://") or clean.startswith("https://")


def evaluate_setup_status(settings: AppSettings | None = None) -> SetupStatus:
    """Evaluate whether the user has completed mandatory LLM API and model selection configuration."""
    cfg = settings if settings is not None else get_settings()
    prov_map = {p.id: p for p in cfg.providers}
    configured_provider_ids = [
        p.id
        for p in cfg.providers
        if p.enabled and _is_valid_base_url(p.base_url) and bool(p.api_key.strip())
    ]
    configured_set = set(configured_provider_ids)
    has_api_key = bool(configured_provider_ids)

    missing_roles: list[str] = []
    issues: list[str] = []
    if not has_api_key:
        issues.append("尚未配置有效的大模型 API（Base URL 与 API Key）")

    vision_route = cfg.routes.get("vision_worker")
    roles_to_check = list(REQUIRED_ROLES)
    if vision_route and vision_route.enabled:
        roles_to_check.append("vision_worker")

    for role_key in roles_to_check:
        label = _ROLE_LABEL_MAP.get(role_key, role_key)
        route = cfg.routes.get(role_key)
        if not route or (role_key in REQUIRED_ROLES and not route.enabled):
            missing_roles.append(role_key)
            issues.append(f"「{label}」未启用")
            continue
        prov = prov_map.get(route.provider_id)
        if not prov or route.provider_id not in configured_set:
            missing_roles.append(role_key)
            prov_name = prov.name if prov else route.provider_id
            issues.append(f"「{label}」所选供应商（{prov_name}）未配置有效 API")
            continue
        if not route.model.strip():
            missing_roles.append(role_key)
            issues.append(f"「{label}」尚未选择模型")

    models_configured = len(missing_roles) == 0
    setup_completed = bool(cfg.setup_completed and has_api_key and models_configured)
    is_configured = bool(setup_completed and has_api_key and models_configured)

    return SetupStatus(
        is_configured=is_configured,
        has_api_key=has_api_key,
        models_configured=models_configured,
        setup_completed=setup_completed,
        configured_provider_ids=configured_provider_ids,
        missing_roles=missing_roles,
        issues=issues,
    )


def _build_default_settings() -> AppSettings:
    # Frozen standalone desktop distribution must never silently pull ambient host env keys;
    # users explicitly configure their own API key & models on first launch.
    env_keys = (
        {}
        if IS_FROZEN
        else {
            "dashscope": os.environ.get("DASHSCOPE_API_KEY", ""),
            "deepseek": os.environ.get("DEEPSEEK_API_KEY", ""),
            "volcengine": os.environ.get("ARK_API_KEY", ""),
            "siliconflow": os.environ.get("SILICONFLOW_API_KEY", ""),
            "openai": os.environ.get("OPENAI_API_KEY", ""),
            "gemini": os.environ.get("GEMINI_API_KEY", ""),
            "openrouter": os.environ.get("OPENROUTER_API_KEY", ""),
        }
    )

    providers: list[ProviderConfig] = []
    active_default_pid = "dashscope"
    for preset in PROVIDER_PRESETS:
        pid = preset["id"]
        key_val = env_keys.get(pid, "")
        if key_val and active_default_pid == "dashscope" and pid != "dashscope":
            active_default_pid = pid
        providers.append(
            ProviderConfig(
                id=pid,
                name=preset["name"],
                base_url=preset["base_url"],
                api_key=key_val,
                currency=preset.get("currency", "CNY"),
                enabled=True,
            )
        )

    routes: dict[str, RoleRouteConfig] = {
        "master": RoleRouteConfig(
            role="master",
            provider_id=active_default_pid,
            model="qwen-max" if active_default_pid == "dashscope" else "deepseek-chat",
            concurrency=2,
            input_price_per_m=2.4,
            output_price_per_m=9.6,
            enabled=True,
        ),
        "text_worker": RoleRouteConfig(
            role="text_worker",
            provider_id=active_default_pid,
            model="qwen-plus" if active_default_pid == "dashscope" else "deepseek-chat",
            concurrency=6,
            input_price_per_m=0.8,
            output_price_per_m=2.0,
            enabled=True,
        ),
        "vision_worker": RoleRouteConfig(
            role="vision_worker",
            provider_id="dashscope",
            model="qwen-vl-plus",
            concurrency=3,
            input_price_per_m=1.5,
            output_price_per_m=4.5,
            enabled=True,
        ),
        "report_assembler": RoleRouteConfig(
            role="report_assembler",
            provider_id=active_default_pid,
            model="qwen-max" if active_default_pid == "dashscope" else "deepseek-chat",
            concurrency=2,
            input_price_per_m=2.4,
            output_price_per_m=9.6,
            enabled=True,
        ),
    }
    return AppSettings(providers=providers, routes=routes, setup_completed=False)


def get_settings() -> AppSettings:
    with _DB_LOCK:
        conn = get_conn()
        row = conn.execute("SELECT value FROM app_kv WHERE key = 'settings'").fetchone()
        if not row:
            defaults = _build_default_settings()
            conn.execute(
                "INSERT INTO app_kv (key, value) VALUES ('settings', ?)",
                (defaults.model_dump_json(),),
            )
            conn.commit()
            conn.close()
            return defaults
        conn.close()
        raw_dict = json.loads(row["value"])
        cfg = AppSettings.model_validate(raw_dict)
        # Seamless upgrade for pre-v0.7.0 databases that already had valid keys + models configured
        if isinstance(raw_dict, dict) and "setup_completed" not in raw_dict:
            probe = evaluate_setup_status(cfg.model_copy(update={"setup_completed": True}))
            if probe.has_api_key and probe.models_configured:
                cfg.setup_completed = True
        return cfg


def save_settings(settings: AppSettings) -> AppSettings:
    normalized = settings.model_copy(deep=True)
    # Never allow persisting setup_completed=True when API keys or required models are incomplete
    if normalized.setup_completed:
        probe = evaluate_setup_status(normalized)
        if not (probe.has_api_key and probe.models_configured):
            normalized.setup_completed = False
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO app_kv (key, value) VALUES ('settings', ?)",
            (normalized.model_dump_json(),),
        )
        conn.commit()
        conn.close()
        return normalized


def create_project(name: str = "新建项目") -> ProjectDetail:
    pid = f"proj_{uuid.uuid4().hex[:10]}"
    ts = now_iso()
    telemetry = TelemetrySnapshot(project_id=pid, stage="idle", stage_label="就绪")
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO projects (id, name, created_at, updated_at, stage, target_lot, telemetry_json)
            VALUES (?, ?, ?, ?, 'idle', '', ?)
            """,
            (pid, name, ts, ts, telemetry.model_dump_json()),
        )
        conn.commit()
        conn.close()
    return get_project(pid)  # type: ignore[return-value]


def list_projects() -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = get_conn()
        rows = conn.execute(
            "SELECT id, name, created_at, updated_at, stage, target_lot, tender_doc_json, response_doc_json, scoring_doc_json, telemetry_json FROM projects ORDER BY updated_at DESC"
        ).fetchall()
        conn.close()

    items: list[dict[str, Any]] = []
    for r in rows:
        tel = json.loads(r["telemetry_json"]) if r["telemetry_json"] else {}
        items.append(
            {
                "id": r["id"],
                "name": r["name"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "stage": r["stage"],
                "target_lot": r["target_lot"],
                "has_tender": bool(r["tender_doc_json"]),
                "has_response": bool(r["response_doc_json"]),
                "has_scoring": bool(r["scoring_doc_json"]),
                "progress_pct": tel.get("progress_pct", 0.0),
                "total_tokens": tel.get("total_tokens", 0),
            }
        )
    return items


def get_project(project_id: str) -> ProjectDetail | None:
    with _DB_LOCK:
        conn = get_conn()
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not row:
            conn.close()
            return None
        chk_rows = conn.execute(
            "SELECT data_json FROM checklist_items WHERE project_id = ? ORDER BY order_index ASC",
            (project_id,),
        ).fetchall()
        msg_rows = conn.execute(
            "SELECT id, project_id, role, content, msg_type, meta_json, created_at FROM messages WHERE project_id = ? ORDER BY seq ASC",
            (project_id,),
        ).fetchall()
        conn.close()

    tender_doc = DocumentSummary.model_validate_json(row["tender_doc_json"]) if row["tender_doc_json"] else None
    response_doc = DocumentSummary.model_validate_json(row["response_doc_json"]) if row["response_doc_json"] else None
    scoring_doc = ScoringDocSummary.model_validate_json(row["scoring_doc_json"]) if row["scoring_doc_json"] else None
    scoring_plan = ScoringPlan.model_validate_json(row["scoring_plan_json"]) if row["scoring_plan_json"] else None
    report = InspectionReport.model_validate_json(row["report_json"]) if row["report_json"] else None
    telemetry = TelemetrySnapshot.model_validate_json(row["telemetry_json"])
    checklist = [ChecklistItem.model_validate_json(cr["data_json"]) for cr in chk_rows]
    messages = [
        ChatMessage(
            id=mr["id"],
            project_id=mr["project_id"],
            role=mr["role"],
            content=mr["content"],
            msg_type=mr["msg_type"],
            meta=json.loads(mr["meta_json"] or "{}"),
            created_at=mr["created_at"],
        )
        for mr in msg_rows
    ]

    return ProjectDetail(
        id=row["id"],
        name=row["name"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        stage=row["stage"],
        target_lot=row["target_lot"],
        tender_doc=tender_doc,
        response_doc=response_doc,
        scoring_doc=scoring_doc,
        scoring_plan=scoring_plan,
        telemetry=telemetry,
        checklist=checklist,
        report=report,
        messages=messages,
    )


def update_project_fields(project_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    kwargs["updated_at"] = now_iso()
    cols = ", ".join(f"{k} = ?" for k in kwargs.keys())
    vals = list(kwargs.values()) + [project_id]
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(f"UPDATE projects SET {cols} WHERE id = ?", vals)
        conn.commit()
        conn.close()


def delete_project(project_id: str) -> bool:
    with _DB_LOCK:
        conn = get_conn()
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        conn.close()

    # Clean project-specific uploaded files & caches
    for folder in (UPLOADS_DIR, MEDIA_CACHE_DIR, REPORTS_DIR):
        for p in folder.glob(f"*{project_id}*"):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
    for p in AST_CACHE_DIR.glob(f"{project_id}*"):
        p.unlink(missing_ok=True)
    return cur.rowcount > 0


def save_checklist(project_id: str, items: list[ChecklistItem]) -> None:
    with _DB_LOCK:
        conn = get_conn()
        conn.execute("DELETE FROM checklist_items WHERE project_id = ?", (project_id,))
        conn.executemany(
            "INSERT INTO checklist_items (project_id, item_id, order_index, data_json) VALUES (?, ?, ?, ?)",
            [(project_id, it.item_id, idx, it.model_dump_json()) for idx, it in enumerate(items)],
        )
        conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now_iso(), project_id))
        conn.commit()
        conn.close()


def upsert_checklist_item(project_id: str, item: ChecklistItem) -> None:
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT OR REPLACE INTO checklist_items (project_id, item_id, order_index, data_json)
            VALUES (?, ?, ?, ?)
            """,
            (project_id, item.item_id, item.order_index, item.model_dump_json()),
        )
        conn.commit()
        conn.close()


def save_scoring_plan(project_id: str, plan: ScoringPlan | None) -> None:
    update_project_fields(
        project_id,
        scoring_plan_json=plan.model_dump_json() if plan is not None else None,
    )


def update_scoring_criterion(project_id: str, updated: ScoringCriterionItem) -> ScoringPlan | None:
    """Atomically update one criterion inside projects.scoring_plan_json under _DB_LOCK."""
    with _DB_LOCK:
        conn = get_conn()
        row = conn.execute(
            "SELECT scoring_plan_json FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if not row or not row["scoring_plan_json"]:
            conn.close()
            return None
        plan = ScoringPlan.model_validate_json(row["scoring_plan_json"])
        replaced = False
        for i, c in enumerate(plan.criteria):
            if c.criterion_id == updated.criterion_id:
                plan.criteria[i] = updated
                replaced = True
                break
        if not replaced:
            plan.criteria.append(updated)
        conn.execute(
            "UPDATE projects SET scoring_plan_json = ?, updated_at = ? WHERE id = ?",
            (plan.model_dump_json(), now_iso(), project_id),
        )
        conn.commit()
        conn.close()
        return plan


def append_message(
    project_id: str,
    role: str,
    content: str,
    msg_type: str = "text",
    meta: dict[str, Any] | None = None,
) -> ChatMessage:
    mid = f"msg_{uuid.uuid4().hex[:10]}"
    ts = now_iso()
    meta_dict = meta or {}
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO messages (id, project_id, role, content, msg_type, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (mid, project_id, role, content, msg_type, json.dumps(meta_dict, ensure_ascii=False), ts),
        )
        conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (ts, project_id))
        conn.commit()
        conn.close()

    return ChatMessage(
        id=mid,
        project_id=project_id,
        role=role,  # type: ignore[arg-type]
        content=content,
        msg_type=msg_type,  # type: ignore[arg-type]
        meta=meta_dict,
        created_at=ts,
    )


def record_token_usage(
    project_id: str,
    agent_role: str,
    provider_id: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost: float,
    duration_ms: int,
) -> None:
    with _DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO token_ledger (project_id, agent_role, provider_id, model, prompt_tokens, completion_tokens, cost, duration_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (project_id, agent_role, provider_id, model, prompt_tokens, completion_tokens, cost, duration_ms, now_iso()),
        )
        conn.commit()
        conn.close()


def aggregate_project_tokens(project_id: str, active_calls_map: dict[str, int] | None = None) -> tuple[int, int, float, list[ActiveModelStat]]:
    role_labels = {r["role"]: r["label"] for r in ROLE_DEFINITIONS}
    with _DB_LOCK:
        conn = get_conn()
        rows = conn.execute(
            """
            SELECT agent_role, model,
                   COUNT(*) AS calls,
                   SUM(prompt_tokens) AS p_tok,
                   SUM(completion_tokens) AS c_tok,
                   SUM(cost) AS total_cost
            FROM token_ledger
            WHERE project_id = ?
            GROUP BY agent_role, model
            """,
            (project_id,),
        ).fetchall()
        conn.close()

    p_sum, c_sum, cost_sum = 0, 0, 0.0
    stats: list[ActiveModelStat] = []
    seen_roles: set[str] = set()
    active_map = active_calls_map or {}

    for r in rows:
        role = r["agent_role"]
        seen_roles.add(role)
        pt = int(r["p_tok"] or 0)
        ct = int(r["c_tok"] or 0)
        cs = float(r["total_cost"] or 0.0)
        p_sum += pt
        c_sum += ct
        cost_sum += cs
        stats.append(
            ActiveModelStat(
                role=role,
                role_label=role_labels.get(role, role),
                model=r["model"],
                active_calls=active_map.get(role, 0),
                total_calls=int(r["calls"] or 0),
                prompt_tokens=pt,
                completion_tokens=ct,
                total_tokens=pt + ct,
                cost=round(cs, 4),
            )
        )

    # Also surface currently active calls even before their first token ledger write completes
    if active_map:
        settings = get_settings()
        for role, cnt in active_map.items():
            if cnt > 0 and role not in seen_roles:
                route = settings.routes.get(role)
                stats.append(
                    ActiveModelStat(
                        role=role,
                        role_label=role_labels.get(role, role),
                        model=route.model if route else "",
                        active_calls=cnt,
                    )
                )

    return p_sum, c_sum, round(cost_sum, 4), stats


def get_storage_stats() -> dict[str, Any]:
    total_bytes = 0
    for folder in (UPLOADS_DIR, AST_CACHE_DIR, MEDIA_CACHE_DIR, REPORTS_DIR):
        if folder.exists():
            for p in folder.rglob("*"):
                if p.is_file():
                    total_bytes += p.stat().st_size
    return {"cache_bytes": total_bytes, "cache_mb": round(total_bytes / (1024 * 1024), 2)}


def clear_media_and_report_caches() -> dict[str, Any]:
    freed = 0
    for folder in (MEDIA_CACHE_DIR, REPORTS_DIR):
        if folder.exists():
            for p in folder.rglob("*"):
                if p.is_file():
                    freed += p.stat().st_size
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
    return {"freed_mb": round(freed / (1024 * 1024), 2)}
