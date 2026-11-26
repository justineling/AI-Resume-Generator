"""UX 容错率修复与 AI Prompt Cache 优化的专项回归测试。

覆盖本次修复的 4 大问题：
  1. 01 资料区：连续添加/移除多条技能/学历/证书时，前序未保存输入绝不丢失；
     误刷新页面后未保存草稿自动恢复。
  2. 02 工作区：资料条语义清晰（未微调时显示「跟随 01 资料库」且隐藏还原按钮；
     微调后显示「已单独微调」并露出「还原为 01 资料」+ 确认弹窗）；微调弹窗含去 01 快捷入口。
  3. 03 简历：WYSIWYG 修改后切去 02/01 再回来、点左侧同/其他简历、或编辑 HTML 源码切 tab，
     内容自动保存且不恢复默认；切换版式后可一键回退。
  4. AI 缓存优化：
     - 所有 LLM 任务共享完全一致且足够长的 SYSTEM_CORE；
     - 跨任务（资料问答 / 岗位问答 / 回答整合 / 简历生成）的 SYSTEM_CORE + PROFILE_BLOCK
       前缀 100% 字节级一致，且自动剥离 base64 avatar；
     - chat_interview 与 pipeline.generate 共享 PROFILE_BLOCK + ANALYSIS_BLOCK 完整前缀；
     - ai_edit 把 HTML 放在指令前，且自动剥离并还原 base64 data-URI；
     - chat_interview 已解析同一 JD 时，pipeline.run_chat 复用 job_analysis 不重复调用 LLM；
     - extract_cache_usage 兼容 DeepSeek / OpenAI / Anthropic 缓存统计字段。

运行：
  NO_PROXY=localhost,127.0.0.1 ./.venv/Scripts/python.exe backend/tests/ux_resilience_cache_check.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _dbguard import use_isolated_db  # noqa: E402

use_isolated_db("ux_resilience_cache")

from app import prompts  # noqa: E402
from app.db import init_db, session_scope  # noqa: E402
from app.llm import LLMClient, extract_cache_usage, get_cache_stats, reset_cache_stats  # noqa: E402
from app.models import Chat, Profile  # noqa: E402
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


def test_prompt_caching_unit() -> None:
    print("\n=== 1. AI Prompt Cache 前缀对齐与去重单元测试 ===")
    check("SYSTEM_CORE 长度足够触发主流厂商前缀缓存（> 1800 字符）",
          len(prompts.SYSTEM_CORE) > 1800, len(prompts.SYSTEM_CORE))
    check("各旧 SYSTEM_* 别名全部指向同一份 SYSTEM_CORE",
          len({
              prompts.SYSTEM_CORE,
              prompts.SYSTEM_ANALYZE,
              prompts.SYSTEM_GENERATE,
              prompts.SYSTEM_AI_EDIT,
              prompts.SYSTEM_EXTRACT_URL,
              prompts.SYSTEM_INTERVIEW_QUESTIONS,
              prompts.SYSTEM_INTERVIEW_APPLY,
              prompts.SYSTEM_INTERVIEW_APPLY_CHAT,
              prompts.SYSTEM_PARSE_RESUME,
          }) == 1)

    big_avatar = "data:image/png;base64," + ("A" * 8000)
    profile_a = {
        "name": "张三", "headline": "后端工程师", "email": "a@b.com", "phone": "13800000000",
        "location": "上海", "age": 29, "avatar": big_avatar, "summary": "专注高并发。",
        "skills": [{"name": "Python", "level": "精通", "category": "语言"}],
        "experiences": [{"company": "ACME", "title": "后端", "achievements": ["P99 降到 120ms"]}],
    }
    # 键顺序打乱的同一份资料，应产出字节级完全相同的规范化 JSON
    profile_b = {k: profile_a[k] for k in reversed(list(profile_a.keys()))}
    canon_a = prompts.canonical_profile_json(profile_a)
    canon_b = prompts.canonical_profile_json(profile_b)
    check("canonical_profile_json 键顺序无关且字节级一致", canon_a == canon_b)
    check("canonical_profile_json 已剥离 base64 avatar 且保留 has_avatar=true",
          "AAAA" not in canon_a and '"has_avatar":true' in canon_a, len(canon_a))

    analysis = {
        "job_title": "后端工程师",
        "requirements": [{"id": "R1", "kind": "must_have", "text": "精通 Python", "section": "Requirements"}],
        "employer_questions": ["期望薪资？"],
        "_raw_hash": "deadbeef",
        "_source": "llm",
    }
    u_iv_q = prompts.build_interview_questions_user(profile_a, analysis)
    u_iv_apply = prompts.build_interview_apply_user(profile_a, [{"question": "Q", "answer": "A"}], for_chat=True)
    u_gen = prompts.build_generate_user(profile_a, analysis)
    u_prof_iv = prompts.build_interview_questions_user(profile_a, None)

    prof_block = prompts.profile_context_block(profile_a)
    anal_block = prompts.analysis_context_block(analysis)

    check("资料问答 / 岗位问答 / 回答整合 / 简历生成 共享完全一致的 PROFILE_BLOCK 前缀",
          all(u.startswith(prof_block) for u in (u_iv_q, u_iv_apply, u_gen, u_prof_iv)))
    check("chat_interview 与 pipeline.generate 共享 PROFILE_BLOCK + ANALYSIS_BLOCK 完整前缀",
          u_iv_q.startswith(prof_block + "\n\n" + anal_block)
          and u_gen.startswith(prof_block + "\n\n" + anal_block))
    shared_len = _common_prefix_len(u_iv_q, u_gen)
    check("chat_interview 与 generate 公共前缀覆盖全部资料+分析（无 employer_questions 泄露）",
          shared_len >= len(prof_block) + len(anal_block) and "期望薪资" not in u_gen,
          shared_len)

    # ai_edit: HTML 在前、指令在后 + base64 剥离与还原
    html_with_img = f'<style>.r{{color:#111}}</style><div class="r"><img src="{big_avatar}" /><p>正文</p></div>'
    compact_html, mapping = prompts.strip_data_uris(html_with_img)
    check("strip_data_uris 剥离 base64 图片为短占位符",
          "AAAA" not in compact_html and "__IMG_DATA_0__" in compact_html and len(mapping) == 1)
    check("restore_data_uris 原样还原 base64 图片",
          prompts.restore_data_uris(compact_html, mapping) == html_with_img)

    edit_u1 = prompts.build_ai_edit_user("把第一条改得更简洁", compact_html)
    edit_u2 = prompts.build_ai_edit_user("把技能移到最前面", compact_html)
    check("ai_edit 把静态 HTML 放在易变指令之前，公共前缀覆盖整段 HTML",
          _common_prefix_len(edit_u1, edit_u2) > len(compact_html),
          (_common_prefix_len(edit_u1, edit_u2), len(compact_html)))

    # 缓存 usage 解析兼容三大供应商格式
    check("解析 DeepSeek prompt_cache_hit_tokens",
          extract_cache_usage({"prompt_tokens": 2000, "prompt_cache_hit_tokens": 1600, "completion_tokens": 300})
          == (2000, 1600, 300))
    check("解析 OpenAI/Qwen prompt_tokens_details.cached_tokens",
          extract_cache_usage({"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500}, "completion_tokens": 200})
          == (2000, 1500, 200))
    check("解析 Anthropic cache_read_input_tokens",
          extract_cache_usage({"input_tokens": 1800, "cache_read_input_tokens": 1200, "output_tokens": 100})
          == (1800, 1200, 100))

    # 复用判定 + pipeline 不重复调用 analyze
    jd_v1 = "Python 后端工程师\nRequirements\n- 熟悉 Python 与 Redis"
    jd_v2 = "Go 后端工程师\nRequirements\n- 熟悉 Go 与 Kafka"
    stamped_llm = stamp_analysis({"requirements": [{"id": "R1", "text": "Python"}]}, jd_v1, source="llm")
    stamped_mock = stamp_analysis({"requirements": [{"id": "R1", "text": "Python"}]}, jd_v1, source="mock")
    check("同一 JD + LLM 来源 -> 可复用", can_reuse_analysis(stamped_llm, jd_v1, True) is True)
    check("JD 变更 -> 不可复用", can_reuse_analysis(stamped_llm, jd_v2, True) is False)
    check("开启 LLM 时不复用旧 mock 结果", can_reuse_analysis(stamped_mock, jd_v1, True) is False)
    check("降级模式可复用 mock 结果", can_reuse_analysis(stamped_mock, jd_v1, False) is True)

    # 端到端验证：当 chat.job_analysis 已有同指纹 LLM 结果时，run_chat 只调 1 次 LLM（跳过 analyze）
    init_db()
    calls: list[tuple[str, str]] = []

    class _SpyClient(LLMClient):
        def __init__(self) -> None:
            super().__init__({"base_url": "https://api.deepseek.com", "api_key": "sk-test", "model": "deepseek-flash"})

        async def chat_json(self, system: str, user: str) -> Any:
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

    orig_build = pipe_mod.build_client
    pipe_mod.build_client = lambda _s: _SpyClient()
    try:
        with session_scope() as session:
            c = Chat(
                title="Python 后端",
                raw_text=jd_v1,
                status="queued",
                profile_snapshot=profile_a,
                profile_dirty=True,
                job_analysis=stamped_llm,
            )
            session.add(c)
            session.commit()
            session.refresh(c)
            cid = c.id
        assert cid is not None
        asyncio.run(run_chat(cid))
        check("已缓存同指纹 job_analysis 时，run_chat 只调用 1 次 LLM（跳过重复 analyze）",
              len(calls) == 1, len(calls))
        check("唯一一次 LLM 调用使用 SYSTEM_CORE 且 user 以 PROFILE_BLOCK 开头",
              len(calls) == 1 and calls[0][0] == prompts.SYSTEM_CORE and calls[0][1].startswith(prof_block))
    finally:
        pipe_mod.build_client = orig_build

    reset_cache_stats()
    check("get_cache_stats 初始清零正常", get_cache_stats()["calls"] == 0)


def test_ux_browser() -> None:
    from _ui_server import isolated_server

    print("\n=== 2. 浏览器端到端 UX 容错验证（01 / 02 / 03） ===")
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

            # ---- 2.1 01 资料区连续添加多行技能/学历/证书不丢数据 ----
            print("\n  [2.1] 01 资料区：连续添加/移除多行不丢未保存数据 + 刷新恢复草稿")
            page.fill("#pf-name", "林知行")
            page.fill("#pf-headline", "资深后端架构师")

            # 添加第 1 条技能 -> 输入 -> 不保存直接添加第 2 条 -> 再添加第 3 条
            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(1) [data-field="name"]', "Python")
            page.fill('#rep-skills .rep-item:nth-child(1) [data-field="level"]', "精通")
            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(2) [data-field="name"]', "Kubernetes")
            page.fill('#rep-skills .rep-item:nth-child(2) [data-field="level"]', "熟练")
            page.click('[data-add="skills"]')
            page.fill('#rep-skills .rep-item:nth-child(3) [data-field="name"]', "Rust")

            vals = page.eval_on_selector_all(
                '#rep-skills .rep-item [data-field="name"]', "els => els.map(e => e.value)"
            )
            check("不点保存连续添加 3 项技能，前序输入全部保留",
                  vals == ["Python", "Kubernetes", "Rust"], vals)

            # 移除中间第 2 项，第 1 和第 3 项的未保存输入依然完好
            page.click('#rep-skills .rep-item:nth-child(2) .rep-del')
            vals_after_del = page.eval_on_selector_all(
                '#rep-skills .rep-item [data-field="name"]', "els => els.map(e => e.value)"
            )
            check("移除中间技能行后，其余未保存技能输入全部保留",
                  vals_after_del == ["Python", "Rust"], vals_after_del)

            # 同时连续添加 2 条证书，验证跨 repeater 同样不丢
            page.click('[data-add="certificates"]')
            page.fill('#rep-certificates .rep-item:nth-child(1) [data-field="name"]', "CKA")
            page.click('[data-add="certificates"]')
            page.fill('#rep-certificates .rep-item:nth-child(2) [data-field="name"]', "AWS SAP")
            cert_vals = page.eval_on_selector_all(
                '#rep-certificates .rep-item [data-field="name"]', "els => els.map(e => e.value)"
            )
            check("不点保存连续添加 2 项证书，输入全部保留",
                  cert_vals == ["CKA", "AWS SAP"], cert_vals)

            # 等草稿写入 localStorage 后模拟误刷新页面 -> 未保存内容自动恢复
            page.wait_for_timeout(450)
            page.reload(wait_until="load")
            page.wait_for_selector('.view[data-view="profile"].is-active', timeout=15000)
            page.wait_for_timeout(400)
            check("误刷新页面后，未保存姓名与技能草稿自动恢复",
                  page.input_value("#pf-name") == "林知行"
                  and page.eval_on_selector_all('#rep-skills .rep-item [data-field="name"]',
                                                "els => els.map(e => e.value)") == ["Python", "Rust"],
                  page.input_value("#pf-name"))

            # 统一保存一次
            page.click("#btn-save-profile")
            page.wait_for_selector(".toast:has-text('资料已保存')", timeout=8000)
            page.wait_for_timeout(300)

            # ---- 2.2 02 工作区资料条清晰化 ----
            print("\n  [2.2] 02 工作区：资料条语义与还原按钮显隐/确认")
            page.click('.rail-item[data-view="workspace"]')
            page.wait_for_timeout(250)
            page.click("#btn-new-chat")
            page.wait_for_selector("#ws-work:not([hidden])", timeout=15000)
            page.wait_for_timeout(300)

            badge_sync = (page.text_content("#ws-profile-badge") or "").strip()
            edit_label = (page.text_content("#btn-chat-profile-edit") or "").strip()
            check("未微调时状态徽章显示「跟随 01 资料库」", badge_sync == "跟随 01 资料库", badge_sync)
            check("微调按钮文案清晰明确（「仅本岗位微调」）", edit_label == "仅本岗位微调", edit_label)
            check("未微调时「还原为 01 资料」按钮默认隐藏",
                  page.is_visible("#btn-chat-profile-reset") is False)

            # 打开微调弹窗 -> 核对「去 01 资料」快捷入口存在 -> 保存微调
            page.click("#btn-chat-profile-edit")
            page.wait_for_selector("#chat-profile-dialog[open]", timeout=8000)
            check("微调弹窗包含「去 01 资料修改完整档案」快捷入口",
                  page.is_visible("#btn-chat-profile-goto-global") is True)
            page.fill("#cps-headline", "云原生架构师（岗位定制）")
            page.click("#btn-chat-profile-save")
            page.wait_for_function("() => !document.querySelector('#chat-profile-dialog').open", timeout=8000)
            page.wait_for_timeout(300)

            check("微调后徽章变为「已单独微调」",
                  (page.text_content("#ws-profile-badge") or "").strip() == "已单独微调")
            check("微调后「还原为 01 资料」按钮出现",
                  page.is_visible("#btn-chat-profile-reset") is True)

            # 点「还原为 01 资料」-> 先弹确认框 -> 确认后还原并再次隐藏按钮
            page.click("#btn-chat-profile-reset")
            page.wait_for_selector("#confirm-dialog[open]", timeout=8000)
            page.click("#btn-confirm-ok")
            page.wait_for_timeout(400)
            check("确认还原后回到「跟随 01 资料库」且还原按钮重新隐藏",
                  (page.text_content("#ws-profile-badge") or "").strip() == "跟随 01 资料库"
                  and page.is_visible("#btn-chat-profile-reset") is False)

            # ---- 2.3 03 简历自动保存与防误点丢失 ----
            print("\n  [2.3] 03 简历：修改后切去其他页面/重复点击简历/切源码 tab 均不丢改动")
            page.fill("#ws-title-input", "高级后端工程师")
            page.fill("#ws-input", "高级后端工程师\nRequirements\n- 熟悉 Python\n- 熟悉 Kubernetes")
            page.click("#btn-chat-generate")
            try:
                page.wait_for_selector("#interview-dialog[open]", timeout=5000)
                page.click("#iv-skip-all")
            except Exception:
                pass
            page.wait_for_selector('#ws-status[data-status="succeeded"]', timeout=45000)
            page.wait_for_timeout(400)
            page.click("#btn-chat-open-resume")
            page.wait_for_selector('.view[data-view="resume"].is-active', timeout=15000)
            page.wait_for_selector("#studio-work:not([hidden])", timeout=15000)
            page.wait_for_timeout(500)

            # 在 WYSIWYG iframe 内直接修改内容，不手动点保存，立刻切去 02 工作区再点回「查看简历 →」
            marker = "PERSIST_EDIT_MARKER_9527"
            page.evaluate(
                """(marker) => {
                    const frame = document.querySelector('#editor-frame');
                    const doc = frame.contentDocument;
                    const h1 = doc.querySelector('.r-name') || doc.body;
                    h1.textContent = h1.textContent + ' ' + marker;
                    doc.dispatchEvent(new Event('input', { bubbles: true }));
                }""",
                marker,
            )
            # 立刻误点切去 02 工作区（未手动点保存、也未等 1.2s 定时器）
            page.click('.rail-item[data-view="workspace"]')
            page.wait_for_timeout(700)
            # 切回 03 简历，并再次点击左侧列表里的同一份简历
            page.click('.rail-item[data-view="resume"]')
            page.wait_for_timeout(300)
            page.click('#resume-list .resume-item')
            page.wait_for_timeout(500)

            after_switch = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.body.innerHTML"
            )
            check("03 修改后未点保存就切去 02 再回来并点左侧简历，修改完好保留",
                  marker in (after_switch or ""))

            # 整页 reload 后重新打开这份简历，验证改动已真正落库（不是仅靠内存）
            page.reload(wait_until="load")
            page.wait_for_selector('.rail-item[data-view="resume"]', timeout=15000)
            page.click('.rail-item[data-view="resume"]')
            page.wait_for_selector('#resume-list .resume-item', timeout=15000)
            page.click('#resume-list .resume-item')
            page.wait_for_selector("#studio-work:not([hidden])", timeout=15000)
            page.wait_for_timeout(600)
            after_reload = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.body.innerHTML"
            )
            check("整页刷新后，03 自动保存的修改仍在服务端持久化",
                  marker in (after_reload or ""))

            # 在 HTML 源码 tab 修改但不点「应用到编辑器」，直接切回「所见即所得」
            src_marker = "SOURCE_TAB_AUTOSYNC_8848"
            page.click('.tab[data-tab="source"]')
            page.wait_for_timeout(200)
            cur_src = page.input_value("#source-area")
            page.fill("#source-area", cur_src.replace(marker, src_marker))
            page.click('.tab[data-tab="wysiwyg"]')
            page.wait_for_timeout(1600)
            after_src_tab = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.body.innerHTML"
            )
            check("HTML 源码 tab 编辑后直接切回所见即所得，自动同步不丢失",
                  src_marker in (after_src_tab or ""))

            # 切换版式后仍可用「回退上一版」救回手工改动
            page.click('.tab[data-tab="layout"]')
            page.wait_for_timeout(200)
            page.click('.layout-opt[data-layout="timeline"]')
            page.click('#btn-apply-layout')
            page.wait_for_timeout(600)
            page.click('.tab[data-tab="ai"]')
            page.wait_for_timeout(200)
            page.click('#btn-ai-undo')
            page.wait_for_timeout(600)
            after_undo = page.evaluate(
                "() => document.querySelector('#editor-frame').contentDocument.body.innerHTML"
            )
            check("误切版式覆盖手工内容后，可点击「回退上一版」恢复",
                  src_marker in (after_undo or ""))

            check("全程控制台 0 条 error/warning", not console, console[:4])
            browser.close()


def main() -> int:
    test_prompt_caching_unit()
    test_ux_browser()
    print(f"\n===== 专项回归：PASS={PASS} FAIL={FAIL} =====")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
