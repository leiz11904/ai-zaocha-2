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

        prompt = (
            "你是《热乎的AI早茶 2.0》爆款主编，请基于以下经过核查的官方一手证据包输出 JSON 策划方案。\n"
            "【核心传播与风格要求】：\n"
            "1. 一次性生成 10 个中文候选标题（覆盖反常识洞察、利益效率直击、数据对比、场景痛点、行业变局 5 类风格）：\n"
            "   - 必须具备反差感、信息差与明确读者利益，口语化、有钩子，严禁晦涩术语堆砌（绝不写成产品说明书或更新日志）。\n"
            "   - 每条标题语义完整、16~25 字（硬上限 <=26 字），严禁标题党与极限词。\n"
            "2. 开头钩子 <=75 字，说人话、直接抛反差或读者切身利益，禁止背景铺垫。\n"
            "3. 规划 3~4 个短而有力的小标题（每条 <=12 字），共对应 6~8 个自然段，采用“一段文字配一张相关插图”的图文交替节奏。\n"
            "4. 精品科技杂志视觉策略：\n"
            f"   - 从 [{theme_keys}] 中选定 1 个最契合本文气质的独立视觉主题填写入 visual_theme。\n"
            "   - visual_prompts 数组必须包含：1 张封面图（slot_id='cover', role='cover'）+ 6 张与各段落内容紧密呼应的正文创意场景/隐喻插图（slot_id='img_1'..'img_6', role='inline_ai'）。\n"
            "   - prompt_en 必须是富有故事感、光影与材质细节的英文科技杂志插画描述，**严禁伪造软件 UI 界面截图，严禁要求在画面内渲染长串文字**！\n"
            "   - chart_specs：仅当证据包中存在真实可横向对比的量化数字（如不同订阅档位月度赠金金额对比）时，输出 1 个 chart_specs（slot_id='chart_1'）；若无真实对比数字，chart_specs 必须为空数组 []，严禁编造数据！\n"
            "5. 输出 JSON 字段：candidate_titles([{title, style}]), angle, visual_theme, opening_hook, "
            "sections([{heading, key_point, image_slot_id}]), takeaway, "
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

        # 归一化视觉主题与封面/正文配图数量，确保符合 1 封面 + 6~9 正文图硬标准
        chosen_theme_key = str(data.get("visual_theme", "editorial_warm_studio")).strip()
        theme_prefix = str(
            themes_cfg.get(chosen_theme_key, {}).get("prompt_prefix", "")
        ).strip()
        raw_vps = list(data.get("visual_prompts", []))
        raw_charts = [
            c for c in list(data.get("chart_specs", []))
            if isinstance(c, dict) and c.get("labels") and c.get("values") and len(c["labels"]) == len(c["values"])
        ][:2]

        covers = [vp for vp in raw_vps if str(vp.get("role", "")) == "cover"]
        inlines = [vp for vp in raw_vps if str(vp.get("role", "")) != "cover"]
        if not covers and inlines:
            first = dict(inlines.pop(0))
            first["role"] = "cover"
            first["slot_id"] = "cover"
            covers = [first]
        elif not covers:
            covers = [{
                "slot_id": "cover",
                "role": "cover",
                "caption": f"封面：{selected}",
                "prompt_en": f"Editorial magazine cover metaphor for {pack.topic_title}, warm studio lighting, tactile paper and prism accents",
            }]
        cover_item = dict(covers[0])
        cover_item["role"] = "cover"
        cover_item["slot_id"] = "cover"

        # 控制 inline_ai + charts 总数严格落在 [6, 8]
        min_ai_needed = max(0, 6 - len(raw_charts))
        max_ai_allowed = max(1, 8 - len(raw_charts))
        inlines = inlines[:max_ai_allowed]
        while len(inlines) < min_ai_needed:
            idx_fill = len(inlines) + 1
            inlines.append({
                "slot_id": f"img_extra_{idx_fill}",
                "role": "inline_ai",
                "caption": "AI生成示意：开发者工作流与工具协同场景",
                "prompt_en": f"Editorial magazine scene illustration #{idx_fill} depicting modern developer workflow for {pack.topic_title}, warm studio light, zero text",
            })

        normalized_vps: list[dict[str, str]] = []
        for idx_v, vp in enumerate([cover_item] + inlines):
            role = "cover" if idx_v == 0 else "inline_ai"
            sid = "cover" if idx_v == 0 else str(vp.get("slot_id") or f"img_{idx_v}")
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
            is_special_topic=is_special,
            target_min_chars=self.normal_min_chars,
            target_max_chars=max_chars,
            metadata={"visual_theme": chosen_theme_key},
        )
