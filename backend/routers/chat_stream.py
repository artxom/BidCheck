"""Master Agent Chat, Plan Trigger, Inspection Run Trigger, and SSE Telemetry Stream Routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from backend.agents.master_agent import (
    cancel_project_task,
    generate_inspection_plan,
    handle_user_chat,
    launch_background_inspection,
    launch_background_plan,
)
from backend.db import append_message, get_project
from backend.llm.gateway import EVENT_BUS, LLM_GATEWAY

router = APIRouter(prefix="/api/projects/{project_id}", tags=["chat & stream"])


class ChatRequest(BaseModel):
    message: str


class PlanRequest(BaseModel):
    target_lot: str | None = None
    async_run: bool = False


class RunRequest(BaseModel):
    recheck_only: bool = False


@router.post("/chat")
async def api_send_chat(project_id: str, req: ChatRequest) -> dict[str, Any]:
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="消息不能为空")
    if not get_project(project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        msg = await handle_user_chat(project_id, req.message)
        return {"message": msg.model_dump(), "project": get_project(project_id).model_dump()}  # type: ignore[union-attr]
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        if get_project(project_id):
            err_msg = append_message(
                project_id,
                "assistant",
                f"处理请求异常：`{str(exc)[:220]}`",
                msg_type="error",
            )
            await EVENT_BUS.emit(project_id, "chat_message", err_msg.model_dump())
        raise HTTPException(status_code=400, detail=str(exc)[:220]) from exc


@router.post("/plan")
async def api_trigger_plan(project_id: str, req: PlanRequest) -> dict[str, Any]:
    proj = get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    if not proj.tender_doc or not proj.response_doc:
        raise HTTPException(status_code=400, detail="请先挂载《官方招标文件》与《我方响应文件》")
    if req.async_run:
        if not LLM_GATEWAY.has_configured_key("master"):
            raise HTTPException(status_code=400, detail="请先完成大模型 API 与模型选择配置")
        started = launch_background_plan(project_id, target_lot_override=req.target_lot)
        if not started:
            raise HTTPException(status_code=409, detail="当前已有任务正在运行中")
        return {"started": True, "project": get_project(project_id).model_dump()}  # type: ignore[union-attr]
    try:
        msg = await generate_inspection_plan(project_id, target_lot_override=req.target_lot)
        return {"message": msg.model_dump(), "project": get_project(project_id).model_dump()}  # type: ignore[union-attr]
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)[:240]) from exc


@router.post("/cancel")
async def api_cancel_task(project_id: str) -> dict[str, Any]:
    proj = get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    cancelled = await cancel_project_task(project_id)
    return {"cancelled": cancelled, "project": get_project(project_id).model_dump()}  # type: ignore[union-attr]


@router.post("/run")
async def api_start_run(project_id: str, req: RunRequest) -> dict[str, Any]:
    proj = get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    if not proj.checklist:
        raise HTTPException(status_code=400, detail="尚未生成检查计划清单")
    if not LLM_GATEWAY.has_configured_key("text_worker"):
        raise HTTPException(status_code=400, detail="请先完成大模型 API 与模型选择配置")

    started = launch_background_inspection(project_id, recheck_only=req.recheck_only)
    if started:
        enabled_cnt = sum(1 for it in proj.checklist if it.enabled)
        sc_cnt = sum(1 for c in (proj.scoring_plan.criteria if proj.scoring_plan else []) if c.enabled)
        sc_part = f" · 评分 `{sc_cnt}` 项" if sc_cnt > 0 else ""
        note = (
            "已开始复检问题项。"
            if req.recheck_only
            else f"已开始并发核查（核查 `{enabled_cnt}` 项{sc_part}）。"
        )
        msg = append_message(project_id, "assistant", note, msg_type="text")
        await EVENT_BUS.emit(project_id, "chat_message", msg.model_dump())
    return {"started": started}


@router.get("/events")
async def api_project_sse(project_id: str, request: Request) -> StreamingResponse:
    proj = get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")

    queue = EVENT_BUS.subscribe(project_id)

    async def _event_generator():
        try:
            # Push initial snapshot immediately upon connection
            init_payload = json.dumps(proj.telemetry.model_dump(), ensure_ascii=False)
            yield f"event: telemetry\ndata: {init_payload}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    ev_name = evt["event"]
                    ev_data = json.dumps(evt["data"], ensure_ascii=False)
                    yield f"event: {ev_name}\ndata: {ev_data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            EVENT_BUS.unsubscribe(project_id, queue)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
