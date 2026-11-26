"""AI 二次编辑：自然语言指令 -> 修改简历 HTML。

安全取舍：生成阶段（pipeline）里模型产出的"内容"始终走 Jinja2 autoescape 转义；
AI 二次编辑返回的 HTML 会被当作 HTML 处理（这是用户显式发起的编辑），
但入库前一律先经 sanitize.sanitize_fragment() 净化（剥离脚本 / 事件处理器 / 危险协议），
避免 /preview、/download 同源返回时形成存储型 XSS。
每次编辑都记录 EditLog，支持连续多步回退。
"""
from __future__ import annotations

from datetime import datetime
import json

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from .. import mock, prompts
from ..db import get_session
from ..llm import LLMError, build_client
from ..models import EditLog, Resume
from ..sanitize import sanitize_fragment
from ..schemas import AIEditIn, AIEditOut

router = APIRouter(prefix="/api/resumes", tags=["ai-edit"])

_SYSTEM_EDIT_PREFIXES = ("重新生成", "切换版式")


def _undoable_count(session: Session, resume_id: int) -> int:
    rows = session.exec(
        select(EditLog.id).where(
            EditLog.resume_id == resume_id,
            EditLog.ok == True,       # noqa: E712
            EditLog.undone == False,  # noqa: E712
        )
    ).all()
    return len(rows)


def _compact_for_llm(html: str, instruction: str) -> tuple[str, dict[str, str], dict[str, str]]:
    """剥离 base64 图片；非样式类指令同时剥离 <style> 块，大幅节省输入/输出 token。"""
    no_img, img_map = prompts.strip_data_uris(html)
    if prompts.needs_style_context(instruction):
        return no_img, img_map, {}
    no_style, style_map = prompts.strip_style_blocks(no_img)
    return no_style, img_map, style_map


def _restore_from_llm(html: str, img_map: dict[str, str], style_map: dict[str, str]) -> str:
    out = prompts.restore_style_blocks(html, style_map)
    return prompts.restore_data_uris(out, img_map)


def _build_chain_messages(
    session: Session, resume_id: int, before_html: str, new_instruction: str, scope: str, target: str
) -> list[dict[str, str]] | None:
    """若存在连续未手工打断的整份 AI 编辑链路，组装多轮 messages 以命中 DeepSeek 前缀缓存。"""
    if scope == "section" or prompts.needs_style_context(new_instruction):
        return None
    recent = list(
        session.exec(
            select(EditLog)
            .where(EditLog.resume_id == resume_id, EditLog.ok == True, EditLog.undone == False)  # noqa: E712
            .order_by(EditLog.id.desc())  # type: ignore[attr-defined]
            .limit(4)
        ).all()
    )
    chain: list[EditLog] = []
    cursor_html = before_html
    for log in recent:
        if log.scope != "whole" or log.instruction.startswith(_SYSTEM_EDIT_PREFIXES):
            break
        if prompts.needs_style_context(log.instruction):
            break
        if log.after_html != cursor_html:
            break
        chain.append(log)
        cursor_html = log.before_html
    if not chain:
        return None
    chain.reverse()
    msgs: list[dict[str, str]] = [{"role": "system", "content": prompts.SYSTEM_CORE}]
    for i, item in enumerate(chain):
        c_before, _, _ = _compact_for_llm(item.before_html, item.instruction)
        c_after, _, _ = _compact_for_llm(item.after_html, item.instruction)
        if i == 0:
            msgs.append({"role": "user", "content": prompts.build_ai_edit_user(item.instruction, c_before, "whole", "")})
        else:
            msgs.append({"role": "user", "content": f"继续在上一轮修改结果的基础上执行新指令（只输出 JSON）：\n修改指令：{item.instruction}"})
        msgs.append({"role": "assistant", "content": json.dumps({"html": c_after, "summary": "已完成修改"}, ensure_ascii=False)})
    msgs.append({"role": "user", "content": f"继续在上一轮修改结果的基础上执行新指令（只输出 JSON）：\n修改指令：{new_instruction}"})
    return msgs


@router.post("/{resume_id}/ai-edit", response_model=AIEditOut)
async def ai_edit(resume_id: int, payload: AIEditIn, session: Session = Depends(get_session)) -> AIEditOut:
    r = session.get(Resume, resume_id)
    if not r:
        raise HTTPException(404, "简历不存在")
    instruction = (payload.instruction or "").strip()
    if not instruction:
        raise HTTPException(400, "指令不能为空")

    before_html = payload.current_html or r.html
    client = build_client(session)

    try:
        if client.enabled:
            target = (payload.target or "").strip()
            compact_html, img_map, style_map = _compact_for_llm(before_html, instruction)
            section_slice = (
                prompts.extract_section_html(compact_html, target)
                if payload.scope == "section" and target
                else None
            )
            if section_slice:
                result = await client.chat_json(
                    prompts.SYSTEM_CORE,
                    prompts.build_ai_edit_user(
                        instruction, section_slice, "section", target, section_only=True
                    ),
                )
                if not isinstance(result, dict) or not str(result.get("html", "")).strip():
                    raise LLMError("模型未返回有效 HTML")
                merged_compact = prompts.replace_section_html(
                    compact_html, target, str(result["html"]).strip()
                )
                if not merged_compact:
                    raise LLMError(f"未能将修改后的章节 {target} 写回简历")
                new_html = _restore_from_llm(merged_compact, img_map, style_map)
                summary = str(result.get("summary") or f"已修改章节 {target}")
            else:
                chain_msgs = _build_chain_messages(
                    session, resume_id, before_html, instruction, payload.scope, target
                )
                user_msg = prompts.build_ai_edit_user(instruction, compact_html, payload.scope, target)
                result = await client.chat_json(
                    prompts.SYSTEM_CORE,
                    user_msg,
                    messages=chain_msgs,
                )
                if not isinstance(result, dict) or not str(result.get("html", "")).strip():
                    raise LLMError("模型未返回有效 HTML")
                new_html = _restore_from_llm(str(result["html"]), img_map, style_map)
                summary = str(result.get("summary") or "已按指令修改")
        else:
            result = mock.edit_html(instruction, before_html, payload.scope, payload.target)
            new_html = result["html"]
            summary = result["summary"]
    except (LLMError, ValueError) as exc:
        session.add(EditLog(
            resume_id=resume_id, instruction=instruction, scope=payload.scope,
            target=payload.target, ok=False, error=str(exc)[:1000],
            before_html=before_html, after_html="",
        ))
        session.commit()
        return AIEditOut(
            ok=False,
            html=before_html,
            error=f"AI 编辑失败：{exc}",
            undo_steps=_undoable_count(session, resume_id),
        )

    # 存储前净化：AI 返回的 HTML 可能含脚本 / 事件处理器，入库前必须剥离，
    # 否则 /preview、/download 同源返回时会形成存储型 XSS。
    new_html, removed = sanitize_fragment(new_html)
    if removed:
        summary = f"{summary}（已自动净化模型输出中的不安全内容）"

    r.html = new_html
    r.version += 1
    r.updated_at = datetime.now()
    session.add(r)
    session.add(EditLog(
        resume_id=resume_id, instruction=instruction, scope=payload.scope,
        target=payload.target, ok=True, undone=False, before_html=before_html, after_html=new_html,
    ))
    session.commit()
    return AIEditOut(
        ok=True,
        html=new_html,
        summary=summary,
        undo_steps=_undoable_count(session, resume_id),
    )


@router.get("/{resume_id}/edits")
def list_edits(resume_id: int, session: Session = Depends(get_session)) -> list[dict]:
    stmt = select(EditLog).where(EditLog.resume_id == resume_id).order_by(EditLog.id.desc()).limit(50)  # type: ignore[attr-defined]
    return [
        {
            "id": e.id, "instruction": e.instruction, "scope": e.scope, "target": e.target,
            "ok": e.ok, "undone": bool(e.undone), "error": e.error, "created_at": e.created_at,
        }
        for e in session.exec(stmt).all()
    ]


@router.post("/{resume_id}/undo", response_model=AIEditOut)
def undo_last_edit(resume_id: int, session: Session = Depends(get_session)) -> AIEditOut:
    """连续多步回退：撤销最近一条未撤销的成功编辑记录。"""
    r = session.get(Resume, resume_id)
    if not r:
        raise HTTPException(404, "简历不存在")
    stmt = (
        select(EditLog)
        .where(
            EditLog.resume_id == resume_id,
            EditLog.ok == True,       # noqa: E712
            EditLog.undone == False,  # noqa: E712
        )
        .order_by(EditLog.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    )
    last = session.exec(stmt).first()
    if not last:
        raise HTTPException(400, "没有可回退的编辑记录")
    last.undone = True
    r.html = last.before_html or r.html
    r.version += 1
    r.updated_at = datetime.now()
    session.add(last)
    session.add(r)
    session.commit()
    remaining = _undoable_count(session, resume_id)
    return AIEditOut(
        ok=True,
        html=r.html,
        summary=f"已撤销「{last.instruction}」（还可回退 {remaining} 步）",
        undo_steps=remaining,
    )
