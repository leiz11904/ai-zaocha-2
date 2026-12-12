"""模块5：标题竞争（10选1）及主编策划模块。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.fact_checker import EvidencePack
from zaocha2.llm_client import GeminiClient
from zaocha2.topic_engine import TopicCluster

TITLE_STYLES = ["反常识洞察", "利益效率直击", "数据对比", "场景痛点", "行业变局"]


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
    target_min_chars: int = 500
    target_max_chars: int = 800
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
    """主编策划与 10 选 1 标题竞争器（程序化硬过滤 + 风格多维打分，不盲信 AI 自评）。"""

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
        self.special_min_score = float(ed.get("special_topic_min_score", 90.0))
        self.normal_min_chars = int(ed.get("normal_min_chars", 500))
        self.normal_max_chars = int(ed.get("normal_max_chars", 800))
        self.special_max_chars = int(ed.get("special_max_chars", 1200))

    def score_and_select_titles(
        self,
        run_id: str,
        raw_candidates: list[Any],
    ) -> tuple[str, list[str], list[TitleCandidate]]:
        evaluated: list[TitleCandidate] = []
        seen: set[str] = set()
        compliant_backup_pool: list[TitleCandidate] = []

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

            score = 60.0
            if not reject_reason:
                if 13 <= clen <= self.target_max_len:
                    score += 16.0
                elif clen <= self.hard_max_len:
                    score += 8.0
                if re.search(r"\d+(?:\.\d+)?[%xX倍万亿KMB美元元刀款]?", title):
                    score += 10.0
                if any(p in title for p in ("：", "？", "，", "比", "降", "省", "别", "真相", "白名单", "差在哪")):
                    score += 8.0
                if title.count("！") > 1 or title.count("!") > 1:
                    score -= 12.0
                if style in TITLE_STYLES:
                    score += 4.0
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
            # 只要国内合规与反标题党通过，且长度在微信 64 字限制内，加入安全兜底池以防全因 1~2 字超长崩溃
            if comp.passed and 8 <= len(title) <= 60:
                compliant_backup_pool.append(cand)

        valid = sorted(
            [c for c in evaluated if c.passed_compliance],
            key=lambda x: x.score,
            reverse=True,
        )
        if not valid and compliant_backup_pool:
            compliant_backup_pool.sort(key=lambda x: x.char_len)
            best_fallback = compliant_backup_pool[0]
            best_fallback.passed_compliance = True
            best_fallback.score = 65.0
            valid = compliant_backup_pool[:3]

        if not valid:
            raise RuntimeError("10个候选标题全部未通过国内合规或反标题党校验，无法成稿")

        selected = valid[0].title
        backups = [c.title for c in valid[1:3]]
        return selected, backups, evaluated

    def plan(
        self,
        run_id: str,
        cluster: TopicCluster,
        pack: EvidencePack,
    ) -> EditorialBrief:
        is_special = cluster.score_total >= self.special_min_score and len(pack.verified_metrics) >= 4
        max_chars = self.special_max_chars if is_special else self.normal_max_chars

        themes_cfg = self.config.editorial_style.get("visual_brand", {}).get("article_visual_themes", {})
        theme_keys = ", ".join(themes_cfg.keys()) or "editorial_warm_studio"

        n_src_imgs = len(pack.source_images)
        prompt = (
            "你是《热乎的AI早茶》真人主编。我们的读者是**完全不懂代码、没听过计算机术语的普通上班族、小老板和大众读者**（不是程序员！）。\n"
            "请基于核验证据包输出 JSON 策划方案。策划的唯一标准：**发给不写代码的家人或朋友看，3秒能看懂标题，1分钟能像听故事一样读完**。\n"
            "【大众可读性与去 AI 味铁律】：\n"
            "1. 生成 10 个大白话中文候选标题（覆盖反常识洞察、利益效率直击、数据对比、场景痛点、行业变局 5 类风格）：\n"
            "   - **严禁出现冷门软件名、版本号或专业术语**（只有 OpenAI/ChatGPT/DeepSeek/谷歌/苹果/Claude/千问/豆包/Kimi 这类大众熟知的名字可进标题；严禁在标题写 SDK/CLI/显存/Token/MoE/v0.40 等词）。\n"
            "   - 像朋友在微信里分享大新闻一样直白有反差，付费权益严禁写成“白嫖/免费用/白用”（用“免加钱用/自带额度”），视觉长度 15~25 字（硬上限 <=26 字）。\n"
            "2. 只抓一件事讲透，砍掉 90% 技术边角料：\n"
            "   - **严禁做成更新日志摘要或功能说明书**！把原文里只有程序员才懂的底层补丁（如 SDK、CUDA、命令行参数、英文跑分榜单原名）在策划阶段彻底丢弃！\n"
            "   - 只聚焦普通人最关心的 1 个核心变化（它能帮人干什么活？能省多少钱或多少时间？有什么硬门槛？）。\n"
            "3. 开头钩子 <=70 字：用日常生活或工作里的真实烦恼/账本反差切入，严禁写“XX发布了XX版本，一方面…另一方面…”。\n"
            "4. 只规划 **2~3 个**大白话小标题（每条 5~11 字，不要写 4 个小节！）：\n"
            "   - 严禁四字成语对偶或公关口号；要像朋友聊天时的追问或大实话（例如：“花四分之一的钱办同样的事”“它到底比以前聪明在哪”“普通人现在能直接用吗”）。\n"
            "5. 配图复用优先原则（有原图绝不浪费 API 生图！）：\n"
            f"   - 当前证据包 `available_official_images` 中已提取到 {n_src_imgs} 张官方高清原图。\n"
            "   - **只要 `available_official_images` 中有与内容匹配的官方原图，必须优先在 `reuse_source_images` 中直接选用（注明 image_id、role='inline_official' 或 'cover'，以及大白话中文图注 caption）**！\n"
            "   - `chart_specs`：仅当证据包存在普通人一眼能懂的真实对比数字（如价格对比、得分对比）时输出 1 个（slot_id='chart_1'，图表标题和标签必须全用大白话中文），否则输出 `[]`。\n"
            "   - `visual_prompts`（调用 Google API 生图）：**仅用于填补『官方原图 + 数据图』不足 1 封面 + 6 正文图的缺口**！若原图已够用则输出 `[]`！补充插画的 `caption` 图注也必须是大白话生活/办公场景说明，严禁写“核心工作流与技术机制拆解”这种术语图注；`prompt_en` 为温暖真实的现代办公/生活杂志摄影或插画感场景，零文字、不伪造软件 UI。\n"
            f"   - 从 [{theme_keys}] 选 1 个视觉主题填入 visual_theme。\n"
            "6. 输出 JSON 字段：candidate_titles([{title, style}]), angle, visual_theme, opening_hook, "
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
            run_id, data.get("candidate_titles", [])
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
        # 先按主编挑选顺序纳入官方正文原图，再自动补齐其余可用官方原图，绝不放着现成原图不用去调付费 API
        ordered_ids = [str(r["image_id"]) for r in llm_reused] + [str(im["image_id"]) for im in avail_imgs]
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
        min_ai_needed = max(0, 6 - existing_non_ai_inlines)
        if reused_inlines:
            # 只要已有官方原图，严格只补齐到 6 张正文图的差额，绝不多调一次付费生图 API
            max_ai_allowed = min_ai_needed
        else:
            max_ai_allowed = max(0, 8 - existing_non_ai_inlines)

        inlines_ai = inlines_ai[:max_ai_allowed]
        while len(inlines_ai) < min_ai_needed:
            idx_fill = len(inlines_ai) + 1
            inlines_ai.append({
                "slot_id": f"img_extra_{idx_fill}",
                "role": "inline_ai",
                "caption": "日常办公与使用场景示意",
                "prompt_en": f"Warm editorial photography style scene #{idx_fill} showing everyday office worker using modern AI assistant, natural daylight, zero text",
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
                "caption": str(vp.get("caption") or "AI生成概念插图").strip(),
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
                "visual_theme": chosen_theme_key,
                "reused_official_images_count": len(reused_all),
                "ai_generated_images_planned": len(normalized_vps),
            },
        )
