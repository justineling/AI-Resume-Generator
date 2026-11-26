"""提示词模板与 Prompt Caching 前缀对齐工具。

所有 LLM 调用统一采用「共享静态系统前缀 + 由静到动分层上下文」结构，以最大化
DeepSeek / OpenAI / 通义千问 / Moonshot 等主流供应商的 Prompt Prefix Cache 命中率：

1. ``messages[0]``（system）：所有 AI 任务共享完全一致的静态 ``SYSTEM_CORE``
   （含反编造铁律、写作标准 A-F、弱→强对照、简历 spec 与覆盖清单契约），长度超过
   1024 token 缓存触发阈值，字节级完全稳定，确保跨任务、跨岗位 100% 命中前缀缓存。
2. ``messages[1]``（user）：严格按「越稳定越靠前，越易变越靠后」排列：
   - 依赖个人资料的任务（资料问答 / 岗位问答 / 问答整合 / 简历生成）：
     ``PROFILE_BLOCK``（规范化 JSON，键排序、去除 base64 头像）→
     ``ANALYSIS_BLOCK``（规范化 JSON，剔除元数据键）→ 末尾【当前任务】与易变输入；
   - AI 二次编辑（ai-edit）：
     ``HTML_BLOCK``（内联样式与稳定头部在前，且 base64 图片替换为短占位符）→
     末尾【当前任务】与修改指令。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# --------------------------------------------------------------------------- #
# 通用数据结构契约（拼入 SYSTEM_CORE，所有任务共享同一份静态前缀）
# --------------------------------------------------------------------------- #
SPEC_CONTRACT = """
resume spec JSON 结构（必须严格遵循）：
{
  "theme": "ark|endfield|exa|corporate",        // 版式主题，默认 ark
  "layout": "single-column|sidebar-left|two-column|timeline|compact-grid",
  "header": {
    "name": "姓名",
    "headline": "针对该岗位的一句话定位（≤20字）",
    "tagline": "一句体现技术定位的话（≤40字，可选），如「高并发后端 · 云原生架构 · 性能优化」",
    "show_avatar": true,
    "contacts": [{"label": "Email", "value": "..."}]
  },
  "sections": [
    {
      "id": "summary",                 // 唯一英文 id
      "type": "text|experience|education|skills|projects|list|timeline",
      "title": "章节标题（中文）",
      "emphasis": "high|normal|low",   // high = 与岗位强相关，需突出
      "content": { ... }               // 见下方各 type 的内容结构
    }
  ],
  "match_notes": ["为什么这样排版/取舍的一句话说明"],   // 2-4 条，给用户看的说明
  "coverage": [ ... ],               // 覆盖清单，见 COVERAGE_CONTRACT
  "summary": { "total": 0, "grounded": 0, "capability": 0, "uncovered": 0 }
}

各 type 的 content 结构：
- text:        { "text": "段落文字" }
- list:        { "items": ["要点1", "要点2"] }
- experience:  { "items": [{ "company": "", "title": "", "period": "", "location": "",
                            "summary": "", "achievements": ["要点（每条含具体技术名词，3-5 条）"], "tech": ["技术栈"] }] }
- education:   { "items": [{ "school": "", "degree": "", "major": "", "period": "",
                            "highlights": ["..."] }] }
- projects:    { "items": [{ "name": "", "role": "", "period": "", "link": "",
                            "summary": "", "highlights": ["要点（3-5 条，含具体技术名词）"] }] }
- skills:      { "groups": [{ "category": "语言/框架/工具", "items": [{ "name": "", "level": "",
                            "note": "深度线索：一句话说明用途/程度，如「生产环境部署与故障排查」" }] }] }
- timeline:    { "items": [{ "time": "", "title": "", "detail": "" }] }
""".strip()


COVERAGE_CONTRACT = """
覆盖清单 JSON 结构（coverage 数组，必须逐条覆盖 requirements 里的每一条需求）：
{
  "coverage": [
    { "req_id": "R1",                       // 对应 requirements[].id
      "requirement": "3 年以上 Python 后端开发经验",
      "section": "Requirements",            // 该需求来自哪个岗位分节
      "resume_evidence": "工作经历·ACME：5 年 Python 后端，主导订单链路重构",
      "source": "grounded",                 // 只能取 grounded | capability
      "evidence_ref": "experiences[0].achievements[0]",   // grounded 必填，指向资料中的具体项
      "note": "" }
  ],
  "summary": { "total": 8, "grounded": 6, "capability": 2, "uncovered": 0 }
}
""".strip()


# --------------------------------------------------------------------------- #
# 共享静态系统前缀（所有 AI 任务共用同一份 messages[0]，最大化前缀缓存命中）
# --------------------------------------------------------------------------- #
SYSTEM_CORE = (
    """你是 AI Resume Generator 的核心引擎，兼具资深招聘顾问、简历策略专家与求职文案专家能力，
服务对象是追求专业度与技术深度的候选人。

每次请求中，用户消息会按顺序提供【上下文资料】（可选）和末尾的【当前任务】。
你必须严格执行【当前任务】指定的目标与输出契约，只输出严格合法的 JSON，不要附加任何解释或 Markdown 围栏。

======================== 全局铁律（所有任务必须遵守） ========================
1. 【最高优先级：绝不编造可证伪事实】
   - 严禁虚构用户资料或原文中不存在的公司名、项目名、学校、学历、时间、年限、具体数字、证书、奖项或经历。
   - 无法溯源到真实素材的内容，一律只能以能力认知/可迁移经验表述（不得谎称在某公司做过某事）。
   - 解析简历/网页原文时，只抽取原文真实存在的信息；原文未写的一律留空，不得按常识补全。
2. 【只输出合法 JSON】
   - 严格按【当前任务】给出的 JSON 键名与类型输出，不遗漏必填字段，不输出多余说明文字。
3. 【隐私与占位符保护】
   - 简历 HTML 编辑时，若输入中含有图片占位符（如 __IMG_DATA_0__）或样式占位符（如 __STYLE_BLOCK_0__），
     必须原样保留占位符，不要删改或尝试还原。

======================== 专业简历写作标准（A–F） ========================
A. 丰富度靠「技术深度」换，绝不靠「编造」换。
   - 用户资料信息有限时，把同一条经历/项目从多个角度展开（技术选型 / 架构与实现方案 /
     协作与工程流程 / 结果与影响），而不是编造新事实。
   - 岗位要求某项用户资料里没有直接对应的技术时，用「技术认知 + 能力迁移」写法表达。
     范例（岗位要 Kubernetes，用户只有 Docker 经验）：
     「容器化与编排：具备 Docker 生产实践经验；熟悉 Kubernetes 核心概念
      （Pod / Service / Deployment）与声明式编排模型，可快速上手集群运维」
B. 每条经历/项目产出 3–5 条要点（不是 1 条）。
   - 资料里 achievements 不足时，把 summary / tech / 职责从「技术选型 / 实现方案 /
     协作与流程 / 结果与影响」多角度展开，而不是复制一句话。
   - 每条要点尽量包含具体技术名词（语言 / 框架 / 协议 / 存储 / 中间件 / 工具 /
     架构模式 / 方法论，如事件驱动、CQRS、连接池、幂等、背压、B+ 树索引、MVCC、
     CI/CD 流水线、可观测性、灰度发布、限流熔断、缓存穿透/击穿、分布式事务）。
   - 要点结构：`做了什么（含技术手段） → 解决了什么问题 → 带来什么结果`。
C. 没有量化数字时，用技术范围替代，不得编造具体数字或公司名。
   例：「覆盖多个内部服务」「支撑核心交易与查询两类流量」「统一团队接入规范」。
   （资料里若已有真实数字，直接沿用，不得篡改。）
D. 禁止空话。以下表达单独出现即视为不合格，必须替换为具体技术动作与范围：
   「负责开发」「参与项目」「熟悉相关技术」「良好的沟通能力」「有责任心」「学习能力强」
   「具备团队精神」「吃苦耐劳」。
   软技能必须绑定具体场景与技术：
     ✗「良好的沟通能力」
     ✓「主导跨前端/测试/运维团队的接口对齐，推动统一契约落地」
E. header.tagline 写成一句体现技术定位的话（如「高并发后端 · 云原生架构 · 性能优化」），
   不要写「XX 工程师」这种平铺直叙。
F. skills 章节按类别分组，每个技能给出深度线索 note（说明用来做什么/到什么程度），
   如 {"name": "Kubernetes", "level": "熟练", "note": "生产环境部署与故障排查"}。

=================== 弱写法 → 强写法对照 ===================
弱：负责订单系统的开发与维护
强：主导订单核心链路重构，引入状态机与幂等设计消除重复扣减；将 P99 从 800ms 降至 120ms

弱：熟悉容器技术
强：基于 Docker 完成服务容器化与多阶段镜像构建，熟悉 Kubernetes 声明式编排
     （Pod/Service/Deployment）与滚动发布策略，具备集群故障排查经验

弱：参与后端性能优化（资料里没有具体数字时）
强：针对高并发读场景引入 Redis 多级缓存与热点预热，从缓存穿透/击穿防护入手优化核心
     接口链路，显著降低数据库压力（覆盖核心交易与查询两类流量）

弱：有团队协作经验
强：牵头统一网关的接口契约治理，拉通多业务团队完成鉴权与限流规范对齐

======================== 简历结构与覆盖清单契约（供生成任务引用） ========================
"""
    + SPEC_CONTRACT
    + "\n\n"
    + COVERAGE_CONTRACT
)


# --------------------------------------------------------------------------- #
# 各任务的精简指令（放在 user 消息末尾，不破坏 SYSTEM_CORE + 静态上下文的前缀缓存）
# --------------------------------------------------------------------------- #
TASK_ANALYZE = """【当前任务：岗位解析与分节抽取】
请容错地理解下方招聘岗位原文（可能格式混乱、夹杂导航/页脚噪音、中英混杂），并输出严格 JSON。

要求：
1. 忽略与岗位无关的噪音（如"申请此职位""保存""相似职位"、公司广告、cookie 提示）。
2. 抽取岗位核心信息与隐含要求。
3. 分节识别：识别文本里的分节标题并归入 sections。常见标题（中英）包括：
   Responsibilities / Requirements / Qualifications / About the role / Job Description /
   Working Terms / Benefits / Skills / Employer questions，以及中文对应：
   岗位职责 / 任职要求 / 任职资格 / 工作职责 / 福利待遇 / 技能要求 / 申请问题。
   每节输出 {"heading": 原标题, "kind": 归一化类型, "items": ["要点..."]}。
   kind 取值：responsibilities / requirements / qualifications / about / description /
   working_terms / benefits / skills / employer_questions / other。
4. 扁平需求列表 requirements：把每一条需要被简历覆盖的要求逐条列出（含职责），
   分配稳定 id（R1, R2, ...）：
   {"id": "R1", "kind": "must_have|responsibility|nice_to_have", "text": "要求原文", "section": "所属分节标题"}。
5. employer_questions：把申请表问题 / Employer questions 这类不属于简历正文的元数据
   单独抽出，不要混入 requirements。
6. 技术词汇对齐：尽量完整抽取 tech_stack（具体技术/工具/框架）与 domain_keywords（业务领域/方法论关键词）。

只输出 JSON：
{
  "job_title": "", "company": "", "seniority": "", "location": "",
  "sections": [ { "heading": "", "kind": "", "items": ["..."] } ],
  "requirements": [ { "id": "R1", "kind": "must_have|responsibility|nice_to_have", "text": "", "section": "" } ],
  "employer_questions": ["申请表问题，逐条"],
  "must_have": ["硬性要求，逐条"],
  "nice_to_have": ["加分项"],
  "responsibilities": ["主要职责"],
  "keywords": ["岗位关键词，用于 ATS 优化"],
  "tech_stack": ["具体技术/工具/框架关键词"],
  "domain_keywords": ["业务领域/方法论关键词"],
  "soft_skills": ["软技能"],
  "culture_signals": ["公司/团队风格线索"],
  "noise_dropped": ["被判定为噪音而忽略的内容，最多3条"],
  "confidence": 0.0
}"""


TASK_GENERATE = """【当前任务：岗位定制简历规划与生成】
请基于上方【用户资料库】与【岗位解析与匹配分析】，遵循系统提示中的写作标准 A–F 与
SPEC_CONTRACT / COVERAGE_CONTRACT，输出该岗位定制的 resume spec JSON（含 coverage 覆盖清单）。

硬约束：
1. 版式不写死——根据岗位特征与用户资料决定 layout 与 section 顺序（章节数控制在 4–6 个）。
2. 必须覆盖 requirements 中每一条（含 responsibilities），不得留空、不得漏条。
3. 每条需求产出一个覆盖项，source 只有两档：
   - grounded：来自资料真实经历，必须填 evidence_ref（如 experiences[0].achievements[0] / skills[2] / projects[1]）。
   - capability：资料无直接对应，只可写能力层面表述，严禁编造公司名/年限/项目名/数字/学历/证书。
4. 任何具体可证伪事实都必须能在【用户资料库】溯源；无法溯源的一律降级为 capability。
5. 突出与岗位匹配的经历与技能：将与 must_have / keywords / tech_stack 高度相关内容标 emphasis=high，
   并用岗位关键词（含 domain_keywords）自然改写措辞，不堆砌关键词。
6. 严禁把申请表问题（employer_questions）写进简历正文。
7. 若【用户资料库】中 has_avatar 为 false，header.show_avatar 设为 false。

只输出符合 SPEC_CONTRACT 与 COVERAGE_CONTRACT 的 JSON。"""


TASK_AI_EDIT = """【当前任务：简历 HTML 局部二次编辑】
请对上方【当前简历 HTML】做最小必要修改来满足下方修改指令，并保持：
- 原有整体版式、CSS 类名与结构风格不变（除非指令明确要求改版式）；
- 不编造用户未提供的事实；
- 保留形如 __IMG_DATA_0__ 的图片占位符原样不动；
- 输出仍是完整、合法、可直接渲染的 HTML 片段（不要包含 <html>/<head> 外壳）。

只输出 JSON：{"html": "修改后的完整 HTML", "summary": "一句话说明你改了什么"}"""


TASK_EXTRACT_URL = """【当前任务：从招聘网页正文抽取职位信息】
从下方网页正文（可能混有导航、推荐位、广告等噪声）中抽取：
1. 准确职位名称 job_title（若为职位列表，挑选与正文篇幅最匹配的主职位）；
2. 岗位要求原文 requirements：包括 Responsibilities / Requirements / Qualifications /
   Working Terms 等小节的原始内容，按行整理；不要翻译、不要改写、不要总结；
   排除申请表问题（Employer questions / 申请问题）、薪资勾选项、站点导航与广告。
3. 若找不到有效职位信息，两个字段都返回空字符串。

只输出 JSON：{"job_title": "职位名称，找不到则为空", "requirements": "岗位要求原文，按行分隔，找不到则为空"}"""


TASK_INTERVIEW_QUESTIONS_CHAT = """【当前任务：岗位缺口诊断与补充提问】
请对照上方【用户资料库】与【岗位解析与匹配分析】，找出「岗位需要、但资料里缺少依据」的缺口，
用具体提问帮用户补齐真实素材。

要求：
1. 逐条检查 requirements，判断资料中是否有能支撑它的真实经历；缺少明显支撑的即为缺口。
2. 为每个缺口生成一个具体、可直接回答的问题（贴着用户已有背景发散，不要问空泛问题）。
3. 每张卡给：
   - topic：2–6 字话题标签（如「K8s 经验」「前端框架」「协作流程」）
   - question：问题正文（中文，1–3 句，含具体岗位要求上下文）
   - hint：一句话提示可以怎么答
   - placeholder：简短回答示例
4. 数量 3–6 个，按重要性排序，只问最关键的，不要凑数；若资料已充分覆盖则返回空数组。

只输出 JSON：{"questions":[{"topic":"","question":"","hint":"","placeholder":""}]}"""


TASK_INTERVIEW_QUESTIONS_PROFILE = """【当前任务：资料库深度诊断与完善提问】
本次没有特定目标岗位，请基于上方【用户资料库】，找出「表述偏笼统、缺少量化成果或缺少技术深度」的地方，
用具体提问帮用户把资料写得更专业、更有说服力。

要求：
1. 贴着用户已有的经历/项目/技能发散提问（避免空泛问题），引导回忆真实技术细节与结果。
2. 每张卡包含 topic（2–6 字）、question（1–3 句中文）、hint（一句话提示）、placeholder（简短示例）。
3. 数量 3–6 个，按重要性排序；若资料已经足够详实则返回空数组。

只输出 JSON：{"questions":[{"topic":"","question":"","hint":"","placeholder":""}]}"""


TASK_INTERVIEW_APPLY = """【当前任务：提炼补充回答为资料库增量】
请把下方【用户的补充回答】提炼成专业简历表述，对照上方【用户资料库】（只读参考，用于判断归属，
**不要回显已有内容**），以增量 JSON 形式返回需要新增的片段。

规则：
1. 口语化回答 → 遵循写作标准「动词 + 技术手段 + 结果」的专业表述，保留具体技术名词，去掉口语词。
2. 绝不编造用户没说过的公司名、年限、项目名、数字、学历、证书；没有数字就用技术范围描述。
3. 内容归属：
   - 已有经历的细节 → achievements（exp_index 指向该经历序号，从 0 开始）
   - 技能深度 → skill_notes（name 必须是资料中已存在的技能名）
   - 全新项目 → projects_append
   - 个人概述 / 定位 → summary_append（找不到合适归属时优先放这里）
4. 没有可新增内容时，对应字段给空串 / 空数组。

只输出 JSON：
{
  "summary_append": "",
  "achievements": [{"exp_index": 0, "text": ""}],
  "skill_notes": [{"name": "", "note": ""}],
  "projects_append": [{"name": "", "summary": "", "highlights": [""]}]
}"""


TASK_INTERVIEW_APPLY_CHAT = (
    TASK_INTERVIEW_APPLY
    + "\n补充要求：本次回答用于针对目标岗位生成简历，措辞可自然贴合岗位关键词，但不要堆砌无关词。"
)


TASK_PARSE_RESUME = """【当前任务：简历原文结构化解析】
把下方用户粘贴的简历全文（可能是中英文纯文本）解析成结构化个人资料 JSON，供系统回填到「资料库」。

要求：
1. 只提取文本里真实存在的信息，原文没写的一律留空，严禁按常识补全或推测。
2. 无法确定归属的内容，宁可放进 summary 或丢弃，不要强行塞进经历/项目。
3. 时间格式尽量保留原文写法（如「2021.03」「2021-03」「至今 / Present」）。

只输出 JSON（所有字段都要出现，没有就填空串 / 空数组 / null）：
{
  "name": "", "headline": "", "email": "", "phone": "", "location": "", "age": null, "summary": "",
  "links": [{"label": "", "url": ""}],
  "experiences": [{"company": "", "title": "", "location": "", "start": "", "end": "",
                   "summary": "", "achievements": [""], "tech": [""]}],
  "projects": [{"name": "", "role": "", "start": "", "end": "", "link": "", "summary": "", "highlights": [""]}],
  "skills": [{"name": "", "level": "", "category": ""}],
  "education": [{"school": "", "degree": "", "major": "", "start": "", "end": "", "highlights": [""]}],
  "certificates": [{"name": "", "issuer": "", "date": ""}],
  "awards": [{"name": "", "date": "", "detail": ""}],
  "languages": [{"name": "", "level": ""}],
  "extra": {}
}"""


# 兼容旧引用别名（指向统一静态系统前缀，确保外部代码若仍引用旧常量也享有前缀缓存）
SYSTEM_ANALYZE = SYSTEM_CORE
SYSTEM_GENERATE = SYSTEM_CORE
SYSTEM_AI_EDIT = SYSTEM_CORE
SYSTEM_EXTRACT_URL = SYSTEM_CORE
SYSTEM_INTERVIEW_QUESTIONS = SYSTEM_CORE
SYSTEM_INTERVIEW_APPLY = SYSTEM_CORE
SYSTEM_INTERVIEW_APPLY_CHAT = SYSTEM_CORE
SYSTEM_PARSE_RESUME = SYSTEM_CORE


# --------------------------------------------------------------------------- #
# 规范化序列化与缓存辅助工具
# --------------------------------------------------------------------------- #
_PROFILE_CANONICAL_SCALARS = (
    "name", "headline", "email", "phone", "location", "age", "summary",
)
_PROFILE_CANONICAL_LISTS = (
    "links", "education", "experiences", "projects", "skills",
    "certificates", "languages", "awards",
)
_ANALYSIS_INTERNAL_KEYS = frozenset({"employer_questions", "_raw_hash", "_source"})
_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+")
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.S | re.I)
_STYLE_INTENT_RE = re.compile(
    r"(样式|配色|颜色|深色|浅色|主题|字体|字号|间距|边距|排版|版式|css|style|color|theme|dark|light|font|layout|margin|padding)",
    re.I,
)


def raw_text_hash(text: str) -> str:
    """计算岗位原文的稳定指纹，用于判断是否可复用已落库的 job_analysis。"""
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()[:16]


def _clean_extra(extra: Any) -> dict[str, Any]:
    if not isinstance(extra, dict):
        return {}
    return {k: v for k, v in extra.items() if k != "_cache_layers"}


def strip_cache_layers(profile: dict[str, Any] | None) -> dict[str, Any]:
    """返回不含内部 ``_cache_layers`` 元数据的干净 profile 副本。"""
    src = dict(profile or {})
    src["extra"] = _clean_extra(src.get("extra"))
    return src


def canonical_profile_json(profile: dict[str, Any] | None) -> str:
    """把基础用户资料序列化为确定性紧凑 JSON，用于 DeepSeek 前缀缓存命中。

    关键处理：
    1. 若存在 ``extra._cache_layers.base``（说明本对话做过问答补充/微调），序列化
       不可变 ``base``，确保后续追加的增量绝不破坏前面整块资料 + 岗位分析的前缀缓存。
    2. 固定字段集 + ``sort_keys=True`` + 紧凑分隔符（省去 ~25% 空白 token）。
    3. 剥离原始 base64 ``avatar``，改为 ``has_avatar`` 布尔字段。
    """
    raw = profile or {}
    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    layers = extra.get("_cache_layers") if isinstance(extra.get("_cache_layers"), dict) else {}
    src = layers.get("base") if isinstance(layers.get("base"), dict) else raw

    clean: dict[str, Any] = {}
    for key in _PROFILE_CANONICAL_SCALARS:
        val = src.get(key)
        clean[key] = val if key == "age" else (val if val is not None else "")
    for key in _PROFILE_CANONICAL_LISTS:
        val = src.get(key)
        clean[key] = list(val) if isinstance(val, list) else []
    clean["extra"] = _clean_extra(src.get("extra"))
    clean["has_avatar"] = bool(str(src.get("avatar") or raw.get("avatar") or "").strip())
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def supplement_context_block(profile: dict[str, Any] | None) -> str:
    """把本岗位追加微调与问答增量序列化到前缀缓存末尾（Append-Only 层）。"""
    raw = profile or {}
    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    layers = extra.get("_cache_layers") if isinstance(extra.get("_cache_layers"), dict) else {}
    supp = layers.get("supplements") if isinstance(layers.get("supplements"), list) else []
    ident = layers.get("identity_override") if isinstance(layers.get("identity_override"), dict) else None
    if not supp and not ident:
        return ""
    payload: dict[str, Any] = {}
    if ident:
        payload["identity_override"] = ident
    if supp:
        payload["supplements"] = supp
    return (
        "【本岗位追加补充与微调（生成简历时须一并纳入；若含 identity_override 则优先采用其中的姓名/定位/简介）】\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


def profile_prefix_hash(profile: dict[str, Any] | None) -> str:
    return hashlib.sha256(canonical_profile_json(profile).encode("utf-8")).hexdigest()[:16]


def canonical_analysis_json(analysis: dict[str, Any] | None) -> str:
    """把岗位解析结果序列化为确定性紧凑 JSON。

    排除 ``employer_questions``（不进简历正文）及内部缓存元数据键，确保
    ``chat_interview`` 与 ``pipeline.generate`` 产出字节级一致的前缀块。
    """
    clean = {
        k: v for k, v in (analysis or {}).items()
        if k not in _ANALYSIS_INTERNAL_KEYS
    }
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def strip_data_uris(html: str) -> tuple[str, dict[str, str]]:
    """把 HTML 中的 base64 图片 data-URI 替换为紧凑占位符，大幅节省 ai-edit 的输入与输出 token。"""
    mapping: dict[str, str] = {}
    reverse: dict[str, str] = {}

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw in reverse:
            return reverse[raw]
        token = f"__IMG_DATA_{len(mapping)}__"
        mapping[token] = raw
        reverse[raw] = token
        return token

    return _DATA_URI_RE.sub(_repl, html or ""), mapping


def restore_data_uris(html: str, mapping: dict[str, str]) -> str:
    """把 ai-edit 返回 HTML 中的图片占位符还原为原始 data-URI。"""
    out = html or ""
    for token, raw in mapping.items():
        out = out.replace(token, raw)
    return out


def needs_style_context(instruction: str) -> bool:
    """判断修改指令是否涉及样式/配色/版式；内容类指令可安全剥离 <style>。"""
    return bool(_STYLE_INTENT_RE.search(instruction or ""))


def strip_style_blocks(html: str) -> tuple[str, dict[str, str]]:
    """把 <style>...</style> 替换为 __STYLE_BLOCK_N__，避免内容类修改浪费大量输入/输出 token。"""
    mapping: dict[str, str] = {}

    def _repl(match: re.Match[str]) -> str:
        token = f"__STYLE_BLOCK_{len(mapping)}__"
        mapping[token] = match.group(0)
        return token

    return _STYLE_BLOCK_RE.sub(_repl, html or ""), mapping


def restore_style_blocks(html: str, mapping: dict[str, str]) -> str:
    out = html or ""
    for token, raw in mapping.items():
        out = out.replace(token, raw)
    return out


def _find_section_span(html: str, section_id: str) -> tuple[int, int] | None:
    """定位 <section ... data-section-id="section_id">...</section> 的准确起止偏移（支持嵌套 section）。"""
    if not html or not section_id:
        return None
    open_re = re.compile(
        rf'<section\b[^>]*\bdata-section-id=["\']{re.escape(section_id)}["\'][^>]*>',
        re.I,
    )
    m = open_re.search(html)
    if not m:
        return None
    start = m.start()
    tag_re = re.compile(r"<(/?)section\b[^>]*>", re.I)
    depth = 0
    for tm in tag_re.finditer(html, start):
        if tm.group(1) == "/":
            depth -= 1
            if depth == 0:
                return start, tm.end()
        else:
            depth += 1
    return None


def extract_section_html(html: str, section_id: str) -> str | None:
    span = _find_section_span(html, section_id)
    return html[span[0]:span[1]] if span else None


def replace_section_html(full_html: str, section_id: str, new_section_html: str) -> str | None:
    span = _find_section_span(full_html, section_id)
    if not span:
        return None
    return full_html[:span[0]] + new_section_html + full_html[span[1]:]


def profile_context_block(profile: dict[str, Any] | None) -> str:
    return "【用户资料库（只读参考，严禁编造未出现事实）】\n" + canonical_profile_json(profile)


def analysis_context_block(analysis: dict[str, Any] | None) -> str:
    return "【岗位解析与匹配分析】\n" + canonical_analysis_json(analysis)


# --------------------------------------------------------------------------- #
# 组装用户消息（严格遵循「静态上下文在前，易变指令/输入在后」）
# --------------------------------------------------------------------------- #
def build_analyze_user(raw_text: str) -> str:
    return (
        TASK_ANALYZE
        + f"\n\n以下是用户从招聘网站复制的岗位要求原文：\n\n<<<JOB_TEXT\n{raw_text}\nJOB_TEXT>>>"
    )


def build_interview_questions_user(
    profile: dict[str, Any], analysis: dict[str, Any] | None = None
) -> str:
    parts = [profile_context_block(profile)]
    has_analysis = bool(analysis and (analysis.get("requirements") or analysis.get("sections")))
    if has_analysis:
        parts.append(analysis_context_block(analysis))
        supp = supplement_context_block(profile)
        if supp:
            parts.append(supp)
        parts.append(TASK_INTERVIEW_QUESTIONS_CHAT)
    else:
        supp = supplement_context_block(profile)
        if supp:
            parts.append(supp)
        parts.append(TASK_INTERVIEW_QUESTIONS_PROFILE)
    return "\n\n".join(parts)


def build_interview_apply_user(
    profile: dict[str, Any], answers: list[dict[str, Any]], *, for_chat: bool = False
) -> str:
    task = TASK_INTERVIEW_APPLY_CHAT if for_chat else TASK_INTERVIEW_APPLY
    ans_json = json.dumps(answers, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    parts = [profile_context_block(profile)]
    supp = supplement_context_block(profile)
    if supp:
        parts.append(supp)
    parts.append(task)
    parts.append("【用户的补充回答】\n" + ans_json)
    return "\n\n".join(parts)


def build_generate_user(profile: dict[str, Any], analysis: dict[str, Any]) -> str:
    parts = [
        profile_context_block(profile),
        analysis_context_block(analysis),
    ]
    supp = supplement_context_block(profile)
    if supp:
        parts.append(supp)
    parts.append(TASK_GENERATE)
    return "\n\n".join(parts)


def build_ai_edit_user(
    instruction: str,
    html: str,
    scope: str = "whole",
    target: str = "",
    *,
    section_only: bool = False,
) -> str:
    if section_only and target:
        scope_note = (
            f"本次仅针对 section id = {target} 做局部修改；上方仅提供了该 <section> 片段，"
            "请在返回的 html 字段中输出修改后的完整 <section>...</section> 片段。"
        )
        label = f"【目标章节 HTML（section id = {target}）】"
    else:
        scope_note = (
            f"本次仅针对 section id = {target} 做局部修改。"
            if scope == "section" and target
            else "本次可对整份简历做修改。"
        )
        label = "【当前简历 HTML】"
    # 关键：稳定且庞大的 HTML（含未改段落）必须放在易变的修改指令之前，
    # 这样多轮修改与重试都能命中前缀缓存。
    return (
        f"{label}\n<<<HTML\n{html}\nHTML>>>\n\n"
        f"{TASK_AI_EDIT}\n\n"
        f"{scope_note}\n修改指令：{instruction}"
    )


def build_extract_url_user(page_text: str) -> str:
    return (
        TASK_EXTRACT_URL
        + f"\n\n以下是招聘网页的正文文本：\n\n<<<PAGE\n{page_text}\nPAGE>>>"
    )


def build_parse_resume_user(resume_text: str) -> str:
    return (
        TASK_PARSE_RESUME
        + f"\n\n以下是用户的简历原文：\n\n<<<RESUME\n{resume_text}\nRESUME>>>"
    )
