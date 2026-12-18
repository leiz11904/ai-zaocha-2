# 热乎的AI早茶 2.0 (`ai-zaocha-2`)

面向 Google Cloud Debian 13（4GB 内存）全新开发的轻量、国内合规、爆款导向的全自动精品微信公众号生产系统。

## 每日选题与审稿

默认从完成合规、去重和一手取证的选题中选一篇主稿。原始评分至少 80 分，达到 90 分优先做独立专题。其余日期可附 0～3 条来自官方或开源发布渠道、评分至少 70 分的快讯。没有达标主稿就通知并跳过。配置见 [editorial_style.yaml](config/editorial_style.yaml)。

正式采集时，主编按 12 个候选标题策划，独立模型只看候选文本和主稿证据。正文先做格式与事实检查，再从标题兑现、导语、场景、限制和信息增量五方面复审。总分至少 80 分、每项至少 10 分，且实用句和限制句均能在原文找到才可生图。文字最多返工两次。

正文 AI 插图请求 4:5，官方原图保留比例。视觉复审按阅读顺序检查封面与每张正文图。标题、读者与图片复审使用既有 verification 模型和预算。交付目录中的 delivery_report.json 保留选题依据、评审、段落图位与费用。原有定时器、AI 标识、草稿回读和人工发布流程不变。

## 运营复盘

使用已有公众号数据，按每篇文章最新一行累计指标汇总最近 14 篇。导入时使用 UTF-8 CSV，列名为 draft_media_id、stat_date（YYYY-MM-DD）、title、topic_category、title_style、char_count、read_count、share_count、like_count、wow_count、completion_rate（0 到 1）、new_followers。每个日期和文章 ID 对应一个快照。不会自动抓取后台或根据少量样本直接改权重。

```bash
.venv/bin/zaocha2 --data-dir /var/lib/zaocha2 analytics --csv stats.csv
.venv/bin/zaocha2 --data-dir /var/lib/zaocha2 analytics
```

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
