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

    BORING_PR_TITLE_RE = re.compile(
        r"(大升级|重磅升级|正式发布|重磅发布|正式上线|重磅上线|全新发布|推出新旗舰|迎来更新|版本更新|一文看懂|深度解析)"
    )
    BORING_PR_COLON_RE = re.compile(
        r"^[A-Za-z0-9\u4e00-\u9fff\s\-\.]{1,14}(?:大升级|升级了|正式发布|重磅发布|正式上线|发布|上线|更新)[：:]"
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
                reject_reason = "命中新闻通稿式平庸标题开头（如‘XX大升级：’），缺乏点击欲望"

            score = 55.0
            if not reject_reason:
                utf8_bytes = len(title.encode("utf-8"))
                if utf8_bytes <= 63:
                    # 微信草稿箱 API 标题上限为 64 UTF-8 字节（约 21 个纯汉字），<=63 字节可确保微信后台零截断！
                    score += 12.0
                if 15 <= clen <= self.target_max_len:
                    score += 15.0
                elif 12 <= clen <= self.hard_max_len:
                    score += 8.0
                # 1. 具体对比数字/倍数/金钱时间量级 (+10)
                if re.search(
                    r"(\d+(?:\.\d+)?[%xX倍万亿小时分钟秒天美元元刀款]|十分之一|四分之一|三分之一|一半|翻三倍|翻倍|八成|九成)",
                    title,
                ):
                    score += 10.0
                # 2. 切身痛点解脱与直接好处动词 (+12)
                if any(
                    k in title
                    for k in (
                        "不用再", "再也不用", "不用", "终于", "省下", "省掉", "省了",
                        "不加钱", "免加钱", "一分钱", "硬啃", "熬夜", "返工", "加班",
                        "歇了", "坐不住", "开窍", "摸透", "白忙", "少花",
                    )
                ):
                    score += 12.0
                # 3. 真实职场/生活高频场景与看客代入感 (+10)
                if any(
                    k in title
                    for k in (
                        "你", "打工人", "上班", "开会", "会议", "录音", "老板", "客户",
                        "方案", "PPT", "网页", "合同", "纪要", "会员", "账单", "钱包",
                    )
                ):
                    score += 10.0
                # 4. 好奇心缺口、反差转折与追问感 (+9) —— 注意不再给平庸冒号“：”加分！
                if any(
                    p in title
                    for p in ("？", "为什么", "凭什么", "到底", "居然", "竟然", "却", "只花", "只要", "比", "差在哪")
                ):
                    score += 9.0
                # 5. 公关播报词重罚 (-24)
                if self.BORING_PR_TITLE_RE.search(title):
                    score -= 24.0
                if title.count("！") > 1 or title.count("!") > 1:
                    score -= 12.0
                if style in TITLE_STYLES:
                    score += 3.0
                if pick_clean and title == pick_clean and not self.BORING_PR_TITLE_RE.search(title):
                    score += 10.0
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
            "你是千万级爆款微信公众号《热乎的AI早茶》真人主编。我们的读者是**完全不写代码的普通上班族、老板和大众看客**。\n"
            "请基于核验证据包输出 JSON 策划方案。策划只有两条最高标准：\n"
            "① **标题让人滑过微信列表时一眼心动、忍不住立刻点进去看**；\n"
            "② **正文每一段都围绕『这件事对看客到底有什么实在好处』，放进真实工作与生活场景里，用前后强烈对比讲透彻！**\n\n"
            "【爆款策划五大铁律】：\n"
            "1. 10 个高点击欲标题（candidate_titles，严禁公关通稿腔，同时严守国内合规不造假、不用‘震惊/史上最强’等低俗词）：\n"
            "   - **绝对禁止写平庸通稿标题**！严禁写“XX大升级：…”“XX正式发布：…”“OpenAI推出…”“能听懂微弱声音”这种跟读者无关的功能播报！\n"
            "   - 每个标题必须自带**【看客痛点场景或真金白银好处】+【强烈反差或悬念钩子】**，让人一看就觉得“这跟我的工作/钱包有关，不点进去亏了”！\n"
            "   - **极其重要的字数死红线**：微信公众号草稿接口标题硬上限是 **64 UTF-8 字节（即最多 20~21 个汉字）**，超出会被微信截断尾字！每个候选标题必须精炼有力，严格控制在 **15~20 个汉字以内**！\n"
            "   - 高点击欲好标题范式参考（均 <=20 汉字）：\n"
            "     * 痛点解脱型：《1小时长会不用硬啃，AI连谁在敷衍都能听出》\n"
            "     * 省钱算账型：《不加一分钱额度翻3倍，打工人省下大半天活》\n"
            "     * 悬念切身型：《你手机里的录音转写软件，今天起可以歇了？》\n"
            "     * 实力反差型：《只花十分之一的钱办大事，最贵AI坐不住了》\n"
            "   - 付费会员权益严禁写成“白嫖/免费用/白用”（用“不加一分钱/免加钱/自带额度”）；并在 `best_click_title` 字段选出最让人忍不住点开的那 1 个标题。\n"
            "2. 彻底抛弃实验室冷门演示，全部落进**日常生活与工作真实场景**：\n"
            "   - 如果官方原文举的是“算网球飞行轨迹”或冷门跑分表，**不准拿来当主菜讲**！必须转化成看客每天亲身经历的场景（比如：开完1小时啰嗦长会整理纪要、回看培训/网课录像、核对客户发来的语音和录屏、赶时间改汇报方案或做展示网页、盘算每月会员费值不值）。\n"
            "3. 规划 **2~3 个『好处直击』小标题**（每条 6~12 字）：\n"
            "   - 小标题必须一眼写出**看客能拿到什么好处**（例如：“1小时会议录屏丢给它，不用再扒录音”“做方案网页少返工，花销只有对手十分之一”“老会员一分钱不加，可用次数直接翻三倍”），严禁写抽象功能名！\n"
            "   - 每个小节的 `key_point` 必须明确写出：**【工作/生活具体场景】+【以前怎么折腾受罪 vs 现在怎么省事省钱的对比】**。\n"
            "4. 开头钩子（opening_hook <=72字）：第一句直接扎进看客每天上班或生活里最烦的一个真实画面，第二句亮出今天的新变化帮你省掉了什么麻烦。\n"
            "5. 配图复用优先原则（有原图绝不浪费 API 生图，需补图时每张必须有独立生活/职场画面！）：\n"
            f"   - 当前证据包 `available_official_images` 中已提取到 {n_src_imgs} 张官方高清原图；只要与内容匹配，必须优先在 `reuse_source_images` 中选用。\n"
            "   - `chart_specs`：仅当证据包中有 2 个以上可直接对比的具体数字时输出 1 个（slot_id='chart_1'，全用大白话中文标签），否则输出 `[]`。\n"
            + (
                "   - `visual_prompts`：当前官方原图已足够覆盖 1 封面 + 6 正文图，请输出空数组 `[]`！\n"
                if n_src_imgs >= 7
                else (
                    f"   - `visual_prompts`：为填补『官方原图({n_src_imgs}张) + 数据图』不足 1 封面 + 6 正文图的缺口，"
                    "请输出 **1 个 role='cover' 封面 + 6 个各不相同的 role='inline_ai' 正文场景插图**（程序会自动扣除已复用的官方原图与数据图，只对剩余缺口调用生图 API）。"
                    "每张图的 `caption` 图注必须是一句鲜活的大白话工作/生活对比说明（严禁写‘日常办公示意’这类空洞套话），`prompt_en` 必须描绘具体、温暖、各不重复的真实职场/生活人物场景（零文字、不伪造软件UI）。\n"
                )
            )
            + f"   - 从 [{theme_keys}] 选 1 个视觉主题填入 visual_theme。\n"
            "6. 输出 JSON 字段：candidate_titles([{title, style}]), best_click_title, angle, visual_theme, opening_hook, "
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
            temperature=0.55,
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
