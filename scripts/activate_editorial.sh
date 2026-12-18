#!/usr/bin/env bash
# Run from the existing editable checkout after fetching the reviewed commit.
set -euo pipefail
target=$(git rev-parse --verify "${1:?specify a reviewed commit}^{commit}")
base=$(git rev-parse HEAD)
cd "$(git rev-parse --show-toplevel)"
check_idle() {
    local state
    state=$(systemctl show -p ActiveState --value zaocha2-daily.service)
    case "$state" in
        inactive|failed) ;;
        *) echo "每日任务处于 $state 状态，未修改代码" >&2; exit 1 ;;
    esac
}
[ "$(git branch --show-current)" = main ] || { echo '当前分支不是 main，未修改代码' >&2; exit 1; }
git diff --quiet && git diff --cached --quiet || { echo '存在未提交修改，未更新' >&2; exit 1; }
git merge-base --is-ancestor "$base" "$target" || { echo '本地历史有分叉，未更新' >&2; exit 1; }
check_idle
py="$PWD/.venv/bin/python"
"$py" - <<'PY'
import sys
from pathlib import Path
import zaocha2
if sys.version_info < (3, 11) or Path(zaocha2.__file__).resolve().parent != Path.cwd() / "src/zaocha2":
    raise SystemExit("需要原项目的 Python 3.11+ 可编辑安装，未更新")
PY
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
git archive "$target" src config | tar -xf - -C "$stage"
PYTHONPATH="$stage/src" MPLCONFIGDIR="$stage/mpl" "$py" - "$stage" <<'PY'
from pathlib import Path
import sys
import feedparser
from zaocha2 import pipeline
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.llm_client import GeminiClient
from zaocha2.reader_review import review_images
root = Path(sys.argv[1]).resolve()
assert Path(pipeline.__file__).resolve().is_relative_to(root)
cfg = AppConfig.load(config_dir=root/"config", data_dir=root/"data")
db = Database(cfg.db_path)
p = pipeline.ProductionPipeline(cfg, db, GeminiClient(cfg, db, allow_paid_calls=False))
assert p.briefing_cfg["secondary_stories_max"] == 3 and not p.allow_live_upload
print("候选代码及配置检查通过")
PY
check_idle
[ "$(git rev-parse HEAD)" = "$base" ]
git merge --ff-only "$target"
echo "已更新 $base -> $target"
systemctl list-timers zaocha2-daily.timer --no-pager
