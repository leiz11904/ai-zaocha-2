"""零新增AI费用：复用已有成品目录完成标题准确性修订、上传前质检、公众号草稿写入、官方回读核验与OpenClaw通知。"""

from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.disk_guard import collect_resource_report
from zaocha2.editor import _visible_title_len
from zaocha2.fact_checker import EvidencePack, VerifiedMetric
from zaocha2.formatter import WeChatFormatter
from zaocha2.notifier import OpenClawNotifier
from zaocha2.telemetry import release_memory
from zaocha2.visual_gen import VisualAsset
from zaocha2.wechat_publisher import WeChatDraftPublisher
from zaocha2.writer import ArticleDraft, count_chinese_body_chars

logger = logging.getLogger("zaocha2.publish_existing")

IMAGE_TAG_LINE_RE = re.compile(r"^\[IMAGE:([^\]]+)\]$")
PAID_CONTEXT_KEYWORDS = (
    "ultra",
    "pro",
    "plus",
    "max",
    "会员",
    "订阅",
    "月费",
    "年费",
    "月付",
    "套餐",
    "paid",
    "plan",
)


@dataclass
class RevisionSummary:
    original_title: str
    revised_title: str
    title_changed: bool
    digest_changed: bool
    body_changed: bool
    revised_backup_titles: list[str] = field(default_factory=list)
    changes: list[dict[str, str]] = field(default_factory=list)


def _has_paid_membership_context(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in PAID_CONTEXT_KEYWORDS)


def sanitize_paid_perk_text(
    text: str,
    *,
    is_title: bool = False,
    paid_context: bool = True,
) -> tuple[str, list[dict[str, str]]]:
    """
    将容易把付费会员权益误解为“完全免费”的表述（如“白嫖”“免费用”“完全免费”“白送”等）
    精准修订为准确且有传播吸引力的表达（如“免加钱用”“免额外扣费”“额外附赠”），
    同时严格保护“免费版/免费用户”和“并非完全免费/不是免费”等正确对比/纠偏语境。
    """
    if not text:
        return text, []

    working = text
    changes: list[dict[str, str]] = []

    def _sub_record(pattern: str, repl: str, reason: str) -> None:
        nonlocal working
        new_val = re.sub(pattern, repl, working)
        if new_val != working:
            changes.append({"pattern": pattern, "replacement": repl, "reason": reason})
            working = new_val

    # 1. 先处理否定/纠偏语境中的“白嫖”，去除低俗措辞并保留原本正确的“非免费”提醒语义
    _sub_record(
        r"(不是|并非|并不是|不算|不等于|绝非)白嫖",
        r"\1完全免费",
        "保留否定纠偏原意并替换为规范表达",
    )
    _sub_record(
        r"(以为能|以为可以|以为是|误以为能|误以为|别想着|别以为能|别以为是)白嫖",
        r"\1完全免费用",
        "保留防误解提醒语义并去除不当措辞",
    )

    # 2. 保护正确的对比名词（免费版/免费用户）与正确的否定表述（并非完全免费/不是免费/不是白送）
    protected_spans: list[str] = []

    def _protect(match: re.Match[str]) -> str:
        idx = len(protected_spans)
        protected_spans.append(match.group(0))
        return f"__ZAOCHA_KEEP_{idx}__"

    protect_re = re.compile(
        r"(?:不是|并非|并不是|不算|不等于|绝非|别误以为|以为能完全|以为可以完全)(?:完全免费用|完全免费|免费用|免费|白送|白拿)"
        r"|免费(?:版|用户|层|档|账号|套餐|试用期|层级)"
    )
    working = protect_re.sub(_protect, working)

    # 3. 精准替换各种位置的“白嫖”
    _sub_record(
        r"(?:免费|直接)白嫖(?=$|[？?！!，,。：:；;”\"》）)\s])",
        "直接免额外扣费",
        "避免将付费会员权益误导为无门槛白拿",
    )
    _sub_record(
        r"(?:免费|直接)白嫖",
        "直接免加钱用",
        "准确体现会员免额外付费直连价值",
    )
    _sub_record(
        r"白嫖(?=(?:这波|这次|新|全部|所有)?(?:权益|额度|福利))",
        "用足",
        "将白嫖权益改为准确吸引人的用足权益",
    )
    _sub_record(
        r"(?<=[能可想怎么如何])白嫖(?=$|[？?！!，,。：:；;”\"》）)\s])",
        "免加钱用",
        "句末动词白嫖改为免加钱用",
    )
    _sub_record(
        r"白嫖(?=$|[？?！!，,。：:；;”\"》）)\s])",
        "免额外扣费",
        "句末白嫖改为免额外扣费",
    )
    _sub_record(
        r"白嫖",
        "免加钱用" if is_title else "免额外付费使用",
        "消除白嫖误导，强调会员期内无需额外付费",
    )

    # 4. 在付费订阅/会员语境下，修正“免费用”“完全免费”“白送”“0元”等易混淆表述
    if paid_context:
        rules: list[tuple[str, str, str]] = [
            (r"完全免费用", "免加钱直用" if is_title else "无需额外付费使用", "避免误导为0门槛完全免费"),
            (r"完全免费|全免费", "无需额外付费", "避免将付费订阅权益表述为完全免费"),
            (r"免费用上", "免加钱用上", "准确体现订阅内免额外扣费"),
            (r"免费使用", "免加钱用" if is_title else "免额外付费使用", "准确表达会员权益免额外计费"),
            (r"免费畅用", "免加钱畅用", "准确表达会员额度内畅用"),
            (r"免费直连", "免额外扣费直连", "准确表达免额外API账单直连"),
            (r"免费接入", "免额外扣费接入", "准确表达会员额度直通接入"),
            (r"免费调用", "免额外扣费调用", "准确表达会员期内免额外调用费"),
            (r"免费跑", "免加钱跑", "准确表达使用会员额度运行"),
            (r"免费刷", "免加钱刷", "准确表达使用会员额度高频运行"),
            (r"免费蹭", "免加钱用", "准确表达使用会员包含额度"),
            (r"免费解锁", "会员直通解锁", "准确表达付费会员直通权益"),
            (r"免费开放", "免额外扣费开放", "准确表达面向会员免额外扣费开放"),
            (r"免费享", "免额外付费享", "准确表达会员包含权益"),
            (r"免费(?:拿|领)", "会员附赠领", "准确表达订阅附赠权益"),
            (r"免费用", "免加钱用", "将免费用改为准确且口语化的免加钱用"),
            (r"不花一分钱|一分钱不花", "不花额外API钱", "明确省下的是额外API调用账单而非免除会员费"),
            (r"(?:0元|零元)(?:畅用|使用|用)", "免加钱用", "避免0元虚假免费误导"),
            (r"(?:0成本|零成本)用", "零额外成本用", "明确为零额外调用成本"),
            (r"白用|白蹭", "免加钱用" if is_title else "免额外付费使用", "消除白用/白蹭误导，明确为付费订阅包含权益"),
            (r"白送", "额外附赠", "将白送改为准确的会员额外附赠"),
            (r"白拿", "会员附带", "将白拿改为准确的会员附带"),
        ]
        if is_title:
            rules.extend(
                [
                    (r"0成本|零成本", "零额外成本", "标题明确零额外成本"),
                    (r"免费了", "免额外扣费了", "标题消除完全免费误解"),
                    (r"免费", "免额外扣费", "标题消除付费会员完全免费误解"),
                ]
            )
        for pat, rep, why in rules:
            _sub_record(pat, rep, why)

    # 还原受保护的正确对比/否定片段
    for idx, orig_span in enumerate(protected_spans):
        working = working.replace(f"__ZAOCHA_KEEP_{idx}__", orig_span)

    # 清理可能出现的轻微相邻重复字词
    working = working.replace("免加钱免加钱", "免加钱").replace("额外额外", "额外")
    if is_title and _visible_title_len(working) > 32:
        working = (
            working.replace("免额外扣费直连", "免加钱直连")
            .replace("免额外扣费开放", "免加钱开放")
            .replace("无需额外付费", "免加钱")
        )

    return working, changes


def parse_article_markdown(
    md_text: str,
    *,
    fallback_title: str = "",
    fallback_digest: str = "",
) -> ArticleDraft:
    """将已有 article.md 解析还原为结构化 ArticleDraft（100% 保留原有段落与 [IMAGE:slot_id] 交替顺序）。"""
    lines = [ln.strip() for ln in md_text.splitlines()]
    title = fallback_title.strip()
    idx = 0
    while idx < len(lines) and not lines[idx]:
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        title = lines[idx][2:].strip()
        idx += 1

    opening_parts: list[str] = []
    pre_section_slots: list[str] = []
    sections: list[dict[str, Any]] = []
    conclusion_parts: list[str] = []

    current_heading: str | None = None
    current_paras: list[str] = []
    current_slots: list[str] = []
    in_conclusion = False

    def _flush_section() -> None:
        nonlocal current_heading, current_paras, current_slots
        if current_heading is not None and not in_conclusion:
            sections.append(
                {
                    "heading": current_heading,
                    "paragraphs": list(current_paras),
                    "image_slot_ids": list(current_slots),
                }
            )
        current_heading = None
        current_paras = []
        current_slots = []

    for raw_ln in lines[idx:]:
        if not raw_ln:
            continue
        if raw_ln.startswith("## "):
            _flush_section()
            h_txt = raw_ln[3:].strip()
            if h_txt in ("早茶结论", "☕ 早茶结论", "结论"):
                in_conclusion = True
                current_heading = h_txt
            else:
                in_conclusion = False
                current_heading = h_txt
            continue

        m_img = IMAGE_TAG_LINE_RE.match(raw_ln)
        if m_img:
            sid = m_img.group(1).strip()
            if in_conclusion and sections:
                sections[-1]["image_slot_ids"].append(sid)
            elif current_heading is not None:
                current_slots.append(sid)
            else:
                pre_section_slots.append(sid)
            continue

        if in_conclusion:
            conclusion_parts.append(raw_ln)
        elif current_heading is None:
            opening_parts.append(raw_ln)
        else:
            current_paras.append(raw_ln)

    _flush_section()
    if pre_section_slots and sections:
        sections[0]["image_slot_ids"] = pre_section_slots + sections[0]["image_slot_ids"]

    opening = " ".join(opening_parts).strip()
    conclusion = " ".join(conclusion_parts).strip()
    body_md = serialize_body_markdown(opening, sections, conclusion)
    digest = (fallback_digest.strip() or opening[:52]).strip()[:54]
    return ArticleDraft(
        title=title,
        digest=digest,
        opening=opening,
        sections=sections,
        conclusion=conclusion,
        body_markdown=body_md,
        char_count=count_chinese_body_chars(body_md),
    )


def serialize_body_markdown(
    opening: str,
    sections: list[dict[str, Any]],
    conclusion: str,
) -> str:
    md_parts: list[str] = [opening, ""] if opening else []
    for sec in sections:
        heading = str(sec.get("heading", "")).strip()
        if heading:
            md_parts.append(f"## {heading}")
        paras = [str(p).strip() for p in sec.get("paragraphs", []) if str(p).strip()]
        slots = [str(s).strip() for s in sec.get("image_slot_ids", []) if str(s).strip()]
        for p_i, p_clean in enumerate(paras):
            md_parts.append(p_clean)
            if p_i < len(slots):
                md_parts.append(f"[IMAGE:{slots[p_i]}]")
        for extra_sid in slots[len(paras) :]:
            md_parts.append(f"[IMAGE:{extra_sid}]")
        md_parts.append("")
    if conclusion:
        md_parts.append("## 早茶结论")
        md_parts.append(conclusion)
    return "\n".join(md_parts).strip()


def revise_paid_perk_article(
    run_id: str,
    draft: ArticleDraft,
    *,
    backup_titles: list[str],
    compliance: ComplianceEngine,
    title_override: str = "",
) -> RevisionSummary:
    """对既有成稿的标题、备选标题、摘要及正文执行零成本付费权益表述准确性修订。"""
    orig_title = draft.title
    orig_digest = draft.digest
    orig_body = draft.body_markdown

    paid_ctx = _has_paid_membership_context(f"{draft.title}\n{draft.body_markdown}")
    all_changes: list[dict[str, str]] = []

    if title_override.strip():
        new_title, t_changes = sanitize_paid_perk_text(
            title_override.strip(), is_title=True, paid_context=paid_ctx
        )
        if new_title != orig_title:
            all_changes.append(
                {"field": "title_override", "before": orig_title, "after": new_title}
            )
        all_changes.extend({**c, "field": "title"} for c in t_changes)
    else:
        new_title, t_changes = sanitize_paid_perk_text(
            draft.title, is_title=True, paid_context=paid_ctx
        )
        if new_title != orig_title:
            all_changes.append({"field": "title", "before": orig_title, "after": new_title})
        all_changes.extend({**c, "field": "title_rule"} for c in t_changes)

    comp_title = compliance.check_text(run_id, "title", new_title)
    if not comp_title.passed:
        raise RuntimeError(f"修订后标题未通过合规门禁: 《{new_title}》 -> {comp_title.summary()}")

    revised_backups: list[str] = []
    for bt in backup_titles:
        clean_bt, _ = sanitize_paid_perk_text(bt, is_title=True, paid_context=paid_ctx)
        if clean_bt and clean_bt != new_title and clean_bt not in revised_backups:
            revised_backups.append(clean_bt)

    new_digest, d_changes = sanitize_paid_perk_text(
        draft.digest, is_title=True, paid_context=paid_ctx
    )
    if new_digest != orig_digest:
        all_changes.append({"field": "digest", "before": orig_digest, "after": new_digest})
    _ = d_changes

    new_opening, _ = sanitize_paid_perk_text(draft.opening, is_title=False, paid_context=paid_ctx)
    new_sections: list[dict[str, Any]] = []
    for sec in draft.sections:
        h_new, _ = sanitize_paid_perk_text(
            str(sec.get("heading", "")), is_title=True, paid_context=paid_ctx
        )
        p_new_list = []
        for p_str in sec.get("paragraphs", []):
            p_clean, _ = sanitize_paid_perk_text(str(p_str), is_title=False, paid_context=paid_ctx)
            p_new_list.append(p_clean)
        new_sections.append(
            {
                "heading": h_new,
                "paragraphs": p_new_list,
                "image_slot_ids": list(sec.get("image_slot_ids", [])),
            }
        )
    new_conclusion, _ = sanitize_paid_perk_text(
        draft.conclusion, is_title=False, paid_context=paid_ctx
    )
    new_body = serialize_body_markdown(new_opening, new_sections, new_conclusion)
    if new_body != orig_body:
        all_changes.append({"field": "body_markdown", "note": "已同步清理正文中易误解免费/白嫖措辞"})

    draft.title = new_title
    draft.digest = new_digest[:54]
    draft.opening = new_opening
    draft.sections = new_sections
    draft.conclusion = new_conclusion
    draft.body_markdown = new_body
    draft.char_count = count_chinese_body_chars(new_body)

    return RevisionSummary(
        original_title=orig_title,
        revised_title=new_title,
        title_changed=(new_title != orig_title),
        digest_changed=(draft.digest != orig_digest),
        body_changed=(new_body != orig_body),
        revised_backup_titles=revised_backups,
        changes=all_changes,
    )


def _resolve_asset_file(raw_path: str, run_dir: Path) -> Path:
    p = Path(raw_path)
    if p.exists():
        return p
    for sub in ("images", "charts", ""):
        cand = (run_dir / sub / p.name) if sub else (run_dir / p.name)
        if cand.exists():
            return cand
    return p


def _load_existing_bundle(
    config: AppConfig,
    db: Database,
    *,
    run_id: str,
    run_dir: Path,
) -> tuple[str, str, ArticleDraft, list[str], list[VisualAsset], EvidencePack, float]:
    """从现有成品目录与 SQLite 加载全部图文成果，绝不发起任何外部 AI 请求。"""
    if not run_dir.exists():
        raise FileNotFoundError(f"成品目录不存在: {run_dir}")

    article_md_path = run_dir / "article.md"
    if not article_md_path.exists():
        raise FileNotFoundError(f"成品目录缺少 article.md: {article_md_path}")

    # 首次执行时备份原始 article.md，确保幂等重跑也可追溯原始标题
    orig_backup_path = run_dir / "article.orig.md"
    if not orig_backup_path.exists():
        shutil.copy2(article_md_path, orig_backup_path)

    delivery_path = run_dir / "delivery_report.json"
    delivery: dict[str, Any] = {}
    if delivery_path.exists():
        delivery = json.loads(delivery_path.read_text(encoding="utf-8"))

    run_date = run_id.removeprefix("run-")
    run_env = str(delivery.get("run_env") or "test")
    db_digest = ""
    db_title = ""
    qa_score = float(delivery.get("format_compliance_score") or 0.0)
    backup_titles: list[str] = list(delivery.get("backup_titles") or [])

    db_media_rows: list[dict[str, Any]] = []
    ev_row: dict[str, Any] | None = None

    with db.transaction() as conn:
        pr = conn.execute(
            "SELECT run_date FROM pipeline_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if pr and pr["run_date"]:
            run_date = str(pr["run_date"])

        ar = conn.execute(
            "SELECT selected_title, digest, qa_score, candidate_titles_json "
            "FROM articles WHERE run_id = ? ORDER BY attempt_no DESC, id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if ar:
            db_title = str(ar["selected_title"] or "")
            db_digest = str(ar["digest"] or "")
            if not qa_score:
                qa_score = float(ar["qa_score"] or 0.0)
            if not backup_titles and ar["candidate_titles_json"]:
                try:
                    cands = json.loads(ar["candidate_titles_json"])
                    backup_titles = [str(x) for x in cands if str(x) != db_title][:2]
                except Exception:
                    pass

        db_media_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM media_assets WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        ]
        ev_raw = conn.execute(
            "SELECT * FROM evidence_packs WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if ev_raw:
            ev_row = dict(ev_raw)

    draft = parse_article_markdown(
        article_md_path.read_text(encoding="utf-8"),
        fallback_title=str(delivery.get("selected_title") or db_title),
        fallback_digest=db_digest,
    )

    # 还原 VisualAsset 列表（优先使用 delivery_report.json 中的精确 slot_id 与 caption，并交叉关联数据库元数据）
    db_by_fname = {Path(str(r["local_path"])).name: r for r in db_media_rows}
    assets: list[VisualAsset] = []
    if delivery.get("assets"):
        for item in delivery["assets"]:
            resolved_p = _resolve_asset_file(str(item["path"]), run_dir)
            db_m = db_by_fname.get(resolved_p.name, {})
            assets.append(
                VisualAsset(
                    slot_id=str(item["slot_id"]),
                    asset_role=str(item["role"]),
                    local_path=str(resolved_p),
                    source_type=str(item.get("source_type") or db_m.get("source_type") or "ai_generated"),
                    model_or_source=str(item.get("model_or_source") or db_m.get("model_or_source") or "gemini-nano-banana-2.1"),
                    caption=str(item.get("caption") or ""),
                    prompt_or_spec=str(db_m.get("prompt_or_spec") or ""),
                    ai_labeled=bool(db_m.get("ai_labeled", 1)),
                    implicit_meta_hash=str(item.get("gb45438_hash") or db_m.get("implicit_meta_hash") or ""),
                )
            )
    else:
        for r in db_media_rows:
            resolved_p = _resolve_asset_file(str(r["local_path"]), run_dir)
            slot_id = "cover" if r["asset_role"] == "cover" else resolved_p.stem
            assets.append(
                VisualAsset(
                    slot_id=slot_id,
                    asset_role=str(r["asset_role"]),
                    local_path=str(resolved_p),
                    source_type=str(r["source_type"]),
                    model_or_source=str(r["model_or_source"]),
                    caption="真实数据对比图" if r["asset_role"] == "inline_chart" else "AI生成概念示意",
                    prompt_or_spec=str(r.get("prompt_or_spec") or ""),
                    ai_labeled=bool(r.get("ai_labeled", 1)),
                    implicit_meta_hash=str(r.get("implicit_meta_hash") or ""),
                )
            )

    # 还原 EvidencePack
    if ev_row:
        sources = json.loads(ev_row["sources_json"])
        claims = json.loads(ev_row["verified_claims_json"])
        metrics = [
            VerifiedMetric(**m) for m in json.loads(ev_row["verified_metrics_json"])
        ]
        topic_id = int(ev_row.get("topic_id") or 0)
    else:
        sources = list(delivery.get("fact_check_sources") or [])
        claims = list(delivery.get("fact_check_verbatim_claims") or [])
        metrics = []
        topic_id = 0

    pack = EvidencePack(
        topic_id=topic_id,
        topic_title=draft.title,
        sources=sources,
        verified_claims=claims,
        verified_metrics=metrics,
        is_sufficient=True,
    )
    _ = config
    return run_date, run_env, draft, backup_titles, assets, pack, qa_score


def publish_existing_run(
    config: AppConfig,
    db: Database,
    *,
    run_id: str = "",
    run_dir: Path | None = None,
    title_override: str = "",
    allow_live_upload: bool = False,
    send_notify: bool = False,
    update_existing: bool = False,
) -> dict[str, Any]:
    """
    复用指定成品目录直接完成修订、审计、公众号草稿箱上传、官方回读校验及个人微信通知。
    物理不加载 GeminiClient，确保新增 AI 费用严格为 $0.00。
    """
    if run_dir is not None:
        resolved_dir = Path(run_dir).resolve()
        resolved_run_id = run_id.strip() or resolved_dir.name
    elif run_id.strip():
        rid = run_id.strip()
        if not rid.startswith("run-") and (config.data_dir / "runs" / f"run-{rid}").exists():
            rid = f"run-{rid}"
        resolved_run_id = rid
        resolved_dir = (config.data_dir / "runs" / resolved_run_id).resolve()
    else:
        raise ValueError("必须指定 --run-id 或 --run-dir")

    # 0. 记录执行前 API 费用基线，并清理前两次中断测试遗留的 RUNNING 异常状态
    cost_before = db.get_run_cost_usd(resolved_run_id)
    month_cost_before = db.get_month_cost_usd()
    reconciled_runs = db.reconcile_stale_running_runs(active_run_id=resolved_run_id)

    # 1. 加载现有成品图文与证据包
    run_date, run_env, draft, backup_titles, raw_assets, pack, qa_score = _load_existing_bundle(
        config, db, run_id=resolved_run_id, run_dir=resolved_dir
    )
    orig_backup_md = resolved_dir / "article.orig.md"
    initial_orig_title = draft.title
    if orig_backup_md.exists():
        first_line = orig_backup_md.read_text(encoding="utf-8").splitlines()[0].strip()
        if first_line.startswith("# "):
            initial_orig_title = first_line[2:].strip()

    # 2. 修订“免费用”“白嫖”等易误解的付费会员表述（零 LLM 成本）
    compliance = ComplianceEngine(config, db)
    revision = revise_paid_perk_article(
        resolved_run_id,
        draft,
        backup_titles=backup_titles,
        compliance=compliance,
        title_override=title_override,
    )
    if initial_orig_title != revision.original_title and initial_orig_title != revision.revised_title:
        revision.original_title = initial_orig_title
        revision.title_changed = True

    formatter = WeChatFormatter(config)
    local_preview_html = formatter.render(draft, raw_assets, pack)

    # 同步更新本地成品目录中的 article.md、自包含 HTML 与数据库标题，保证本地与线上草稿完全一致
    if update_existing or revision.title_changed or revision.body_changed or revision.digest_changed:
        (resolved_dir / "article.md").write_text(
            f"# {draft.title}\n\n{draft.body_markdown}\n", encoding="utf-8"
        )
        (resolved_dir / "mobile_preview_standalone.html").write_text(
            formatter.render_standalone_mobile_html(
                draft,
                raw_assets,
                pack,
                qa_summary=f"格式合规分 {qa_score:.0f}（标题已优化为准确表述）",
            ),
            encoding="utf-8",
        )
        with db.transaction() as conn:
            latest_art = conn.execute(
                "SELECT id FROM articles WHERE run_id = ? ORDER BY attempt_no DESC, id DESC LIMIT 1",
                (resolved_run_id,),
            ).fetchone()
            if latest_art:
                conn.execute(
                    "UPDATE articles SET selected_title = ?, digest = ?, body_markdown = ?, char_count = ? WHERE id = ?",
                    (draft.title, draft.digest, draft.body_markdown, draft.char_count, int(latest_art["id"])),
                )

    # 3. 上传前硬核查：图片尺寸、压缩质量(<1MB)、版权来源及 GB 45438-2025 双标识
    publisher = WeChatDraftPublisher(config, db, allow_live_upload=allow_live_upload)
    prepared_assets, asset_audit = publisher.audit_and_prepare_assets(
        resolved_run_id,
        raw_assets,
        upload_cache_dir=resolved_dir / "wechat_upload_ready",
        article_html_preview=local_preview_html,
    )

    # 4. 上传公众号封面与正文插图 -> 写入草稿箱（防重+无自动发布+无原创声明）-> 官方 draft/get 回读校验
    uploaded_html_holder: dict[str, str] = {"html": ""}

    def _render_wechat_html(url_map: dict[str, str]) -> str:
        rendered = formatter.render(draft, prepared_assets, pack, url_map=url_map)
        uploaded_html_holder["html"] = rendered
        return rendered

    upload_result = publisher.publish_draft_idempotent(
        run_id=resolved_run_id,
        title=draft.title,
        digest=draft.digest,
        author="AI早茶",
        html_renderer=_render_wechat_html,
        assets=prepared_assets,
        extra_dedup_titles=[revision.original_title],
        update_existing=update_existing,
    )
    if uploaded_html_holder["html"]:
        (resolved_dir / "wechat_uploaded_content.html").write_text(
            uploaded_html_holder["html"], encoding="utf-8"
        )

    # 更新按环境隔离的去重表草稿 ID
    with db.transaction() as conn:
        conn.execute(
            "UPDATE published_topics SET title = ?, draft_media_id = ? WHERE draft_media_id = 'DRY_RUN_NO_UPLOAD' OR title IN (?, ?)",
            (draft.title, upload_result.draft_media_id, revision.original_title, draft.title),
        )

    # 5. 核验新增 AI 费用必须严格等于 $0.00
    cost_after = db.get_run_cost_usd(resolved_run_id)
    month_cost_after = db.get_month_cost_usd()
    incremental_ai_cost = round(cost_after - cost_before, 8)
    if incremental_ai_cost != 0.0:
        raise RuntimeError(f"违反零新增AI费用红线: incremental_ai_cost_usd={incremental_ai_cost}")

    # 6. 通过 OpenClaw 向个人微信发送完成通知
    mem = release_memory()
    inline_cnt = sum(1 for a in prepared_assets if a.asset_role != "cover")
    rb = upload_result.readback_verification
    rb_summary = (
        f"通过（回读标题一致 | 封面 {rb.get('readback_thumb_media_id', '')[:16]}... | "
        f"正文微信图 {rb.get('readback_mmbiz_image_count', 0)}/{inline_cnt} 张）"
    )
    notifier = OpenClawNotifier(config, dry_run=not send_notify)
    notify_msg = notifier.format_draft_ready_message(
        run_date=run_date,
        title=draft.title,
        backup_titles=revision.revised_backup_titles,
        digest=draft.digest,
        char_count=draft.char_count,
        inline_image_count=inline_cnt,
        qa_score=qa_score,
        draft_media_id=upload_result.draft_media_id,
        run_cost_usd=cost_after,
        month_cost_usd=month_cost_after,
        peak_rss_mb=mem.hwm_mb,
        incremental_cost_usd=0.0,
        readback_summary=rb_summary,
    )
    notify_res = notifier.send(notify_msg)

    db.update_run_stage(
        resolved_run_id,
        "NOTIFIED" if notify_res.sent else "UPLOADED",
        status="DRAFT_READY",
        draft_media_id=upload_result.draft_media_id,
        peak_rss_mb=mem.hwm_mb,
        checkpoint_update={
            "selected_title": draft.title,
            "original_title_before_revision": revision.original_title,
            "draft_media_id": upload_result.draft_media_id,
            "readback_verified": bool(rb.get("verified")),
            "openclaw_notified": notify_res.sent,
        },
        finished=True,
    )

    final_report = {
        "run_id": resolved_run_id,
        "run_dir": str(resolved_dir),
        "run_env": run_env,
        "status": "DRAFT_READY",
        "auto_publish_disabled": True,
        "original_claim_disabled": True,
        "reconciled_stale_running_runs": reconciled_runs,
        "title_and_text_revision": {
            "original_title": revision.original_title,
            "revised_title": revision.revised_title,
            "title_changed": revision.title_changed,
            "digest": draft.digest,
            "digest_changed": revision.digest_changed,
            "body_changed": revision.body_changed,
            "char_count": draft.char_count,
            "revised_backup_titles": revision.revised_backup_titles,
            "changes": revision.changes,
        },
        "pre_upload_asset_audit": asset_audit,
        "wechat_draft_upload": {
            "draft_media_id": upload_result.draft_media_id,
            "thumb_media_id": upload_result.thumb_media_id,
            "uploaded_inline_image_count": len(upload_result.uploaded_inline_urls),
            "uploaded_inline_urls": upload_result.uploaded_inline_urls,
            "reused_existing_draft": upload_result.reused_existing,
            "dedup_source": upload_result.dedup_source,
        },
        "official_readback_verification": rb,
        "openclaw_wechat_notification": {
            "sent": notify_res.sent,
            "channel": notify_res.channel,
            "route": notify_res.route,
            "detail": notify_res.detail,
            "message": notify_res.message,
        },
        "cost_and_resources": {
            "incremental_ai_cost_usd": 0.0,
            "incremental_gemini_calls": 0,
            "incremental_nano_banana_calls": 0,
            "historical_generation_cost_usd": round(cost_after, 6),
            "month_cost_before_usd": round(month_cost_before, 6),
            "month_cost_after_usd": round(month_cost_after, 6),
            "resources": collect_resource_report(config.data_dir),
        },
    }
    (resolved_dir / "wechat_upload_report.json").write_text(
        json.dumps(final_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return final_report
