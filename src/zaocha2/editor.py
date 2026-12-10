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
    return len(title.strip())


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
        self.hard_max_len = int(ed.get("title_hard_max_chars", 28))
        self.special_min_score = float(ed.get("special_topic_min_score", 90.0))
        self.normal_min_chars = int(ed.get("normal_min_chars", 500))
        self.normal_max_chars = int(ed.get("normal_max_chars", 800))
        self.special_max_chars = int(ed.get("special_max_chars", 1200))

    def score_and_select_titles(
        self,
        run_id: str,
        raw_candidates: list[dict[str, str]],
    ) -> tuple[str, list[str], list[TitleCandidate]]:
        evaluated: list[TitleCandidate] = []
        seen: set[str] = set()

        for item in raw_candidates:
            title = str(item.get("title", "")).strip()
            style = str(item.get("style", "综合")).strip()
            if not title or title in seen:
                continue
            seen.add(title)
            clen = _visible_title_len(title)
            comp = self.compliance.check_text(run_id, "title", title)

            reject_reason = ""
            if not comp.passed:
                reject_reason = comp.summary()
            elif clen > self.hard_max_len:
                reject_reason = f"标题长度 {clen} 超过硬上限 {self.hard_max_len}"
            elif clen < 8:
                reject_reason = f"标题过短({clen}字)，信息量不足"

            # 确定性启发式打分（克制、信息密度、数据/对比感、适中长度）
            score = 60.0
            if not reject_reason:
                if 14 <= clen <= self.target_max_len:
                    score += 16.0
                elif clen <= self.hard_max_len:
                    score += 8.0
                if re.search(r"\d+(?:\.\d+)?[%xX倍万亿KMB美元元]?", title):
                    score += 10.0  # 含具体量化事实加分
                if any(p in title for p in ("：", "？", "，", "比", "降", "省", "别再", "真相", "换")):
                    score += 8.0   # 具备对比或观点张力
                if title.count("！") > 1 or title.count("!") > 1:
                    score -= 12.0  # 惩罚情绪化感叹号堆砌
                if style in TITLE_STYLES:
                    score += 4.0
            else:
                score = 0.0

            evaluated.append(
                TitleCandidate(
                    title=title,
                    style=style,
                    char_len=clen,
                    score=round(score, 2),
                    passed_compliance=(reject_reason == ""),
                    reject_reason=reject_reason,
                )
            )

        valid = sorted(
            [c for c in evaluated if c.passed_compliance],
            key=lambda x: x.score,
            reverse=True,
        )
        if not valid:
            raise RuntimeError("10个候选标题全部未通过合规或长度校验，无法成稿")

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

        prompt = (
            "你是《热乎的AI早茶 2.0》爆款主编，请基于以下经过核查的官方一手证据包输出 JSON 策划方案。\n"
            "【核心传播与风格要求】：\n"
            "1. 一次性生成 10 个中文候选标题（覆盖反常识洞察、利益效率直击、数据对比、场景痛点、行业变局 5 类风格）：\n"
            "   - 必须具备反差感、信息差与明确读者利益，严禁晦涩术语堆砌（不要写成像产品说明书或更新日志）。\n"
            "   - 每条标题语义完整、<=26 字，严禁标题党与极限词。\n"
            "2. 开头钩子 <=80 字，说人话、直接抛反差或读者痛点，禁止背景铺垫。\n"
            "3. 规划 3~4 个短而有力的小标题（每条 <=14 字），正文总共分配 6~8 张插图槽位，严格采用“图文交替”节奏（每小节内穿插 1~2 张图，绝不连续堆砌多张图）。\n"
            "4. 视觉策略（像精品科技杂志，不像技术测试报告）：\n"
            "   - 封面 1 张（role='cover'）+ 5~7 张正文创意场景插图（role='inline_ai'），每篇使用独立统一的杂志插画风格。\n"
            "   - 严禁让图像模型伪造软件 UI 界面或文字密集的截图！\n"
            "   - 仅当证据包中存在真实、可横向对比的量化数字时才输出 1~2 个 chart_specs；若无真实对比数字，chart_specs 必须为空数组 []，严禁编造数据图！\n"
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

        return EditorialBrief(
            selected_title=selected,
            backup_titles=backups,
            all_candidates=evaluated,
            angle=str(data.get("angle", "")),
            opening_hook=str(data.get("opening_hook", "")),
            sections=list(data.get("sections", [])),
            takeaway=str(data.get("takeaway", "")),
            chart_specs=list(data.get("chart_specs", [])),
            visual_prompts=list(data.get("visual_prompts", [])),
            is_special_topic=is_special,
            target_min_chars=self.normal_min_chars,
            target_max_chars=max_chars,
        )
