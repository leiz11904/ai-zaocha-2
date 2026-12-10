"""P2 样稿生成器（零付费）：围绕 Google AI Ultra 第三方编程 Agent 权益产出完整样稿、真实对比图、QA终审与移动端杂志预览。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from PIL import Image, ImageDraw

from zaocha2.chart_gen import ChartGenerator
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.editor import ChiefEditor
from zaocha2.fact_checker import EvidencePack, VerifiedMetric
from zaocha2.formatter import WeChatFormatter
from zaocha2.llm_client import GeminiClient
from zaocha2.qa_reviewer import QualityReviewer
from zaocha2.telemetry import get_memory_snapshot, release_memory
from zaocha2.visual_gen import VisualAsset, save_png_with_gb45438_metadata
from zaocha2.writer import ArticleDraft, count_chinese_body_chars


def _make_editorial_placeholder(path: Path, title: str, subtitle: str, size: tuple[int, int], accent: tuple[int, int, int]) -> str:
    """生成离线审稿用杂志分镜占位图（真实付费授权后将由 Nano Banana 或官方授权截图替换）。"""
    img = Image.new("RGB", size, (247, 245, 240))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle([18, 18, w - 18, h - 18], outline=accent, width=4)
    draw.rectangle([34, 34, 210, 68], fill=accent)
    # 抽象杂志几何构图
    draw.ellipse([w - 280, 48, w - 70, 258], outline=accent, width=6)
    draw.rectangle([50, h - 120, w - 50, h - 42], fill=(236, 232, 224))
    meta_hash = save_png_with_gb45438_metadata(
        img, path, produce_id=f"sample-{path.stem}", model_id="offline_storyboard_preview", badge_text="AI生成示意"
    )
    img.close()
    return meta_hash


def _render_comparison_matrix_chart(out_path: Path) -> None:
    """用 matplotlib 渲染真实官方权益对比矩阵图（零虚构数据）。"""
    for fp in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ):
        if Path(fp).exists():
            font_manager.fontManager.addfont(fp)
            prop = font_manager.FontProperties(fname=fp)
            plt.rcParams["font.sans-serif"] = [prop.get_name(), "DejaVu Sans"]
            break
    plt.rcParams["axes.unicode_minus"] = False

    fig, ax = plt.subplots(figsize=(9.2, 5.4), dpi=125)
    bg = "#F7F5F0"
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)
    ax.axis("off")

    fig.text(0.04, 0.91, "Google AI Ultra 两套开发者额度核心差异", fontsize=15, fontweight="bold", color="#1F242B")
    fig.text(0.04, 0.85, "依据 Google 官方 2026-12-09 公告与 AI Studio 文档整理，切勿混用", fontsize=10, color="#5B6472")

    cols = ["对比维度", "第三方编程 Agent 独立额度", "每月 100 美元 API 赠金 (Ultra 20x)"]
    rows = [
        ["接入方式", "应用内 OAuth 直连，免 API Key", "AI Studio 领取并绑定付费 API Key"],
        ["适用工具", "仅限 7 款官方试点编程 Agent", "任意自建程序 / 脚本 / 第三方工具"],
        ["计费与有效期", "独立月度额度（试点至 2027-01-09）", "每月 100 美元，单月 12 个月滚动有效"],
        ["是否扣原额度", "不扣 Antigravity / Gemini App 额度", "独立云账单抵扣，需 5 美元预付激活"],
        ["商用与账号边界", "仅限个人 @gmail.com，非商业代码", "支持工作与商业代码、自动化生产"],
    ]
    tbl = ax.table(
        cellText=rows,
        colLabels=cols,
        loc="center",
        cellLoc="left",
        colWidths=[0.20, 0.39, 0.41],
        bbox=[0.02, 0.14, 0.96, 0.66],
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(9.5)
    for (r, c), cell in tbl.get_celld().items():
        cell.set_edgecolor("#DDD8CE")
        if r == 0:
            cell.set_facecolor("#2646D6" if c != 2 else "#D97706")
            cell.set_text_props(color="#FFFFFF", fontweight="bold")
        else:
            cell.set_facecolor("#FFFFFF" if r % 2 == 1 else "#FAF8F4")
            cell.set_text_props(color="#1F242B", fontweight=("bold" if c == 0 else "normal"))

    fig.text(0.04, 0.04, "数据来源：Google AI Blog (2026-12-09) & Google AI Studio 官方文档 | 热乎的AI早茶制图", fontsize=8.8, color="#5B6472")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=125, facecolor=bg)
    plt.close(fig)
    plt.close("all")


def build_sample(out_dir: Path, artifact_html_path: Path | None = None) -> dict[str, Any]:
    cfg = AppConfig.load(data_dir=out_dir)
    db = Database(cfg.db_path)
    run_id = db.get_or_create_run("2026-12-10-p2-sample")["run_id"]
    comp = ComplianceEngine(cfg, db)
    llm = GeminiClient(cfg, db, allow_paid_calls=False)
    editor = ChiefEditor(cfg, comp, llm)

    # 1. 100% 基于官方一手来源构建证据包（严禁虚构第一人称实测）
    pack = EvidencePack(
        topic_id=1,
        topic_title="Try your Google AI Ultra plan in eligible coding agents",
        sources=[
            {
                "source_name": "Google AI Blog（官方发布）",
                "source_tier": "primary_official",
                "source_url": "https://blog.google/innovation-and-ai/technology/developers-tools/google-ai-ultra-eligible-coding-agents/",
                "published_at": "2026-12-09T22:30:00+00:00",
                "license_note": "Google 官方博客一手公告",
            },
            {
                "source_name": "Google AI Studio 官方文档",
                "source_tier": "primary_official",
                "source_url": "https://aistudio.google.com/learn/claim-google-ai-plan-credits-in-ai-studio",
                "published_at": "2026-10-20T00:00:00+00:00",
                "license_note": "Google AI Studio 赠金领取官方说明",
            },
            {
                "source_name": "Google Developer Program Benefits FAQ",
                "source_tier": "primary_official",
                "source_url": "https://developers.google.com/profile/help/benefits",
                "published_at": "2026-11-09T00:00:00+00:00",
                "license_note": "Google 开发者计划权益官方 FAQ",
            },
        ],
        verified_claims=[
            {"claim": "2026年12月9日起至2027年1月9日开启30天试点，支持 Amp、Vercel fx、Hermes Agent、omp、OpenClaw、OpenCode、Pi 共 7 款第三方编程 Agent。", "source_name": "Google AI Blog", "source_url": "https://blog.google/innovation-and-ai/technology/developers-tools/google-ai-ultra-eligible-coding-agents/"},
            {"claim": "解锁 4 款模型：Gemini 4 Neon、Gemini 4 Carbon、Gemini 4 Hydrogen 与 Gemini 3.5 Flash-Lite。", "source_name": "Google AI Blog", "source_url": "https://blog.google/innovation-and-ai/technology/developers-tools/google-ai-ultra-eligible-coding-agents/"},
            {"claim": "第三方编程工具拥有独立月度额度，不影响 Antigravity、Gemini App 或 Google AI Studio 现有额度。", "source_name": "Google AI Blog", "source_url": "https://blog.google/innovation-and-ai/technology/developers-tools/google-ai-ultra-eligible-coding-agents/"},
            {"claim": "Google AI Pro 含每月 10 美元、Ultra 5x 含每月 40 美元、Ultra 20x 含每月 100 美元 API 赠金，单月赠金 12 个月有效，首次激活需 5 美元 Prepay。", "source_name": "Google AI Studio", "source_url": "https://aistudio.google.com/learn/claim-google-ai-plan-credits-in-ai-studio"},
        ],
        verified_metrics=[
            VerifiedMetric("试点时长", "30天", 30.0, "天", "Google AI Blog", "https://blog.google/...", "30-day pilot through January 9, 2027"),
            VerifiedMetric("试点工具数", "7款", 7.0, "款", "Google AI Blog", "https://blog.google/...", "Amp, fx, Hermes Agent, omp, OpenClaw, OpenCode, Pi"),
            VerifiedMetric("解锁模型数", "4款", 4.0, "款", "Google AI Blog", "https://blog.google/...", "Gemini 4 Neon, Carbon, Hydrogen, 3.5 Flash-Lite"),
            VerifiedMetric("Pro月赠金", "10美元", 10.0, "美元", "Google Developer Program", "https://developers.google.com/...", "$10/mo"),
            VerifiedMetric("Ultra 5x月赠金", "40美元", 40.0, "美元", "Google Developer Program", "https://developers.google.com/...", "$40/mo"),
            VerifiedMetric("Ultra 20x月赠金", "100美元", 100.0, "美元", "Google Developer Program", "https://developers.google.com/...", "$100/mo"),
            VerifiedMetric("赠金有效期", "12个月", 12.0, "个月", "Google AI Studio", "https://aistudio.google.com/...", "12 months rolling validity"),
            VerifiedMetric("预付激活门槛", "5美元", 5.0, "美元", "Google AI Studio", "https://aistudio.google.com/...", "$5 minimum initial Prepay"),
        ],
        is_sufficient=True,
    )

    # 2. 10 选 1 中文标题竞争（全部语义完整、<=26字、零截断、零标题党）
    candidate_titles = [
        {"title": "Ultra接入7款编程Agent：和百刀赠金差在哪？", "style": "数据对比"},
        {"title": "别只拿Ultra聊天：独立编程额度怎么用回本？", "style": "利益效率直击"},
        {"title": "免Key跑Gemini 4：Ultra新增独立编程额度", "style": "反常识洞察"},
        {"title": "一份会员两份额度：Ultra编程新权益避坑指南", "style": "场景痛点"},
        {"title": "OpenClaw进白名单：Google Ultra开放第三方", "style": "行业变局"},
        {"title": "Ultra开启30天编程试点：程序员怎么分流额度？", "style": "利益效率直击"},
        {"title": "从封闭到互通：Gemini 4接入7款第三方Agent", "style": "行业变局"},
        {"title": "百刀API赠金加独立额度：Ultra开发者怎么算账？", "style": "数据对比"},
        {"title": "第三方插件蹭会员？Google这次给了官方白名单", "style": "反常识洞察"},
        {"title": "个人Ultra新玩法：4款Gemini免密直连第三方", "style": "场景痛点"},
    ]
    selected_title, backup_titles, evaluated = editor.score_and_select_titles(run_id, candidate_titles)

    # 3. 精品科技杂志风短文（严格 500-800 字、开头 <=80 字、每段 1-3 句、零 AI 套话、无虚构第一人称实测）
    draft = ArticleDraft(
        title=selected_title,
        digest="Google AI Ultra 开放 7 款第三方编程 Agent 独立月度额度，讲清它与每月 100 美元 API 赠金的本质区别与防踩坑边界。",
        opening="买完 Google AI Ultra，很多人只用来网页聊天。12月9日起，谷歌悄悄给会员多开了一笔独立额度：不用 API Key，也能在 7 款第三方编程 Agent 里直连 Gemini 4。",
        sections=[
            {
                "heading": "多出的权益是什么：7 款工具，4 款模型，独立记账",
                "paragraphs": [
                    "据 Google 官方博客 12 月 9 日公告，这项为期 30 天的试点持续至 2027 年 1 月 9 日，首批覆盖 Amp、Vercel fx、Hermes Agent、omp、OpenClaw、OpenCode 和 Pi 共 7 款第三方编程工具。",
                    "在应用设置中直接登录个人 Google 账号，即可调用 Gemini 4 Neon、Carbon、Hydrogen 以及 3.5 Flash-Lite 共 4 款模型。最关键的是，这笔月度额度独立计算，不会扣减 Antigravity、Gemini App 和 AI Studio 原本的配额。"
                ],
                "image_slot_ids": ["scene_1", "ui_1"],
            },
            {
                "heading": "别混为一谈：会员额度 vs 每月 100 美元 API 赠金",
                "paragraphs": [
                    "很多订阅者容易把两笔权益搞混。这次新增的第三方编程额度靠 OAuth 免密授权，只给模型推理权限，不触碰 Gmail、网盘或云账单，适合个人轻度切换工具。",
                    "而 Ultra 20x 自带的每月 100 美元（Ultra 5x 为 40 美元、Pro 为 10 美元）API 赠金，需在 AI Studio 领取并完成 5 美元预付激活。单月赠金有 12 个月滚动有效期，能跑在任何自建程序与商业代码里，也能在第三方额度用完后无缝顶上。"
                ],
                "image_slot_ids": ["chart_matrix", "chart_credits", "scene_2"],
            },
            {
                "heading": "怎么用最划算，以及三条不能踩的红线",
                "paragraphs": [
                    "按官方定位分层最省钱：日常重度编码留在 Antigravity 吃满最高周额度；多工具尝鲜与日常 Agent 协作走 7 款白名单独立额度；自动化脚本与生产任务统一走每月 100 美元 API 赠金。",
                    "但有三条硬限制必须看清：试点仅限个人 @gmail.com 订阅者及家庭组管理员，不含家庭共享成员、Pro/Plus 和 Workspace 商业账号；工作与商业代码须用付费 API Key；严禁在第三方工具里复用 Antigravity 登录态或非官方插件，否则违反服务条款。"
                ],
                "image_slot_ids": ["ui_2", "scene_3"],
            },
        ],
        conclusion="如果你已经开了个人 Google AI Ultra，先核对常用工具是否在 7 款白名单内，把独立月度额度和 AI Studio 每月 100 美元赠金分池使用；团队或商业项目则直接走正规 API Key，别用非官方登录插件赌账号安全。",
        body_markdown="",
        char_count=0,
    )
    # 组装 body_markdown 并精确计字
    md_lines = [draft.opening, ""]
    for sec in draft.sections:
        md_lines.append(f"## {sec['heading']}")
        md_lines.extend(sec["paragraphs"])
        md_lines.extend(f"[IMAGE:{sid}]" for sid in sec["image_slot_ids"])
        md_lines.append("")
    md_lines.extend(["## 早茶结论", draft.conclusion])
    draft.body_markdown = "\n".join(md_lines)
    draft.char_count = count_chinese_body_chars(draft.body_markdown)

    # 4. 视觉资产（独立主题：暖调编辑部杂志风；严格 50% 创意场景插图 + 25% 官方产品截图槽位 + 25% 真实数据图）
    img_dir = out_dir / "p2_sample_ultra" / "images"
    chart_dir = out_dir / "p2_sample_ultra" / "charts"
    img_dir.mkdir(parents=True, exist_ok=True)
    chart_dir.mkdir(parents=True, exist_ok=True)

    # 4.1 生成 2 张真实数据图表（25% 配比）
    chart_gen = ChartGenerator(cfg, db)
    credits_charts = chart_gen.render_charts(
        run_id,
        chart_dir,
        [
            {
                "slot_id": "chart_credits",
                "chart_type": "horizontal_bar",
                "title": "Google One AI 各档位每月 API 赠金对比",
                "subtitle": "通过 Google AI Studio 领取，单月赠金 12 个月滚动有效（美元/月）",
                "labels": ["Google AI Ultra 20x", "Google AI Ultra 5x", "Google AI Pro"],
                "values": [100.0, 40.0, 10.0],
                "unit": " 美元",
                "source_name": "Google Developer Program FAQ",
                "source_date": "2026-11-09",
            }
        ],
    )
    matrix_path = chart_dir / "chart_matrix.png"
    _render_comparison_matrix_chart(matrix_path)
    matrix_asset = VisualAsset(
        slot_id="chart_matrix",
        asset_role="inline_chart",
        local_path=str(matrix_path),
        source_type="local_chart",
        model_or_source="matplotlib:Google Official Docs",
        caption="Google AI Ultra 两套开发者额度核心差异（数据来源：Google 官方文档 | 热乎的AI早茶制图）",
        prompt_or_spec="official_comparison_matrix",
        ai_labeled=True,
        implicit_meta_hash="LOCAL_DATA_CHART",
    )

    # 4.2 生成 1 封面 + 3 创意场景插图（50%）+ 2 官方界面截图槽位（25%）审稿分镜图
    storyboard_specs = [
        ("cover", "cover", "封面（暖调编辑部杂志风）：一张会员通行卡同时点亮 7 个第三方编程工作台", (900, 383), (38, 70, 214), "ai_generated"),
        ("scene_1", "inline_ai", "AI生成示意（创意场景）：暖调咖啡桌与多终端编程 Agent 协同工作流", (960, 600), (38, 70, 214), "ai_generated"),
        ("ui_1", "inline_ui", "官方产品界面示意位（付费实测阶段置入 Google 官方授权登录截图，注明来源 Google AI Blog）", (960, 600), (15, 118, 110), "official_screenshot_slot"),
        ("scene_2", "inline_ai", "AI生成示意（创意隐喻）：两本并排的独立算力账本——订阅月额度与 100 美元 API 赠金", (960, 600), (217, 119, 6), "ai_generated"),
        ("ui_2", "inline_ui", "官方产品界面示意位（置入 AI Studio 领取每月 100 美元赠金引导界面截图，注明来源 Google AI Studio）", (960, 600), (15, 118, 110), "official_screenshot_slot"),
        ("scene_3", "inline_ai", "AI生成示意（安全隐喻）：正规官方 OAuth 通道与非官方插件红线警示", (960, 600), (185, 28, 28), "ai_generated"),
    ]
    story_assets: list[VisualAsset] = []
    for sid, role, caption, size, accent, stype in storyboard_specs:
        p = img_dir / f"{sid}.png"
        mhash = _make_editorial_placeholder(p, sid, caption, size, accent)
        story_assets.append(
            VisualAsset(
                slot_id=sid,
                asset_role=role,
                local_path=str(p),
                source_type=stype,
                model_or_source="offline_storyboard_preview",
                caption=caption,
                prompt_or_spec=caption,
                ai_labeled=True,
                implicit_meta_hash=mhash,
            )
        )

    all_assets = story_assets + [matrix_asset] + credits_charts

    # 5. 微信移动端 HTML 排版 + 真实 QA 硬终审
    formatter = WeChatFormatter(cfg)
    raw_html = formatter.render(draft, all_assets, pack)
    qa = QualityReviewer(cfg, comp)
    qa_report = qa.review(run_id, draft, all_assets, raw_html, pack, is_special_topic=False)

    # 6. 生成自包含 Base64 移动端预览 HTML（可在浏览器/Artifact 中直接查看杂志排版与真实数据图）
    b64_map: dict[str, str] = {}
    for a in all_assets:
        if a.asset_role == "cover":
            continue
        raw_bytes = Path(a.local_path).read_bytes()
        b64_map[a.slot_id] = "data:image/png;base64," + base64.b64encode(raw_bytes).decode("ascii")
    inline_b64_html = formatter.render(draft, all_assets, pack, url_map=b64_map)

    cover_b64 = "data:image/png;base64," + base64.b64encode((img_dir / "cover.png").read_bytes()).decode("ascii")
    full_preview_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{draft.title} — 热乎的AI早茶 2.0 样稿预览</title>
</head>
<body style="margin:0;padding:24px 12px;background:#ECEAE4;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;">
  <div style="max-width:430px;margin:0 auto;background:#FFFFFF;border-radius:16px;box-shadow:0 12px 32px rgba(0,0,0,0.08);overflow:hidden;">
    <img src="{cover_b64}" alt="封面图" style="width:100%;height:auto;display:block;" />
    <div style="padding:18px 18px 24px;">
      <h1 style="margin:0 0 8px;font-size:21px;line-height:1.4;color:#1F242B;">{draft.title}</h1>
      <p style="margin:0 0 16px;font-size:12px;color:#5B6472;">热乎的AI早茶 · 样稿审阅版（P2零付费预览） · 正文 {draft.char_count} 字 · 终审 {qa_report.score:.0f} 分</p>
      {inline_b64_html}
    </div>
  </div>
</body>
</html>"""

    local_preview = out_dir / "p2_sample_ultra" / "mobile_preview.html"
    local_preview.write_text(full_preview_html, encoding="utf-8")
    if artifact_html_path is not None:
        artifact_html_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_html_path.write_text(full_preview_html, encoding="utf-8")

    mem = release_memory()
    return {
        "selected_title": selected_title,
        "backup_titles": backup_titles,
        "candidate_titles_count": len(evaluated),
        "char_count": draft.char_count,
        "opening_chars": count_chinese_body_chars(draft.opening),
        "qa_passed": qa_report.passed,
        "qa_score": qa_report.score,
        "qa_hard_failures": qa_report.hard_failures,
        "qa_metrics": qa_report.metrics,
        "peak_hwm_mb": mem.hwm_mb,
        "local_preview_html": str(local_preview),
        "artifact_preview_html": str(artifact_html_path) if artifact_html_path else "",
    }


if __name__ == "__main__":
    artifact = Path(
        "/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/"
        "a484d3c4-4709-4f45-88c0-ae50f9018efb/p2_sample_google_ai_ultra_preview.html"
    )
    res = build_sample(Path("/home/antigravity/ai-zaocha-2/data/p2_sample"), artifact_html_path=artifact)
    print(json.dumps(res, ensure_ascii=False, indent=2))
