#!/usr/bin/env bash
# 热乎的AI早茶 2.0 — Google Cloud Debian 13 (4GB RAM) 轻量部署与环境巡检脚本
# 原则：不修改/不重启现有 OpenClaw 与微信服务；不自动启用定时任务（须获明确授权后手动 enable）
set -euo pipefail

APP_DIR="/opt/zaocha2"
DATA_DIR="/var/lib/zaocha2"
ETC_DIR="/etc/zaocha2"

echo "=== [1/5] 检查服务器基础资源与 OpenClaw 共存状态（只读） ==="
uname -a
free -m
df -h /
if command -v openclaw >/dev/null 2>&1; then
  echo "OpenClaw CLI detected: $(command -v openclaw)"
  openclaw --version || true
  openclaw message --help 2>&1 | head -n 20 || true
else
  echo "WARNING: 未在 PATH 中检测到 openclaw CLI，请确认其安装路径"
fi

echo "=== [2/5] 安装中文字体与 Python venv 轻量依赖 ==="
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip fonts-noto-cjk

echo "=== [3/5] 初始化目录权限 ==="
sudo mkdir -p "${APP_DIR}" "${DATA_DIR}" "${ETC_DIR}"
sudo chown -R "$(id -u):$(id -g)" "${APP_DIR}" "${DATA_DIR}" "${ETC_DIR}"
chmod 750 "${DATA_DIR}"
chmod 700 "${ETC_DIR}"

echo "=== [4/5] 创建隔离虚拟环境并安装 zaocha2 ==="
python3 -m venv "${APP_DIR}/.venv"
"${APP_DIR}/.venv/bin/pip" install --quiet --upgrade pip
"${APP_DIR}/.venv/bin/pip" install --quiet -e "${APP_DIR}"

echo "=== [5/5] 安装 systemd 单元（默认保持 disabled，待验收授权后再启用） ==="
sudo cp "${APP_DIR}/systemd/zaocha2-daily.service" /etc/systemd/system/
sudo cp "${APP_DIR}/systemd/zaocha2-daily.timer" /etc/systemd/system/
sudo systemctl daemon-reload
systemd-analyze calendar "*-*-* 06:00:00 Asia/Shanghai" || true

echo ""
echo "部署完成！下一步（需明确授权后执行）："
echo "1. 配置 /etc/zaocha2/secrets.env 并执行 sudo chmod 600 /etc/zaocha2/secrets.env"
echo "2. 确认阿里云旧版公众号定时任务已停用，防止重复写入草稿箱"
echo "3. 获得授权后再执行: sudo systemctl enable --now zaocha2-daily.timer"
