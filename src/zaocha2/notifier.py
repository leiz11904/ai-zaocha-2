"""模块12：OpenClaw 微信通知模块（零侵入只读发现宿主机已有个人微信会话路由，不改配置、不新增常驻服务）。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from zaocha2.config import AppConfig, SecretsConfig

logger = logging.getLogger("zaocha2.notifier")

WECHAT_CHANNEL_HINTS = ("openclaw-weixin", "weixin", "wechat", "gewe", "padlocal", "wcferry")
IM_WECHAT_USER_RE = re.compile(r"([A-Za-z0-9._\-]+@im\.wechat)")
IM_WECHAT_BOT_RE = re.compile(r"([A-Za-z0-9._\-]+(?:-im-bot|@im\.bot))")


@dataclass
class NotifyResult:
    sent: bool
    channel: str
    message: str
    detail: str = ""
    route: dict[str, str] = field(default_factory=dict)


def _is_placeholder(val: str) -> bool:
    s = (val or "").strip()
    return (not s) or s.startswith("replace_with_") or s in ("YOUR_TARGET", "changeme", "todo")


def _looks_like_wechat_identifier(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in WECHAT_CHANNEL_HINTS) or "@im.wechat" in low or low.startswith("wxid_")


def _strip_channel_prefix(target: str) -> list[str]:
    """同时生成裸微信会话 ID（如 xxx@im.wechat）与原始带前缀形式，兼容不同插件版本。"""
    t = target.strip()
    if not t:
        return []
    candidates: list[str] = []
    m = IM_WECHAT_USER_RE.search(t)
    if m:
        candidates.append(m.group(1))
    for prefix in ("openclaw-weixin:", "weixin:", "wechat:", "user:", "dm:", "direct:"):
        if t.lower().startswith(prefix):
            stripped = t[len(prefix) :].strip()
            if stripped and stripped not in candidates:
                candidates.append(stripped)
    if t not in candidates:
        candidates.append(t)
    return candidates


def _load_json_or_json5_readonly(path: Path) -> Any:
    """只读解析 JSON / 轻量 JSON5（剥离行注释与尾随逗号），绝不修改原文件。"""
    if not path.exists() or not path.is_file() or path.stat().st_size > 512_000:
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # 兼容 openclaw.json 中的 JSON5 // 注释与尾逗号
            no_comments = re.sub(r"(?m)^\s*//.*$", "", raw)
            no_trailing = re.sub(r",\s*([}\]])", r"\1", no_comments)
            return json.loads(no_trailing)
    except Exception:
        return None


def discover_openclaw_wechat_routes(
    secrets: SecretsConfig,
    *,
    openclaw_dir: Path | None = None,
) -> list[dict[str, str]]:
    """
    零侵入、纯只读探测宿主机已跑通的 OpenClaw 个人微信发送路由 (channel, account, target)：
    优先级：
    1. /etc/zaocha2/secrets.env 显式环境变量；
    2. ~/.openclaw/agents/*/sessions/sessions.json 最近活跃的微信私聊会话上下文；
    3. ~/.openclaw/credentials/ 与 ~/.openclaw/openclaw-weixin/ 下的配对白名单/账号元数据；
    4. ~/.openclaw/openclaw.json 渠道配置及最近会话 .jsonl 头部元数据。
    """
    routes: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add_route(ch: str, tgt: str, acct: str, src: str) -> None:
        ch_s = ch.strip()
        acct_s = "" if _is_placeholder(acct) else acct.strip()
        for norm_t in _strip_channel_prefix(tgt):
            if _is_placeholder(norm_t):
                continue
            key = (ch_s, norm_t, acct_s)
            if key not in seen:
                seen.add(key)
                routes.append({"channel": ch_s, "target": norm_t, "account": acct_s, "source": src})

    # 1. 显式环境变量优先
    env_ch = "" if _is_placeholder(secrets.openclaw_channel) else secrets.openclaw_channel.strip()
    env_acct = "" if _is_placeholder(secrets.openclaw_account) else secrets.openclaw_account.strip()
    env_tgt = "" if _is_placeholder(secrets.openclaw_target) else secrets.openclaw_target.strip()
    if env_tgt:
        _add_route(env_ch or "openclaw-weixin", env_tgt, env_acct, "secrets_env")
        if not env_ch:
            _add_route("", env_tgt, env_acct, "secrets_env_default_channel")

    state_dir = openclaw_dir or Path(
        os.environ.get("OPENCLAW_STATE_DIR") or (Path.home() / ".openclaw")
    )
    if not state_dir.exists() or not state_dir.is_dir():
        return routes

    discovered_channels: list[str] = [env_ch] if env_ch else []
    discovered_accounts: list[str] = [env_acct] if env_acct else []
    discovered_targets: list[tuple[str, str]] = []

    # 2. 只读解析 ~/.openclaw/openclaw.json 中的微信渠道与 accountId
    oc_cfg = _load_json_or_json5_readonly(state_dir / "openclaw.json")
    if isinstance(oc_cfg, dict):
        channels_cfg = oc_cfg.get("channels")
        if isinstance(channels_cfg, dict):
            for ch_name, ch_val in channels_cfg.items():
                if not _looks_like_wechat_identifier(str(ch_name)):
                    continue
                if isinstance(ch_val, dict) and ch_val.get("enabled") is False:
                    continue
                if str(ch_name) not in discovered_channels:
                    discovered_channels.append(str(ch_name))
                if isinstance(ch_val, dict):
                    accts = ch_val.get("accounts")
                    if isinstance(accts, dict):
                        for ak in accts.keys():
                            if str(ak) and str(ak) not in discovered_accounts:
                                discovered_accounts.append(str(ak))
                    for af in ch_val.get("allowFrom") or []:
                        if isinstance(af, str) and af.strip() and af.strip() != "*":
                            discovered_targets.append((af.strip(), f"openclaw.json:{ch_name}.allowFrom"))
                    for dt_key in ("defaultTo", "defaultTarget"):
                        dt_val = ch_val.get(dt_key)
                        if isinstance(dt_val, str) and dt_val.strip():
                            discovered_targets.append((dt_val.strip(), f"openclaw.json:{ch_name}.{dt_key}"))

    # 3. 只读扫描 ~/.openclaw/agents/*/sessions/sessions.json 最近活跃的个人微信私聊会话
    session_entries: list[tuple[float, str, dict[str, Any]]] = []
    agents_dir = state_dir / "agents"
    if agents_dir.exists() and agents_dir.is_dir():
        for sess_file in sorted(agents_dir.glob("*/sessions/sessions.json")):
            s_data = _load_json_or_json5_readonly(sess_file)
            if isinstance(s_data, dict):
                for s_key, s_val in s_data.items():
                    if isinstance(s_val, dict):
                        ts = float(s_val.get("updatedAt") or 0.0)
                        session_entries.append((ts, str(s_key), s_val))

    session_entries.sort(key=lambda x: x[0], reverse=True)
    for _ts, s_key, s_val in session_entries:
        dc = s_val.get("deliveryContext") if isinstance(s_val.get("deliveryContext"), dict) else {}
        orig = s_val.get("origin") if isinstance(s_val.get("origin"), dict) else {}

        ch = str(
            dc.get("channel")
            or s_val.get("lastChannel")
            or s_val.get("channel")
            or orig.get("provider")
            or orig.get("channel")
            or ""
        ).strip()
        tgt = str(
            dc.get("to")
            or s_val.get("lastTo")
            or orig.get("from")
            or orig.get("to")
            or ""
        ).strip()
        acct = str(
            dc.get("accountId")
            or s_val.get("lastAccountId")
            or orig.get("accountId")
            or ""
        ).strip()

        # 从 session key (如 agent:main:openclaw-weixin:direct:xxx@im.wechat) 提取兜底
        parts = s_key.split(":")
        if len(parts) >= 5 and parts[0] == "agent" and _looks_like_wechat_identifier(parts[2]):
            ch = ch or parts[2]
            if not tgt and parts[3] in ("direct", "dm", "user"):
                tgt = ":".join(parts[4:])

        combined_hint = f"{s_key} {ch} {tgt} {acct}"
        if not _looks_like_wechat_identifier(combined_hint):
            continue
        if "@chatroom" in tgt:
            continue

        resolved_ch = ch if _looks_like_wechat_identifier(ch) else (
            discovered_channels[0] if discovered_channels else "openclaw-weixin"
        )
        resolved_acct = acct or (discovered_accounts[0] if discovered_accounts else "")
        if tgt:
            _add_route(resolved_ch, tgt, resolved_acct, "openclaw_session_context")
            if resolved_acct:
                _add_route(resolved_ch, tgt, "", "openclaw_session_no_acct_fallback")

    # 4. 只读扫描 ~/.openclaw/credentials/ 与 ~/.openclaw/openclaw-weixin/ 下的白名单和账号文件
    for sub_name in ("credentials", "openclaw-weixin", "weixin"):
        sub_dir = state_dir / sub_name
        if not sub_dir.exists() or not sub_dir.is_dir():
            continue
        for jf in sorted(sub_dir.rglob("*.json"))[:30]:
            if not _looks_like_wechat_identifier(str(jf)):
                continue
            if jf.stem.endswith("-im-bot") and jf.stem not in discovered_accounts:
                discovered_accounts.append(jf.stem)
            jdata = _load_json_or_json5_readonly(jf)
            if isinstance(jdata, dict):
                for bot_k in ("accountId", "account_id", "ilink_bot_id", "bot_id", "botId"):
                    bv = jdata.get(bot_k)
                    if isinstance(bv, str) and bv.strip():
                        norm_bot = bv.strip().replace("@im.bot", "-im-bot")
                        if norm_bot not in discovered_accounts:
                            discovered_accounts.append(norm_bot)
                        if bv.strip() not in discovered_accounts:
                            discovered_accounts.append(bv.strip())
                for usr_k in ("ilink_user_id", "user_id", "userId", "ownerId", "peerId"):
                    uv = jdata.get(usr_k)
                    if isinstance(uv, str) and uv.strip() and "@im.bot" not in uv:
                        discovered_targets.append((uv.strip(), f"{sub_name}:{jf.name}:{usr_k}"))
                for af in jdata.get("allowFrom") or []:
                    if isinstance(af, str) and af.strip() and af.strip() != "*":
                        discovered_targets.append((af.strip(), f"{sub_name}:{jf.name}:allowFrom"))
            elif isinstance(jdata, list):
                for af in jdata:
                    if isinstance(af, str) and _looks_like_wechat_identifier(af):
                        discovered_targets.append((af.strip(), f"{sub_name}:{jf.name}"))

    # 5. 若仍无 target，快速只读扫描最近 5 个会话 .jsonl 前 32KB 提取 @im.wechat 与 -im-bot
    if not routes and not discovered_targets and agents_dir.exists():
        jsonl_files = sorted(
            agents_dir.glob("*/sessions/*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )[:5]
        for jlf in jsonl_files:
            try:
                with jlf.open("r", encoding="utf-8", errors="ignore") as fh:
                    head_chunk = fh.read(32_768)
                for um in IM_WECHAT_USER_RE.findall(head_chunk):
                    discovered_targets.append((um, f"session_jsonl:{jlf.name}"))
                for bm in IM_WECHAT_BOT_RE.findall(head_chunk):
                    norm_b = bm.replace("@im.bot", "-im-bot")
                    if norm_b not in discovered_accounts:
                        discovered_accounts.append(norm_b)
            except OSError:
                continue

    primary_ch = discovered_channels[0] if discovered_channels else "openclaw-weixin"
    primary_acct = discovered_accounts[0] if discovered_accounts else ""
    for tgt_val, src_label in discovered_targets:
        _add_route(primary_ch, tgt_val, primary_acct, src_label)
        if primary_acct:
            _add_route(primary_ch, tgt_val, "", f"{src_label}_no_acct")

    return routes


def _find_openclaw_binary() -> str | None:
    found = shutil.which("openclaw")
    if found:
        return found
    for candidate in (
        Path("/usr/local/bin/openclaw"),
        Path("/usr/bin/openclaw"),
        Path.home() / ".npm-global" / "bin" / "openclaw",
        Path.home() / ".local" / "bin" / "openclaw",
    ):
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


class OpenClawNotifier:
    """
    复用宿主机 OpenClaw 微信通知能力：
    - 优先通过 `openclaw message send` 官方 CLI 发送（自动只读发现 ~/.openclaw 中已配对的个人微信会话，不改任何配置、不重启服务）
    - 可选通过 OPENCLAW_WEBHOOK_URL 发送
    - dry_run=True 时仅格式化并记录消息，不触达外部微信
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        dry_run: bool = True,
        openclaw_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.openclaw_dir = openclaw_dir
        self.checklist: list[str] = list(
            config.compliance.get("ai_labeling", {}).get("publish_reminder_checklist", [])
        )

    def format_draft_ready_message(
        self,
        *,
        run_date: str,
        title: str,
        backup_titles: list[str],
        digest: str,
        char_count: int,
        inline_image_count: int,
        qa_score: float,
        draft_media_id: str,
        run_cost_usd: float,
        month_cost_usd: float,
        peak_rss_mb: float,
        incremental_cost_usd: float | None = None,
        readback_summary: str = "",
    ) -> str:
        backups = "\n".join(f"  - 备选：{t}" for t in backup_titles[:2]) or "  - 无"
        checks = "\n".join(f"  [ ] {c}" for c in self.checklist)
        cost_line = (
            f"费用：本次上传新增AI费用 ${incremental_cost_usd:.4f}（历史生成 ${run_cost_usd:.4f} | 本月累计 ${month_cost_usd:.4f}/$50） | 峰值内存 {peak_rss_mb:.1f}MB"
            if incremental_cost_usd is not None
            else f"成本与资源：本篇 ${run_cost_usd:.4f} | 本月累计 ${month_cost_usd:.4f}/$50 | 峰值内存 {peak_rss_mb:.1f}MB"
        )
        rb_line = f"\n官方回读校验：{readback_summary}" if readback_summary else ""
        return (
            f"☕【热乎的AI早茶】{run_date} 公众号草稿已写入并校验通过\n"
            f"主标题：{title}\n"
            f"{backups}\n"
            f"摘要：{digest}\n"
            f"规格：{char_count}字 | 封面1张 + 正文配图{inline_image_count}张 | V3.0审核分 {qa_score:.1f}\n"
            f"草稿ID：{draft_media_id}"
            f"{rb_line}\n"
            f"{cost_line}\n"
            f"\n⚠️ 发布前人工核对清单（系统已物理禁止自动发布与原创声明）：\n"
            f"{checks}"
        )

    def format_abort_message(
        self,
        *,
        run_date: str,
        reason: str,
        run_cost_usd: float,
        month_cost_usd: float,
        peak_rss_mb: float,
    ) -> str:
        return (
            f"🛑【热乎的AI早茶】{run_date} 今日未写入草稿（宁缺毋滥）\n"
            f"原因：{reason}\n"
            f"成本与资源：本次 ${run_cost_usd:.4f} | 本月累计 ${month_cost_usd:.4f}/$50 | 峰值内存 {peak_rss_mb:.1f}MB"
        )

    def _send_serverchan(
        self,
        title: str,
        desp: str,
    ) -> NotifyResult:
        sendkey = self.config.secrets.serverchan_sendkey
        if _is_placeholder(sendkey):
            return NotifyResult(sent=False, channel="serverchan_unconfigured", message=desp, detail="SERVERCHAN_SENDKEY 未配置")
        safe_title = (title or "热乎的AI早茶 通知").strip()[:32]
        # 自动兼容 Server酱³ (sctp{uid}t...) 与 Server酱 Turbo (SCT...)
        m_sc3 = re.match(r"^sctp(\d+)t", sendkey, re.IGNORECASE)
        if m_sc3:
            uid = m_sc3.group(1)
            url = f"https://{uid}.push.ft07.com/send/{sendkey}.send"
        else:
            url = f"https://sctapi.ftqq.com/{sendkey}.send"
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(url, data={"title": safe_title, "desp": desp})
                resp.raise_for_status()
                body = resp.json()
            code = body.get("code")
            if code == 0:
                logger.info("Server酱 个人微信秒推已送达 (title=%s)", safe_title)
                return NotifyResult(
                    sent=True,
                    channel="serverchan",
                    message=desp,
                    detail=f"code=0 msg={body.get('message', 'ok')}",
                )
            err_msg = f"Server酱 返回非0: code={code} msg={body.get('message', body.get('info', ''))}"
            logger.warning("%s", err_msg)
            return NotifyResult(sent=False, channel="serverchan_failed", message=desp, detail=err_msg)
        except Exception as exc:  # noqa: BLE001
            err_msg = f"Server酱 请求异常: {type(exc).__name__}: {exc}"
            logger.warning("%s", err_msg)
            return NotifyResult(sent=False, channel="serverchan_failed", message=desp, detail=err_msg)

    def _send_pushplus(
        self,
        title: str,
        content: str,
        *,
        template: str = "markdown",
    ) -> NotifyResult:
        token = self.config.secrets.pushplus_token
        if _is_placeholder(token):
            return NotifyResult(sent=False, channel="pushplus_unconfigured", message=content, detail="PUSHPLUS_TOKEN 未配置")
        safe_title = (title or "热乎的AI早茶 通知").strip()[:60]
        payload = {
            "token": token,
            "title": safe_title,
            "content": content,
            "template": template,
        }
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post("https://www.pushplus.plus/send", json=payload)
                resp.raise_for_status()
                body = resp.json()
            code = body.get("code")
            if code == 200:
                logger.info("PushPlus 个人微信秒推已送达 (title=%s)", safe_title)
                return NotifyResult(
                    sent=True,
                    channel="pushplus",
                    message=content,
                    detail=f"code=200 msg={body.get('msg', 'ok')}",
                )
            err_msg = f"PushPlus 返回非200: code={code} msg={body.get('msg', '')}"
            logger.warning("%s", err_msg)
            return NotifyResult(sent=False, channel="pushplus_failed", message=content, detail=err_msg)
        except Exception as exc:  # noqa: BLE001
            err_msg = f"PushPlus 请求异常: {type(exc).__name__}: {exc}"
            logger.warning("%s", err_msg)
            return NotifyResult(sent=False, channel="pushplus_failed", message=content, detail=err_msg)

    def send_stage_update(self, stage_title: str, detail_md: str) -> NotifyResult:
        """分阶段实时推送到个人微信（优先 Server酱，其次 PushPlus，绝不阻塞主流程）。"""
        if self.dry_run:
            logger.info("[DRY-RUN] 阶段进度通知已记录: %s", stage_title)
            return NotifyResult(sent=False, channel="dry_run_stage", message=detail_md, detail="dry_run enabled")
        if not _is_placeholder(self.config.secrets.serverchan_sendkey):
            return self._send_serverchan(stage_title, detail_md)
        if not _is_placeholder(self.config.secrets.pushplus_token):
            return self._send_pushplus(stage_title, detail_md, template="markdown")
        return NotifyResult(sent=False, channel="stage_skipped", message=detail_md, detail="no fast push channel")

    def send(self, text: str, *, title: str = "") -> NotifyResult:
        if self.dry_run:
            logger.info("[DRY-RUN] 微信通知已生成（%d字），未外发", len(text))
            return NotifyResult(sent=False, channel="dry_run", message=text, detail="dry_run enabled")

        # 0. 优先走 Server酱 / PushPlus 秒级个人微信推送（<1s 送达、0 常驻内存、永无 context-token 过期）
        cli_errors: list[str] = []
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "热乎的AI早茶 通知")
        msg_title = title or first_line

        if not _is_placeholder(self.config.secrets.serverchan_sendkey):
            # Server酱支持 Markdown，将换行转为双换行以便手机微信清晰分段
            md_body = text.replace("\n", "\n\n")
            sc_res = self._send_serverchan(msg_title, md_body)
            if sc_res.sent:
                return sc_res
            cli_errors.append(sc_res.detail)

        if not _is_placeholder(self.config.secrets.pushplus_token):
            pp_res = self._send_pushplus(msg_title, text, template="txt")
            if pp_res.sent:
                return pp_res
            cli_errors.append(pp_res.detail)

        # 1. 兜底复用宿主机 OpenClaw 2026.12+ 官方 CLI（支持显式环境变量或只读自动发现个人微信路由）
        openclaw_bin = _find_openclaw_binary()
        routes = discover_openclaw_wechat_routes(
            self.config.secrets, openclaw_dir=self.openclaw_dir
        )

        if openclaw_bin and routes:
            import uuid

            for route in routes[:3]:
                # 1a. 优先调用宿主机正在运行的 OpenClaw Gateway RPC (`openclaw gateway call send`)：
                # Gateway 驻留进程已通过 restoreContextTokens 加载微信 contextToken，跨 24h 无新消息仍可直推成功，且免去插件二次冷启动
                gw_params: dict[str, str] = {
                    "to": route["target"],
                    "message": text,
                    "idempotencyKey": f"zaocha2-{uuid.uuid4().hex[:16]}",
                }
                if route["channel"]:
                    gw_params["channel"] = route["channel"]
                if route["account"]:
                    gw_params["accountId"] = route["account"]

                gw_cmd = [
                    openclaw_bin,
                    "gateway",
                    "call",
                    "send",
                    "--json",
                    "--timeout",
                    "25000",
                    "--params",
                    json.dumps(gw_params, ensure_ascii=False),
                ]
                try:
                    gw_proc = subprocess.run(gw_cmd, capture_output=True, text=True, timeout=60, check=False)
                    gw_out = (gw_proc.stdout.strip() or gw_proc.stderr.strip())[:300]
                    if gw_proc.returncode == 0:
                        logger.info(
                            "OpenClaw Gateway RPC 个人微信通知已送达 (channel=%s, source=%s)",
                            route["channel"] or "default",
                            route["source"],
                        )
                        return NotifyResult(
                            sent=True,
                            channel=f"openclaw_gateway:{route['channel'] or 'default'}",
                            message=text,
                            detail=gw_out,
                            route=route,
                        )
                    cli_errors.append(
                        f"gateway_rpc({route['channel']}/{route['account'] or '-'}/{route['source']}) rc={gw_proc.returncode}: {gw_out}"
                    )
                except subprocess.TimeoutExpired:
                    cli_errors.append(
                        f"gateway_rpc({route['channel']}/{route['account'] or '-'}/{route['source']}) timeout(60s)"
                    )

                # 1b. 兜底回退到 `openclaw message send` 直连 CLI
                cmd = [openclaw_bin, "message", "send"]
                if route["channel"]:
                    cmd.extend(["--channel", route["channel"]])
                if route["account"]:
                    cmd.extend(["--account", route["account"]])
                cmd.extend(["--target", route["target"], "--message", text])

                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
                except subprocess.TimeoutExpired:
                    err_note = f"route({route['channel']}/{route['account'] or '-'}/{route['source']}) timeout(90s)"
                    cli_errors.append(err_note)
                    logger.warning("OpenClaw CLI 发送超时，尝试下一路由: %s", err_note)
                    continue
                out_combined = (proc.stdout.strip() or proc.stderr.strip())[:300]
                if proc.returncode == 0:
                    logger.info(
                        "OpenClaw 个人微信通知已送达 (channel=%s, source=%s)",
                        route["channel"] or "default",
                        route["source"],
                    )
                    return NotifyResult(
                        sent=True,
                        channel=f"openclaw_cli:{route['channel'] or 'default'}",
                        message=text,
                        detail=out_combined,
                        route=route,
                    )
                err_note = f"route({route['channel']}/{route['account'] or '-'}/{route['source']}) rc={proc.returncode}: {out_combined}"
                cli_errors.append(err_note)
                logger.warning("OpenClaw CLI 尝试未成功: %s", err_note)

        # 2. 备用本地 Webhook
        webhook_url = self.config.secrets.openclaw_webhook_url
        if not _is_placeholder(webhook_url):
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if not _is_placeholder(self.config.secrets.openclaw_webhook_token):
                headers["Authorization"] = f"Bearer {self.config.secrets.openclaw_webhook_token}"
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(webhook_url, headers=headers, json={"text": text})
                resp.raise_for_status()
            return NotifyResult(
                sent=True,
                channel="openclaw_webhook",
                message=text,
                detail=f"HTTP {resp.status_code}",
            )

        diag = (
            " | ".join(cli_errors)
            if cli_errors
            else (
                "openclaw CLI 未找到"
                if not openclaw_bin
                else "未在环境变量或 ~/.openclaw 会话中探测到个人微信 target（可在 /etc/zaocha2/secrets.env 设置 OPENCLAW_CHANNEL=openclaw-weixin 与 OPENCLAW_WECHAT_TARGET=<你的@im.wechat会话ID>）"
            )
        )
        return NotifyResult(
            sent=False,
            channel="unconfigured_or_failed",
            message=text,
            detail=diag,
        )
