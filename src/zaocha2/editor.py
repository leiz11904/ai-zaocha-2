"""模块5：标题竞争（10选1）及主编策划模块。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.content_strategy import classify_content_type, extract_reference_links
from zaocha2.fact_checker import EvidencePack
from zaocha2.llm_client import GeminiClient
from zaocha2.topic_engine import TopicCluster

TITLE_STYLES = ["热点型", "成果型", "反差型", "悬念型", "行业趋势型"]


@dataclass
class TitleCandidate:
    title: str
    style: str
    char_len: int
    score: float
    passed_compliance: bool
    reject_reason: str = ""


@dataclass
class EditorialBrief:
    selected_title: str
    backup_titles: list[str]
    all_candidates: list[TitleCandidate]
    angle: str
    opening_hook: str
    sections: list[dict[str, Any]]
    takeaway: str
    chart_specs: list[dict[str, Any]]
    visual_prompts: list[dict[str, str]]
    reused_source_images: list[dict[str, str]] = field(default_factory=list)
    is_special_topic: bool = False
    target_min_chars: int = 450
    target_max_chars: int = 1100
    metadata: dict[str, Any] = field(default_factory=dict)


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _visible_title_len(title: str) -> int:
    """按微信公众号中文视觉字宽计算标题长度：中文/全角字符计 1 字，英文/数字/半角字符计 0.5 字。"""
    import math

    s = title.strip()
    cjk_or_full = sum(1 for ch in s if ord(ch) > 127)
    ascii_half = len(s) - cjk_or_full
    return int(math.ceil(cjk_or_full + ascii_half * 0.5))


class ChiefEditor:
    """V3.0 专业 AI 科技媒体主编策划与多方向标题竞争器（程序化硬过滤 + 多维评分，不盲信模型自评）。"""

    def __init__(
        self,
        config: AppConfig,
        compliance: ComplianceEngine,
        llm: GeminiClient,
    ) -> None:
        self.config = config
        self.compliance = compliance
        self.llm = llm
        ed = config.editorial_style.get("editorial", {})
        self.target_max_len = int(ed.get("title_target_max_chars", 26))
        self.hard_max_len = max(int(ed.get("title_hard_max_chars", 32)), 32)
        self.special_min_score = float(ed.get("special_topic_min_score", 88.0))
        self.normal_min_chars = int(ed.get("normal_min_chars", 450))
        self.normal_max_chars = int(ed.get("normal_max_chars", 1100))
        self.special_max_chars = int(ed.get("special_max_chars", 1600))
        self.min_inline_images = int(ed.get("min_inline_images", 3))
        self.max_inline_images = int(ed.get("max_inline_images", 8))

    BORING_PR_TITLE_RE = re.compile(
        r"(重磅来袭|一文看懂|深度解析|史诗级|震撼发布|震撼上线)"
    )
    BORING_PR_COLON_RE = re.compile(
        r"^[A-Za-z0-9\u4e00-\u9fff\s\-\.]{1,14}(?:大升级|重磅升级|重磅发布|重磅上线)[：:]"
    )
    TECH_BRAND_OR_MODEL_RE = re.compile(
        r"(OpenAI|ChatGPT|GPT-[\d\.]+|Claude|Anthropic|Google|Gemini|DeepMind|"
        r"DeepSeek|Qwen|千问|通义|阿里|腾讯|混元|字节|豆包|智谱|GLM|Kimi|月之暗面|"
        r"MiniMax|阶跃|华为|英伟达|NVIDIA|Meta|Llama|Mistral|Ollama|vLLM|Cursor|"
        r"Windsurf|Codex|Apple|苹果|微软|Microsoft|Hugging\s*Face|GitHub|Sora|Veo|AlphaFold)",
        re.IGNORECASE,
    )

    def score_and_select_titles(
        self,
        run_id: str,
        raw_candidates: list[Any],
        *,
        editor_pick: str = "",
    ) -> tuple[str, list[str], list[TitleCandidate]]:
        evaluated: list[TitleCandidate] = []
        seen: set[str] = set()
        compliant_backup_pool: list[TitleCandidate] = []
        pick_clean = (editor_pick or "").strip()

        for item in raw_candidates:
            if isinstance(item, str):
                title, style = item.strip(), "综合"
            elif isinstance(item, dict):
                title = str(item.get("title", "")).strip()
                style = str(item.get("style", "综合")).strip()
            else:
                continue
            if not title or title in seen:
                continue
            seen.add(title)
            clen = _visible_title_len(title)
            comp = self.compliance.check_text(run_id, "title", title)

            reject_reason = ""
            if not comp.passed:
                reject_reason = comp.summary()
            elif clen > self.hard_max_len:
                reject_reason = f"标题视觉字宽 {clen} 超过上限 {self.hard_max_len}"
            elif clen < 8:
                reject_reason = f"标题过短({clen}字)，信息量不足"
            elif self.BORING_PR_COLON_RE.search(title):
                reject_reason = "命中套路化公关标题开头（如‘XX大升级：’），缺乏新闻吸引力"

            score = 55.0
            if not reject_reason:
                utf8_bytes = len(title.encode("utf-8"))
                if utf8_bytes <= 63:
                    # 微信草稿箱 API 标题上限 64 UTF-8 字节，<=63 字节保证零截断
                    score += 10.0
                if 13 <= clen <= self.target_max_len:
                    score += 14.0
                elif 10 <= clen <= self.hard_max_len:
                    score += 7.0
                # 1. 核心企业、产品或可识别模型名称（V3.0 04 优先要素）
                if self.TECH_BRAND_OR_MODEL_RE.search(title):
                    score += 10.0
                # 2. 有价值的性能数字、成本/速度变化或明确量级
                if re.search(
                    r"(\d+(?:\.\d+)?[%xX倍万亿GBKMB小时分钟秒美元元刀款]|十分之一|四分之一|三分之一|一半|翻倍|翻三倍)",
                    title,
                ):
                    score += 10.0
                # 3. 明确的新闻动作、成果、行业问题或反差结构
                if any(
                    k in title
                    for k in (
                        "开源", "发布", "上线", "突破", "提速", "降价", "成本", "实测",
                        "对比", "架构", "推理", "多模态", "智能体", "芯片", "算力",
                        "为什么", "如何", "背后", "转向", "比", "省", "不用", "？", "：",
                    )
                ):
                    score += 8.0
                # 3b. 反差感与点击欲加分（低门槛/小参数/低成本 vs 强能力，或打破常识的事实反差）
                has_contrast_cue = any(
                    k in title
                    for k in (
                        "不用", "不靠", "告别", "只需", "只要", "就能", "单卡", "边听边",
                        "居然", "却", "反超", "减半", "砍", "压至", "压到", "省", "打破", "翻倍", "？",
                    )
                )
                if has_contrast_cue or style == "反差型":
                    score += 12.0
                # 4. 抑制夸张公关词与滥用感叹号
                if self.BORING_PR_TITLE_RE.search(title):
                    score -= 22.0
                if title.count("！") > 1 or title.count("!") > 1:
                    score -= 14.0
                if style in TITLE_STYLES:
                    score += 3.0
                if pick_clean and title == pick_clean and not self.BORING_PR_TITLE_RE.search(title):
                    score += 8.0
            else:
                score = 0.0

            cand = TitleCandidate(
                title=title,
                style=style,
                char_len=clen,
                score=round(score, 2),
                passed_compliance=(reject_reason == ""),
                reject_reason=reject_reason,
            )
            evaluated.append(cand)
            if comp.passed and 8 <= len(title) <= 60:
                compliant_backup_pool.append(cand)

        valid = sorted(
            [c for c in evaluated if c.passed_compliance],
            key=lambda x: x.score,
            reverse=True,
        )
        if not valid and compliant_backup_pool:
            compliant_backup_pool.sort(key=lambda x: (1 if self.BORING_PR_COLON_RE.search(x.title) else 0, x.char_len))
            best_fallback = compliant_backup_pool[0]
            best_fallback.passed_compliance = True
            best_fallback.score = 65.0
            valid = compliant_backup_pool[:3]

        if not valid:
            raise RuntimeError("候选标题全部未通过国内合规或准确性校验，无法成稿")

        selected = valid[0].title
        backups = [c.title for c in valid[1:3]]
        return selected, backups, evaluated

    def plan(
        self,
        run_id: str,
        cluster: TopicCluster,
        pack: EvidencePack,
        *,
        briefing_mode: bool = False,
        briefing_summary: dict[str, Any] | None = None,
    ) -> EditorialBrief:
        strategy = classify_content_type(cluster, self.config)
        ref_links = extract_reference_links(cluster, limit=3)
        is_special = briefing_mode or (
            cluster.score_total >= self.special_min_score and len(pack.verified_metrics) >= 4
        )
        max_chars = self.special_max_chars if is_special else self.normal_max_chars

        themes_cfg = self.config.editorial_style.get("visual_brand", {}).get("article_visual_themes", {})
        theme_keys = ", ".join(themes_cfg.keys()) or "editorial_clean_tech"

        n_src_imgs = len(pack.source_images)
        if briefing_mode:
            b_info = briefing_summary or {}
            top_n = int(b_info.get("top_count", 3))
            sec_n = int(b_info.get("secondary_count", 5))
            prompt = (
                "你是「热乎的AI早茶」微信公众号资深 AI 科技媒体主编，今天生产的是【每日多热点 AI 早茶简报】（不固定单一主题，覆盖当日最热的多条 AI 大事，参考高质量科技早报风格：高信息密度、零废话、重事实与反差）。\n\n"
                "请严格基于【一手核验证据包】（其中已标注 `[重点1]..[重点3]` 和 `[快讯1]..[快讯N]`）输出 JSON 策划方案：\n"
                "1. 标题竞争（candidate_titles）：生成 **6～8 个不同方向**的候选标题，必须把今日最爆的 **1～2 条核心新闻反差**浓缩进标题（可带“｜AI早茶”或直接双热点并列，如“OpenAI冲刺IPO、谷歌全双工模型发布”）：\n"
                "   - 严禁平铺直叙的“今日AI新闻汇总/AI早报来了”这类无信息量标题！必须含具体大厂/模型名 + 核心数字或反差动作；\n"
                "   - 严禁未经证实的“全球第一/史上最强/全面碾压”或滥用感叹号；标题严格控制在 14～21 个汉字以内（<=63 UTF-8 字节防微信截断）；在 `best_click_title` 填出最有反差感和点击欲的首选标题。\n"
                "2. 开篇策划（opening_hook <=80字）：\n"
                "   - 一句话利落点出今日最值得看的 2～3 条核心看点，直接进入正文，不写空洞问候或套话。\n"
                "3. 正文固定两段式结构（sections — 严格对齐“三条重点 + 其他值得看”）：\n"
                f"   - 第 1 节 heading 固定为 `三条重点`：按热度排列 `{top_n}` 条当日最重磅新闻（`1.` `2.` `3.`），每条用加粗导语点破核心反差/结论，随后 2～3 句讲透具体事实、对个人/企业/行业的影响及关键细节；\n"
                f"   - 第 2 节 heading 固定为 `其他值得看`：用圆点列表（`•`）收录 `{sec_n}` 条次热精选快讯，每条用加粗短标题开头，1～2 句交代最核心的硬核事实、数字或关键提醒（如避免混淆的事实勘误）。\n"
                "4. 差异化视觉配图规划（3～4 张精选配图，服务于“三条重点”）：\n"
                f"   - 当前证据包 `available_official_images` 已提取 {n_src_imgs} 张来自今日重点新闻的官方原图，只要与对应重点匹配必须优先在 `reuse_source_images` 选用；\n"
                "   - `chart_specs` 输出 `[]`（多热点简报不强塞图表，除非单条重点有极清晰的多项对比数据）；\n"
                "   - `visual_prompts` 仅补充封面（role='cover'）与未覆盖的重点新闻配图（正文配图总数控制在 3～4 张，每张紧扣对应那条重点新闻）。\n"
            )
        else:
            prompt = (
                "你是「热乎的AI早茶」微信公众号资深 AI 科技媒体编辑（兼具专业科技媒体的事实准确度与大众科技爆款的强可读性，不设个人IP、个人观察或小编手记栏目）。\n"
                f"当前识别的新闻类型：【{strategy.label}】（{strategy.content_type}）。\n"
                f"该类型内容策划重点：{strategy.focus}。\n"
                f"该类型配图视觉方向：{strategy.visual_guidance}。\n\n"
                "请基于【一手核验证据包】输出 JSON 策划方案，严格遵守以下创作规范：\n"
                "1. 标题竞争（candidate_titles）：生成 **6～8 个不同方向**的候选标题，**首选必须是有强烈事实反差、让人一眼想点进去看的标题**：\n"
                "   - 重点制造基于真实事实的反差（例如：小参数/单张显卡/低成本 vs 过去需要昂贵设备或云端大集群才能干的活；旧流程的慢/贵 vs 新方案的直觉变化），避免平铺直叙的通稿式标题（如“XX开源XX模型”这种没有反差感的纯公告句）。\n"
                "   - 包含核心企业/产品/可识别模型名称与关键变化数字；严禁无意义夸张词、未经证实的“全球第一/史上最强/全面碾压”、虚构竞争冲突或滥用感叹号；付费会员权益严禁写成“白嫖/免费用/白用”。\n"
                "   - 标题长度控制在 14～21 个汉字以内（<=63 UTF-8 字节，防止微信公众号后台截断尾字）；在 `best_click_title` 字段填出反差感最强、最吸引点击且 100% 符合事实的首选标题。\n"
                "2. 开篇策划（opening_hook <=100字）：\n"
                "   - 直接用最直白的话抛出核心反差与关键事实：谁发布了什么、打破了什么旧门槛、为什么普通人和企业都该关注。\n"
                "   - 禁用模板开头：“你是不是还在…/以前我们不得不…/现在只需要…/试想一下…/在这个AI飞速发展的时代…/重磅来袭…”。\n"
                "3. 正文结构（sections — 严格采用「前半部分讲清影响与生活例子 + 后半部分再讲技术要点」的倒金字塔结构）：\n"
                f"   - {strategy.structure_hint}。\n"
                "   - **前半部分（第 1 节，必看核心）**：专门讲清楚「这件事对**普通个人**和**企业**到底有什么实际影响」，语言必须简单直白，尽量举 1～2 个贴近生活或日常工作的具体应用场景例子（如跨国会议、看外语课、企业降本等，基于真实能力合理举例，不编造虚假亲身体验或虚构客户案例），保证哪怕读者只看前半篇也能完全听懂、觉得有用。\n"
                "   - **后半部分（第 2～3 节，技术拆解）**：再展开核心技术要点、关键参数、实测对比和硬件/授权使用边界；保留有价值的真实参数，技术术语首次出现时用大白话顺带解释。\n"
                "4. 差异化视觉配图规划（配图必须帮助读者理解正文，禁止凑数与雷同！）：\n"
                f"   - 当前证据包 `available_official_images` 已提取 {n_src_imgs} 张官方原图，只要与正文匹配必须优先在 `reuse_source_images` 选用。\n"
                "   - `chart_specs`：仅当证据包存在 2 个以上可核验的真实对比数据时输出 1 个（slot_id='chart_1'，注明真实来源与测试条件），无真实对比数据时输出 `[]`。\n"
                f"   - `visual_prompts`：仅补充『官方原图({n_src_imgs}张) + 数据图』之外确有必要且与具体段落高度关联的配图（正文配图总数控制在 {self.min_inline_images}～6 张，优先精而准）。\n"
            )
        prompt += (
            "   - **严禁**：发光芯片、人形机器人、抽象蓝紫赛博科技背景、重复雷同的电脑办公场景、图片内堆砌大段文字、AI伪造测试日志/软件截图/新闻现场。\n"
            "   - 每张图的 `caption` 简明准确说明图意（不与正文小标题重复），`prompt_en` 必须保证不同图片构图和主体有明显差异。\n"
            f"   - 从 [{theme_keys}] 选择最契合本篇气质的 1 个填入 `visual_theme`。\n"
            "5. 输出 JSON 字段：candidate_titles([{title, style}]), best_click_title, angle, visual_theme, opening_hook, "
            "sections([{heading, key_point, image_slot_id}]), takeaway, "
            "reuse_source_images([{slot_id, role, image_id, caption}]), "
            "chart_specs([{slot_id, chart_type, title, subtitle, labels, values, unit, source_name, source_date}]), "
            "visual_prompts([{slot_id, role, caption, prompt_en}])。\n\n"
            f"核验证据包：\n{pack.to_prompt_json()}"
        )
        resp = self.llm.generate_text(
            run_id=run_id,
            stage="editor_plan",
            prompt=prompt,
            tier="editorial",
            response_mime_type="application/json",
            temperature=0.5,
        )
        data = json.loads(_strip_json_fences(resp.text))
        selected, backups, evaluated = self.score_and_select_titles(
            run_id,
            data.get("candidate_titles", []),
            editor_pick=str(data.get("best_click_title") or ""),
        )

        chosen_theme_key = str(data.get("visual_theme", "editorial_warm_studio")).strip()
        theme_prefix = str(
            themes_cfg.get(chosen_theme_key, {}).get("prompt_prefix", "")
        ).strip()
        raw_vps = list(data.get("visual_prompts", []))
        raw_charts = [
            c for c in list(data.get("chart_specs", []))
            if isinstance(c, dict) and c.get("labels") and c.get("values") and len(c["labels"]) == len(c["values"])
        ][:2]

        # 确定性执行「官方原图优先复用、减少/免除 Google API 生图」策略
        avail_imgs = list(pack.source_images)
        avail_by_id = {str(x["image_id"]): x for x in avail_imgs if x.get("image_id")}
        llm_reused = [
            r for r in list(data.get("reuse_source_images") or [])
            if isinstance(r, dict) and str(r.get("image_id") or "") in avail_by_id
        ]
        caption_by_id = {
            str(r["image_id"]): str(r.get("caption") or "").strip()
            for r in llm_reused
            if str(r.get("caption") or "").strip()
        }

        reused_cover: dict[str, str] | None = None
        used_img_ids: set[str] = set()

        # 若主编显式指定某张宽幅官方原图为封面，或可用官方原图 >=2 张且存在宽幅题图，直接用原图做封面（省去封面生图 API）
        for r in llm_reused:
            iid = str(r["image_id"])
            meta_i = avail_by_id[iid]
            if str(r.get("role")) == "cover" and len(avail_imgs) >= 2 and (meta_i["width"] / max(meta_i["height"], 1)) >= 1.35:
                reused_cover = {
                    "slot_id": "cover",
                    "role": "cover",
                    "image_id": iid,
                    "caption": caption_by_id.get(iid) or str(meta_i.get("alt") or selected),
                }
                used_img_ids.add(iid)
                break

        if reused_cover is None and len(avail_imgs) >= 2:
            hero_cands = [
                im for im in avail_imgs
                if (im["width"] / max(im["height"], 1)) >= 1.45
            ]
            hero_cands.sort(key=lambda x: (0 if x.get("is_og_hero") else 1, -(x["width"] * x["height"])))
            if hero_cands:
                hc = hero_cands[0]
                iid = str(hc["image_id"])
                reused_cover = {
                    "slot_id": "cover",
                    "role": "cover",
                    "image_id": iid,
                    "caption": caption_by_id.get(iid) or str(hc.get("alt") or selected),
                }
                used_img_ids.add(iid)

        max_official_inlines = max(1, 8 - len(raw_charts))
        reused_inlines: list[dict[str, str]] = []
        # 尊重主编相关性筛选：若主编已明确挑选了相关官方原图，不再盲目塞入主编未选中的页面残余图片（防串入他文推荐图）
        if llm_reused:
            ordered_ids = [str(r["image_id"]) for r in llm_reused]
        else:
            ordered_ids = [str(im["image_id"]) for im in avail_imgs]
        for iid in ordered_ids:
            if iid in used_img_ids or iid not in avail_by_id:
                continue
            if len(reused_inlines) >= max_official_inlines:
                break
            used_img_ids.add(iid)
            meta_i = avail_by_id[iid]
            cap_zh = (
                caption_by_id.get(iid)
                or str(meta_i.get("alt") or "").strip()
                or f"{meta_i.get('source_name', '官方')}实景配图"
            )
            reused_inlines.append(
                {
                    "slot_id": f"src_{iid}",
                    "role": "inline_official",
                    "image_id": iid,
                    "caption": cap_zh[:90],
                }
            )

        reused_all: list[dict[str, str]] = ([reused_cover] if reused_cover else []) + reused_inlines

        # 仅对官方原图 + 数据图表未能覆盖的槽位保留/补充 Google Nano Banana 生图请求
        covers_ai = [vp for vp in raw_vps if str(vp.get("role", "")) == "cover"]
        inlines_ai = [vp for vp in raw_vps if str(vp.get("role", "")) != "cover"]

        need_ai_cover = reused_cover is None
        cover_ai_list: list[dict[str, Any]] = []
        if need_ai_cover:
            if not covers_ai and inlines_ai:
                first = dict(inlines_ai.pop(0))
                first["role"] = "cover"
                first["slot_id"] = "cover"
                covers_ai = [first]
            elif not covers_ai:
                covers_ai = [{
                    "slot_id": "cover",
                    "role": "cover",
                    "caption": f"封面：{selected}",
                    "prompt_en": f"Editorial magazine cover metaphor for {pack.topic_title}, warm studio lighting, tactile paper and prism accents",
                }]
            c_item = dict(covers_ai[0])
            c_item["role"] = "cover"
            c_item["slot_id"] = "cover"
            cover_ai_list = [c_item]

        existing_non_ai_inlines = len(reused_inlines) + len(raw_charts)
        min_ai_needed = max(0, self.min_inline_images - existing_non_ai_inlines)
        if reused_inlines:
            # 已有官方原图时严控付费生图：仅补足最低配图缺口，原图已够用则 0 次调用 AI 生图
            max_ai_allowed = min_ai_needed
        else:
            max_ai_allowed = max(min_ai_needed, min(6, self.max_inline_images - existing_non_ai_inlines))

        inlines_ai = inlines_ai[:max_ai_allowed]
        while len(inlines_ai) < min_ai_needed:
            idx_fill = len(inlines_ai) + 1
            sec_hint = ""
            raw_secs = list(data.get("sections", []))
            if raw_secs:
                sec_obj = raw_secs[(idx_fill - 1) % len(raw_secs)]
                sec_hint = str(sec_obj.get("heading") or sec_obj.get("key_point") or "").strip()
            inlines_ai.append({
                "slot_id": f"img_extra_{idx_fill}",
                "role": "inline_ai",
                "caption": sec_hint or f"{strategy.label}关键细节图解",
                "prompt_en": (
                    f"Distinct tech journalism editorial illustration #{idx_fill} for {strategy.content_type} "
                    f"about {pack.topic_title}, illustrating {sec_hint or strategy.label}, "
                    "clean architectural geometry and natural daylight, zero text, no glowing chips, no humanoid robots"
                ),
            })

        normalized_vps: list[dict[str, str]] = []
        for idx_v, vp in enumerate(cover_ai_list + inlines_ai):
            is_cov = str(vp.get("role")) == "cover"
            role = "cover" if is_cov else "inline_ai"
            sid = "cover" if is_cov else str(vp.get("slot_id") or f"img_{idx_v + 1}")
            p_en = str(vp.get("prompt_en") or vp.get("prompt") or "").strip()
            if theme_prefix and theme_prefix[:24].lower() not in p_en.lower():
                p_en = f"{theme_prefix} Scene: {p_en}"
            normalized_vps.append({
                "slot_id": sid,
                "role": role,
                "caption": str(vp.get("caption") or "").strip(),
                "prompt_en": p_en,
            })

        return EditorialBrief(
            selected_title=selected,
            backup_titles=backups,
            all_candidates=evaluated,
            angle=str(data.get("angle", "")),
            opening_hook=str(data.get("opening_hook", "")),
            sections=list(data.get("sections", [])),
            takeaway=str(data.get("takeaway", "")),
            chart_specs=raw_charts,
            visual_prompts=normalized_vps,
            reused_source_images=reused_all,
            is_special_topic=is_special,
            target_min_chars=self.normal_min_chars,
            target_max_chars=max_chars,
            metadata={
                "spec_version": "3.0",
                "briefing_mode": briefing_mode,
                "content_type": "daily_briefing" if briefing_mode else strategy.content_type,
                "content_type_label": "每日AI热点简报" if briefing_mode else strategy.label,
                "content_strategy_focus": strategy.focus,
                "structure_hint": strategy.structure_hint,
                "ending_hint": strategy.ending_hint,
                "reference_links": ref_links,
                "visual_theme": chosen_theme_key,
                "reused_official_images_count": len(reused_all),
                "ai_generated_images_planned": len(normalized_vps),
            },
        )
