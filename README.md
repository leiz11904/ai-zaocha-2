# 热乎的AI早茶 2.0 (`ai-zaocha-2`)

面向 Google Cloud Debian 13（4GB 内存）全新开发的轻量、国内合规、爆款导向的全自动精品微信公众号生产系统。

## 核心特性

- **国内合规优先**：内置独立可版本化合规规则库 [`config/compliance_rules.yaml`](config/compliance_rules.yaml)，默认规避公共事务/时政/军事/荐股/越狱/传闻红线；严格落实 **GB 45438-2025** AI 生成内容显式角标 + PNG 隐式元数据双标识；代码层物理禁用自动发布与原创声明。
- **精品短文与科技杂志视觉**：每日默认围绕 1 个高价值 AI 热点产出 1 篇 500～800 字精品短文、10 选 1 标题竞争、1 张 `900×383` 封面 + 6～9 张正文插图（含 `matplotlib` 真实数据图表），通过程序化硬终审（宁缺毋滥，绝不降级输出）。
- **极致轻量与资源隔离**：纯 Python + SQLite (WAL) + `systemd timer` + 原生内联 HTML；空闲常驻内存 0 MB，运行期 `systemd` 硬限 `MemoryMax=300M`（实测离线全流程峰值 `VmHWM` ~108 MB），绝不影响同机 OpenClaw 与微信服务。
- **三重预算硬熔断与安全门禁**：单次调用 ≤ \$0.35、单篇 ≤ \$1.50、月度熔断 \$47.50（硬上限 \$50/月）；默认关闭付费 API 调用与真实草稿写入，需显式标志解锁。

## 快速验证（零费用离线）

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```

## Google Cloud Debian 13 部署

```bash
bash scripts/deploy_gcp_debian13.sh
```

> 启用 `systemd timer` 前请先完成密钥配置（`/etc/zaocha2/secrets.env`、`chmod 600`）、单篇实测验收，并确认阿里云旧版系统已停用。
