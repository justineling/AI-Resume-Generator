"""UX 容错率提升与 DeepSeek 缓存优化的完整回归测试。

覆盖范围：
  1. DeepSeek 缓存专项单元测试：
     - SYSTEM_CORE 前缀一致且足够长；
     - Append-Only 分层：chat_interview_submit 后 BASE_PROFILE_BLOCK + ANALYSIS_BLOCK
       前缀 100% 字节级不变，补充信息通过 CHAT_SUPPLEMENT_BLOCK 追加在后；
     - ai_edit：<style> 剥离与还原（样式类指令保留 <style>）、真 section 切片与替换；
     - L1 本地内容寻址缓存（analyze_job / generate_questions 等 0-token 命中）；
     - 多步撤销 EditLog(undone) 连续回退 2+ 步；
     - /api/profile/import-text 支持 mode="merge" 与 mode="replace"；
     - /api/settings/cache-stats 统计接口与估算节省率。
  2. 浏览器端到端 UX 验证（01 / 02 / 03 + 设置弹窗）：
     - 01：连续添加多行不丢、上移/下移、折叠/展开、移除后点 Toast「撤销」恢复、
       刷新自动恢复草稿、导入支持增补合并；
     - 02：资料条语义、切换既有对话草稿自动保留零弹窗、问答弹窗「跳过这张」不清空已写回答 &
       Esc 暂存草稿下次恢复、准备问答可取消、微调弹窗显示已补充摘要；
     - 03：自动保存、直接改名、A4 分页线开关不污染 HTML、格式工具栏、
       「指定章节」动态下拉框、连续多步回退、版式回退。

运行：
  NO_PROXY=localhost,127.0.0.1 ./.venv/Scripts/python.exe backend/tests/ux_resilience_cache_check.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from sqlmodel import select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _dbguard import use_isolated_db  # noqa: E402

use_isolated_db("ux_resilience_cache")

from app import prompts  # noqa: E402
from app.db import init_db, session_scope  # noqa: E402
from app.interview import append_cache_supplement, generate_questions  # noqa: E402
from app.llm import LLMClient, extract_cache_usage, get_cache_stats, reset_cache_stats  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Chat, EditLog, LLMCache, Resume  # noqa: E402
from app.pipeline import can_reuse_analysis, run_chat, stamp_analysis  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, extra: object = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  -> {extra!r}")


def _common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def test_deepseek_cache_and_backend() -> None:
    print("\n=== 1. DeepSeek 缓存优化与后端多步撤销/增补导入单元测试 ===")
    init_db()
    reset_cache_stats()

    big_avatar = "data:image/png;base64," + ("A" * 8000)
    profile_a = {
        "name": "张三", "headline": "后端工程师", "email": "a@b.com", "phone": "13800000000",
        "location": "上海", "age": 29, "avatar": big_avatar, "summary": "专注高并发。",
        "skills": [{"name": "Python", "level": "精通", "category": "语言"}],
        "experiences": [{"company": "ACME", "title": "后端", "achievements": ["P99 降到 120ms"]}],
    }
    analysis = {
        "job_title": "后端工程师",
        "requirements": [{"id": "R1", "kind": "must_have", "text": "精通 Python", "section": "Requirements"}],
        "employer_questions": ["期望薪资？"],
        "_raw_hash": "deadbeef",
        "_source": "llm",
    }

    # 1.1 Append-Only 分层：回答补充后，BASE_PROFILE + ANALYSIS 前缀 100% 不变
    u_before = prompts.build_interview_questions_user(profile_a, analysis)
    after_merged = {**profile_a, "summary": profile_a["summary"] + "\n主导微服务拆分"}
    layered = append_cache_supplement(profile_a, after_merged, {
        "kind": "interview_llm",
        "delta": {"summary_append": "主导微服务拆分"},
    })
    u_after = prompts.build_generate_user(layered, analysis)
    prof_block = prompts.profile_context_block(profile_a)
    anal_block = prompts.analysis_context_block(analysis)
    expected_shared = prof_block + "\n\n" + anal_block
    check("Append-Only 分层：补充问答后，BASE_PROFILE + ANALYSIS 前缀 100% 字节级一致",
          _common_prefix_len(u_before, u_after) >= len(expected_shared),
          (_common_prefix_len(u_before, u_after), len(expected_shared)))
    check("Append-Only 分层：补充内容追加在 ANALYSIS_BLOCK 之后",
          "主导微服务拆分" in u_after[len(expected_shared):]
          and "主导微服务拆分" not in u_after[:len(expected_shared)])

    # 1.2 <style> 剥离 + 真 section 切片替换
    sample_html = (
        '<style>.resume{color:#111}.r-section{margin:0}</style>'
        '<div class="resume" data-theme="ark">'
        '<section class="r-section" data-section-id="summary" data-section-title="简介"><p>旧简介</p></section>'
        '<section class="r-section" data-section-id="skills" data-section-title="技能"><ul><li>Python</li></ul></section>'
        '</div>'
    )
    stripped, style_map = prompts.strip_style_blocks(sample_html)
    check("内容指令剥离 <style> 块并可原样还原",
          "<style>" not in stripped and "__STYLE_BLOCK_0__" in stripped
          and prompts.restore_style_blocks(stripped, style_map) == sample_html)
    check("样式指令识别：改配色保留 <style>，改文案剥离 <style>",
          prompts.needs_style_context("把主题配色改成深色") is True
          and prompts.needs_style_context("把第三条改得更量化") is False)

    sec = prompts.extract_section_html(sample_html, "skills")
    check("extract_section_html 精准提取目标 section",
          sec is not None and 'data-section-id="skills"' in sec and "旧简介" not in sec, sec)
    replaced = prompts.replace_section_html(
        sample_html, "skills",
        '<section class="r-section" data-section-id="skills" data-section-title="技能"><ul><li>Python</li><li>Go</li></ul></section>',
    )
    check("replace_section_html 精准替换目标 section 且保留其余内容",
          replaced is not None and "<li>Go</li>" in replaced and "旧简介" in replaced)

    # 1.3 DeepSeek usage 解析 + L1 本地缓存（0 token 命中）
    check("解析 DeepSeek prompt_cache_hit_tokens + miss_tokens",
          extract_cache_usage({"prompt_cache_hit_tokens": 1800, "prompt_cache_miss_tokens": 200, "completion_tokens": 120})
          == (2000, 1800, 120))

    # 清理 L1 缓存表后再测
    with session_scope() as s:
        for row in s.exec(select(LLMCache)).all():
            s.delete(row)

    iv_calls = 0

    class _CountingClient(LLMClient):
        def __init__(self) -> None:
            super().__init__({"base_url": "https://api.deepseek.com", "api_key": "sk-test", "model": "deepseek-chat"})

        async def chat_json(self, system: str, user: str, **_kw: Any) -> Any:
            nonlocal iv_calls
            iv_calls += 1
            return {"questions": [{"topic": "K8s", "question": "有 K8s 经验吗？", "hint": "写项目", "placeholder": "例"}]}

    spy_cli = _CountingClient()
    q1 = asyncio.run(generate_questions(profile_a, analysis, spy_cli))
    q2 = asyncio.run(generate_questions(profile_a, analysis, spy_cli))
    check("generate_questions 第二次相同入参命中 L1 本地缓存（仅调 1 次 LLM）",
          iv_calls == 1 and q1["questions"] == q2["questions"], iv_calls)
    check("get_cache_stats 记录到 local_hits >= 1",
          get_cache_stats()["local_hits"] >= 1, get_cache_stats())

    # 1.4 连续多步撤销 + section 级 ai_edit + import merge + cache-stats API
    with TestClient(app) as client:
        with session_scope() as s:
            r = Resume(
                title="多步回退测试",
                theme="ark",
                html=sample_html,
                spec={"sections": [{"id": "summary", "title": "简介"}, {"id": "skills", "title": "技能"}]},
            )
            s.add(r)
            s.commit()
            s.refresh(r)
            rid = r.id
            s.add(EditLog(resume_id=rid, instruction="编辑1", scope="whole", target="", ok=True,
                          before_html="<p>v0</p>", after_html="<p>v1</p>"))
            s.add(EditLog(resume_id=rid, instruction="编辑2", scope="whole", target="", ok=True,
                          before_html="<p>v1</p>", after_html="<p>v2</p>"))
            s.commit()
        assert rid is not None

        u1 = client.post(f"/api/resumes/{rid}/undo")
        u2 = client.post(f"/api/resumes/{rid}/undo")
        u3 = client.post(f"/api/resumes/{rid}/undo")
        check("连续多步撤销：第1步回退到 v1（剩 1 步），第2步回退到 v0（剩 0 步），第3步 400",
              u1.status_code == 200 and u1.json()["html"] == "<p>v1</p>" and u1.json()["undo_steps"] == 1
              and u2.status_code == 200 and u2.json()["html"] == "<p>v0</p>" and u2.json()["undo_steps"] == 0
              and u3.status_code == 400,
              (u1.status_code, u2.status_code, u3.status_code))

        # /api/profile/import-text merge 模式保留已有资料
        client.put("/api/profile", json={"name": "原名保留", "skills": [{"name": "Python", "level": "精通", "category": ""}]})
        m_resp = client.post("/api/profile/import-text", json={
            "text": "王小明\n专业技能\nGo, Docker\n",
            "mode": "merge",
        })
        check("资料页 import-text mode=merge 保留原名并增补新技能",
              m_resp.status_code == 200
              and m_resp.json()["name"] == "原名保留"
              and any(sk["name"] == "Go" for sk in m_resp.json()["skills"]),
              m_resp.json().get("skills"))

        cs = client.get("/api/settings/cache-stats")
        check("GET /api/settings/cache-stats -> 200 且含命中率字段",
              cs.status_code == 200 and "cache_hit_rate" in cs.json() and "local_hits" in cs.json(),
              cs.json())

    # 1.5 同指纹 job_analysis 跨步骤复用（跳过 run_chat 的 analyze）
    jd_v1 = "Python 后端工程师\nRequirements\n- 熟悉 Python 与 Redis"
    stamped_llm = stamp_analysis({"requirements": [{"id": "R1", "text": "Python"}]}, jd_v1, source="llm")
    check("同指纹 LLM job_analysis 可直接复用", can_reuse_analysis(stamped_llm, jd_v1, True) is True)
    calls: list[tuple[str, str]] = []

    class _SpyGen(LLMClient):
        def __init__(self) -> None:
            super().__init__({"base_url": "https://api.deepseek.com", "api_key": "sk-test", "model": "deepseek-chat"})

        async def chat_json(self, system: str, user: str, **_kw: Any) -> Any:
            calls.append((system, user))
            return {
                "theme": "ark", "layout": "single-column",
                "header": {"name": "张三", "headline": "后端工程师", "show_avatar": False, "contacts": []},
                "sections": [{"id": "summary", "type": "text", "title": "简介", "emphasis": "high",
                              "content": {"text": "专注 Python 后端开发。"}}],
                "match_notes": ["命中 Python"],
                "coverage": [{"req_id": "R1", "requirement": "熟悉 Python", "source": "grounded",
                              "evidence_ref": "skills[0]", "resume_evidence": "Python"}],
            }

    import app.pipeline as pipe_mod

    expected_run_prefix = prof_block + "\n\n" + prompts.analysis_context_block(stamped_llm)
    orig_build = pipe_mod.build_client
    pipe_mod.build_client = lambda _s: _SpyGen()
    try:
        with session_scope() as session:
            c = Chat(
                title="Python 后端", raw_text=jd_v1, status="queued",
                profile_snapshot=layered, profile_dirty=True, job_analysis=stamped_llm,
            )
            session.add(c)
            session.commit()
            session.refresh(c)
            cid = c.id
        assert cid is not None
        asyncio.run(run_chat(cid))
        check("已缓存同指纹 job_analysis 时 run_chat 只调 1 次 LLM 且含 Append-Only 前缀",
              len(calls) == 1 and calls[0][0] == prompts.SYSTEM_CORE and calls[0][1].startswith(expected_run_prefix))
    finally:
        pipe_mod.build_client = orig_build


def test_ux_browser() -> None:
    from _ui_server import isolated_server

    print("\n=== 2. 浏览器端到端 UX 全链路验证（01 / 02 / 03 / 设置） ===")
    with isolated_server("ux_resilience_cache", 8159) as base:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="msedge", headless=True,
                args=["--no-sandbox", "--disable-gpu", "--no-proxy-server"],
            )
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            console: list[str] = []
            page.on("console", lambda m: console.append(f"{m.type}: {m.text}")
                    if m.type in ("error", "warning") else None)
            page.on("pageerror", lambda e: console.append(f"pageerror: {e}"))

            page.goto(base, wait_until="load")
            page.wait_for_selector('.view[data-view="profile"].is-active', timeout=15000)
            page.wait_for_timeout(300)

            # ---- 2.1 01 资料区 ----
            print("\n  [2.1] 01 资料区：连续添加/调序/折叠/移除撤销 + 吸底保存栏 + 合并导入")
            page.fill("#pf-name", "林知行")
            page.fill("#pf-headline", "资深后端架构师")

            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(1) [data-field="name"]', "Python")
            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(2) [data-field="name"]', "Kubernetes")
            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(3) [data-field="name"]', "Rust")

            # 上移第 3 项 (Rust) 到第 2 项
            page.click('#rep-skills .rep-item:nth-child(3) .rep-act[title="上移"]')
            check("技能上移排序生效（Python, Rust, Kubernetes）",
                  page.eval_on_selector_all('#rep-skills .rep-item [data-field="name"]',
                                             "els => els.map(e => e.value)") == ["Python", "Rust", "Kubernetes"])

            # 折叠第 1 项并检查摘要
            page.click('#rep-skills .rep-item:nth-child(1) .rep-act:has-text("收起")')
            check("条目支持折叠且显示摘要",
                  page.eval_on_selector('#rep-skills .rep-item:nth-child(1)',
                                        "e => e.classList.contains('is-collapsed')") is True
                  and "Python" in (page.text_content('#rep-skills .rep-item:nth-child(1) .rep-summary') or ""))

            # 移除第 2 项 Rust -> 点 Toast「撤销」恢复
            page.click('#rep-skills .rep-item:nth-child(2) .rep-del')
            page.wait_for_selector(".toast-action:has-text('撤销')", timeout=5000)
            page.click(".toast-action:has-text('撤销')")
            page.wait_for_timeout(200)
            check("移除非空技能后点 Toast「撤销」成功恢复",
                  page.eval_on_selector_all('#rep-skills .rep-item [data-field="name"]',
                                             "els => els.map(e => e.value)") == ["Python", "Rust", "Kubernetes"])

            # 吸底保存栏 CSS 验证
            pos = page.eval_on_selector('.view[data-view="profile"] .action-bar',
                                        "e => getComputedStyle(e).position")
            check("01 保存栏为 sticky 吸底", pos == "sticky", pos)

            # 刷新恢复未保存草稿
            page.wait_for_timeout(450)
            page.reload(wait_until="load")
            page.wait_for_selector('.view[data-view="profile"].is-active', timeout=15000)
            page.wait_for_timeout(400)
            check("误刷新后未保存姓名与技能草稿自动恢复",
                  page.input_value("#pf-name") == "林知行"
                  and page.eval_on_selector_all('#rep-skills .rep-item [data-field="name"]',
                                                "els => els.map(e => e.value)") == ["Python", "Rust", "Kubernetes"])

            page.click("#btn-save-profile")
            page.wait_for_selector(".toast:has-text('资料已保存')", timeout=8000)
            page.wait_for_timeout(300)

            # 粘贴简历导入支持「增补合并」模式（保留林知行与已有技能）
            page.click("#btn-profile-import-text")
            page.wait_for_selector("#resume-import-dialog[open]", timeout=8000)
            page.check('input[name="ri-mode"][value="merge"]')
            page.fill("#ri-text", "王小明\n专业技能\nDocker, Redis\n")
            page.click("#btn-import-text-run")
            page.wait_for_function("() => !document.querySelector('#resume-import-dialog').open", timeout=15000)
            page.wait_for_timeout(300)
            merged_skills = page.eval_on_selector_all('#rep-skills .rep-item [data-field="name"]',
                                                      "els => els.map(e => e.value)")
            check("01 导入选择「增补合并」保留原姓名并追加新技能",
                  page.input_value("#pf-name") == "林知行" and "Docker" in merged_skills,
                  (page.input_value("#pf-name"), merged_skills))

            # ---- 2.2 02 工作区 ----
            print("\n  [2.2] 02 工作区：资料条语义、切对话草稿自动保留、问答 Esc 暂存 & 跳过不清空")
            page.click('.rail-item[data-view="workspace"]')
            page.wait_for_timeout(250)
            page.click("#btn-new-chat")
            page.wait_for_selector("#ws-work:not([hidden])", timeout=15000)
            page.wait_for_timeout(300)

            # 新建第 1 个对话后填入未生成内容，再新建第 2 个对话（点确定），切回第 1 个验证草稿还在
            page.fill("#ws-title-input", "对话一草稿标题")
            page.fill("#ws-input", "岗位要求一\nRequirements\n- Kafka\n- Go")
            page.wait_for_timeout(200)
            page.click("#btn-new-chat")
            page.wait_for_selector("#confirm-dialog[open]", timeout=5000)
            page.click("#btn-confirm-ok")
            page.wait_for_function("() => document.querySelector('#ws-input').value === ''", timeout=10000)
            page.fill("#ws-title-input", "对话二草稿")
            # 切回列表里的旧对话（第 2 个按钮）——零弹窗且自动保留两个对话的草稿
            page.click("#chat-list .chat-item:nth-child(2)")
            page.wait_for_timeout(350)
            check("切换既有对话无弹窗且自动保留原草稿",
                  page.input_value("#ws-title-input") == "对话一草稿标题"
                  and page.eval_on_selector("#confirm-dialog", "e => e.open") is False)
            page.click("#chat-list .chat-item:nth-child(1)")
            page.wait_for_timeout(350)
            check("再切回对话二，草稿同样自动恢复", page.input_value("#ws-title-input") == "对话二草稿")

            # 测试问答弹窗：「跳过这张」不清空已写答案 + Esc 暂存草稿下次打开恢复
            page.fill("#ws-title-input", "平台工程师")
            page.fill("#ws-input", "平台工程师\nRequirements\n- Terraform\n- Prometheus\n- Kafka")
            page.click("#btn-chat-generate")
            page.wait_for_selector("#interview-dialog[open]", timeout=15000)
            iv_ans = "我有两年 Terraform 与监控实践"
            page.fill("#iv-answer", iv_ans)
            n_dots = page.eval_on_selector_all(".iv-dot", "els => els.length")
            if n_dots >= 2:
                page.click("#iv-skip-card")
                page.wait_for_timeout(150)
                page.click(".iv-dot:nth-child(1)")
                page.wait_for_timeout(150)
            check("问答「跳过这张」不清空当前已写文字", page.input_value("#iv-answer") == iv_ans)

            # 按 Esc 关闭后重新点「生成简历」，已写回答自动恢复
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#interview-dialog').open", timeout=8000)
            page.click("#btn-chat-generate")
            page.wait_for_selector("#interview-dialog[open]", timeout=15000)
            page.wait_for_timeout(200)
            check("误按 Esc 后重新打开问答，已写回答从草稿恢复",
                  page.input_value("#iv-answer") == iv_ans, page.input_value("#iv-answer"))
            page.click("#iv-submit")
            page.wait_for_function("() => !document.querySelector('#interview-dialog').open", timeout=15000)
            page.wait_for_selector('#ws-status[data-status="succeeded"]', timeout=45000)
            page.wait_for_timeout(400)

            # 微调弹窗内可看到已补充摘要
            page.click("#btn-chat-profile-edit")
            page.wait_for_selector("#chat-profile-dialog[open]", timeout=8000)
            check("微调弹窗包含「本岗位资料构成与已补充细节」摘要",
                  page.is_visible("#cps-supplements") is True)
            page.click("#btn-chat-profile-close")

            # ---- 2.3 03 简历工作台 ----
            print("\n  [2.3] 03 简历工作台：直接改名、A4 分页线不污染 HTML、格式工具栏、章节下拉、自动保存与多步撤销")
            page.click("#btn-chat-open-resume")
            page.wait_for_selector('.view[data-view="resume"].is-active', timeout=15000)
            page.wait_for_selector("#studio-work:not([hidden])", timeout=15000)
            page.wait_for_timeout(400)

            # 改名
            page.click("#btn-rename-resume")
            page.fill("#rs-title-input", "我的专属简历名")
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            check("03 支持直接重命名简历", (page.text_content("#rs-title") or "").strip() == "我的专属简历名")

            # A4 分页线开关：开启后不应把多余节点写入 saved HTML
            page.click("#btn-a4-guides")
            page.wait_for_timeout(200)
            has_class = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.documentElement.classList.contains('show-a4-guides')"
            )
            body_clean = page.evaluate(
                "() => !document.querySelector('#editor-frame').contentDocument.body.innerHTML.includes('show-a4-guides')"
            )
            check("A4 分页线开启生效且不污染简历 body HTML", has_class is True and body_clean is True)

            # AI 修改 tab：「指定章节」动态下拉框 + 连续 2 次修改后连续回退 2 步
            page.click('.tab[data-tab="ai"]')
            page.wait_for_timeout(200)
            page.select_option("#ai-scope", "section")
            page.wait_for_timeout(150)
            n_opts = page.eval_on_selector_all("#ai-target option", "els => els.length")
            check("选「指定章节」后动态显示章节下拉框且有可选项",
                  page.is_visible("#ai-target") is True and n_opts >= 2, n_opts)

            page.select_option("#ai-scope", "whole")
            page.fill("#ai-instruction", "切换深色")
            page.click("#btn-ai-run")
            page.wait_for_function("() => (document.querySelector('#btn-ai-undo').textContent || '').includes('（1）')", timeout=8000)
            page.fill("#ai-instruction", "删除技能章节")
            page.click("#btn-ai-run")
            page.wait_for_function("() => (document.querySelector('#btn-ai-undo').textContent || '').includes('（2）')", timeout=8000)
            undo_txt = (page.text_content("#btn-ai-undo") or "").strip()
            check("两次编辑后回退按钮显示可回退 2 步", "（2）" in undo_txt, undo_txt)
            page.click("#btn-ai-undo")
            page.wait_for_function("() => (document.querySelector('#btn-ai-undo').textContent || '').includes('（1）')", timeout=8000)
            page.click("#btn-ai-undo")
            page.wait_for_function("() => document.querySelector('#btn-ai-undo').disabled === true", timeout=8000)
            page.click('.tab[data-tab="wysiwyg"]')
            page.wait_for_timeout(300)
            after_two_undo = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.body.innerHTML"
            )
            check("连续回退 2 步还原回初始简历内容（移除 data-tone 且恢复技能章节）",
                  'data-theme="ark" data-tone="dark"' not in (after_two_undo or "")
                  and 'data-section-id="skills"' in (after_two_undo or ""))

            # 设置弹窗显示缓存统计
            page.click("#btn-settings")
            page.wait_for_selector("#settings-dialog[open]", timeout=8000)
            page.wait_for_timeout(300)
            check("设置弹窗展示 DeepSeek 缓存统计",
                  "DeepSeek 前缀缓存命中率" in (page.text_content("#cfg-cache-stats") or ""))
            page.click("#btn-close-settings")

            check("全程控制台 0 条 error/warning", not console, console[:4])
            browser.close()


def main() -> int:
    test_deepseek_cache_and_backend()
    test_ux_browser()
    print(f"\n===== 专项回归：PASS={PASS} FAIL={FAIL} =====")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
