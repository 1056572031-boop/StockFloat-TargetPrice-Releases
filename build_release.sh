#!/usr/bin/env bash
# 实时股价 通用发版脚本（取代一次性的 build_v1262_dmg.sh）
#
# 用法（工程根目录）：
#     ./build_release.sh              # 打包 + 生成 DMG + 安装到 /Applications
#     ./build_release.sh --no-install # 只打包 + 生成 DMG，不动 /Applications
#     ./build_release.sh --local-only # 完整门禁 + DMG + 本机安装，不发布 OTA/源码
#     ./build_release.sh --prepare-only # 只制作当前源码候选 APP/DMG/ZIP/OTA，不安装、不上传
#     ./build_release.sh --publish-prepared # 使用已验候选，安装并发布，不重新生成资产
#
# 约定（用户 2026-09-02 明确要求，长期生效）：
#   **新程序默认安装到访达「应用程序」/Applications**，而不是桌面。
#   DMG、自动更新资产等桌面分发物统一输出到桌面的 Skyrocket 文件夹。
#
# 流程：
#   1) 从 sf_constants.APP_VERSION 读取版本号（唯一来源，不硬编码）
#   2) 上一轮 build/ dist/ 产物改名移走 → PyInstaller 打包 dist/Skyrocket.app
#   3) 组装 DMG 根（.app + /Applications 替身符号链接）→ hdiutil UDZO 压缩镜像
#   4) 安装到 /Applications：旧包先 mv 到工程内 build/ 作回退副本，再 cp 新包
#
# 为什么全用 mv 而不是 rm：
#   打包过程会批量删除旧产物（一次约 50 个文件），会触发安全删除的批量确认
#   拦截导致打包中断。把所有"清理"改成改名移走（旧产物送 /tmp 交给系统回收），
#   让 PyInstaller 每次都从空目录开始 —— 产品产物与回退包的清理一律不删除（锁记录等脚本私有控制文件除外），
#   脚本可无人值守跑完。
#
# 依赖：工程内 .venv（Python 3.14.10 + PyQt6 + PyInstaller），脚本自动使用。
set -euo pipefail

PROJ="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJ"

# BEGIN step_timing
# 发版链分步耗时：只观测，不参与任何判定，也不改变任何退出码。
# 为什么要有：这条链从候选到收口要几十分钟，日志里只有状态切换的时刻，没有每一步用了多久，
# "慢在哪一步"只能凭印象猜。每个 step_begin 先记下上一步的耗时；脚本无论正常结束还是中途退出，
# 都会打印一张表（EXIT 陷阱都经过 release_lock，由它调用 step_report）。
# 约束：不用数组（bash 3.2 在 set -u 下展开空数组会报未绑定变量）；步骤名里不能有竖线；
# 取时钟收在 step_tick 一处，测试里重写它就能构造精确的耗时，不靠真睡眠。
STEP_NAME=""
STEP_BEGAN=0
STEP_NOW=0
STEP_SUMMARY=""
step_tick() {
  STEP_NOW=$SECONDS
}
step_flush() {
  [ -n "$STEP_NAME" ] || return 0
  step_tick
  STEP_SUMMARY="${STEP_SUMMARY}${STEP_NAME}|$((STEP_NOW - STEP_BEGAN))"$'\n'
  STEP_NAME=""
  return 0
}
step_begin() {
  step_flush
  step_tick
  STEP_NAME="$1"
  STEP_BEGAN=$STEP_NOW
  return 0
}
step_report() {
  step_flush
  [ -n "$STEP_SUMMARY" ] || return 0
  step_tick
  echo "== 发版链分步耗时（只观测，不参与判定；自脚本启动共 ${STEP_NOW}s）=="
  printf '%s' "$STEP_SUMMARY" | while IFS='|' read -r step_label step_secs; do
    [ -n "$step_label" ] || continue
    printf '   %5ss  %s\n' "$step_secs" "$step_label"
  done
  STEP_SUMMARY=""
  return 0
}
# END step_timing

# 单项目原子并发锁：mkdir 具备原子占位语义；退出时仅移除自身锁目录。
LOCK_DIR="$PROJ/.build_release_targetprice.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  LOCK_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [ -n "$LOCK_PID" ] && kill -0 "$LOCK_PID" 2>/dev/null; then
    echo "!! 目标价版已有发版任务运行中：$LOCK_DIR (pid=$LOCK_PID)" >&2
    exit 1
  fi
  echo "!! 发现陈旧发版锁，确认没有活动进程后自动回收：$LOCK_DIR" >&2
  if [ -f "$LOCK_DIR/pid" ] && [ ! -L "$LOCK_DIR/pid" ]; then
    case "$LOCK_PID" in
      ''|*[!0-9]*) echo "!! 锁 PID 无效，保留现场，拒绝自动回收" >&2; exit 1 ;;
    esac
    rm "$LOCK_DIR/pid"
  fi
  rmdir "$LOCK_DIR" 2>/dev/null || { echo "!! 无法回收陈旧发版锁" >&2; exit 1; }
  mkdir "$LOCK_DIR"
fi
printf '%s\n' "$$" > "$LOCK_DIR/pid"
SESSION_LOCK_PID=""
SESSION_LOCK_STARTED=""
release_session_cleanup() {
  [ -n "$SESSION_LOCK_PID" ] || return 0
  "$VENV_PY" tools/release_session.py stop-helper --pid "$SESSION_LOCK_PID" \
    --started-at "$SESSION_LOCK_STARTED" --root "$PROJ" --state "$RELEASE_STATE" || true
  wait "$SESSION_LOCK_PID" 2>/dev/null || true
  SESSION_LOCK_PID=""
  SESSION_LOCK_STARTED=""
}
release_lock() {
  # 所有 EXIT 陷阱都会经过这里，所以中途失败时也能看到已完成各步与失败那一步的耗时。
  step_report || true
  release_session_cleanup
  if [ -f "$LOCK_DIR/pid" ] && [ ! -L "$LOCK_DIR/pid" ] \
    && [ "$(cat "$LOCK_DIR/pid")" = "$$" ]; then
    rm "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  fi
}

# hdiutil 会偶发先报 busy，第二次 detach 才成功；两次都失败则保留挂载点，
# 让下一次重试和人工诊断都能看见现场，绝不假装已经卸载。
detach_dmg_or_fail() {
  local mountpoint="$1"
  local attempt=0
  while [ "$attempt" -lt 2 ]; do
    if hdiutil detach -force "$mountpoint" >/dev/null 2>&1; then
      return 0
    fi
    attempt=$((attempt + 1))
  done
  echo "!! DMG 卸载两次失败，挂载点保留在 ${mountpoint}；请处理后再重试" >&2
  return 1
}

trap release_lock EXIT

DO_INSTALL=1
DO_BUILD=1
SKIP_TESTS=0
LOCAL_ONLY=0
PREPARE_ONLY=0
USE_PREPARED=0
for arg in "$@"; do
  case "$arg" in
    --no-install) DO_INSTALL=0 ;;
    --local-only) LOCAL_ONLY=1 ;;
    --prepare-only) PREPARE_ONLY=1; DO_INSTALL=0 ;;
    --publish-prepared) USE_PREPARED=1 ;;
    # 跳过 PyInstaller，只重做 DMG + 安装（dist/ 已有产物时用，便于重试 DMG 阶段）
    --skip-build) DO_BUILD=0 ;;
    # 跳过回归关卡（唯一用途：拿同一份代码重做 DMG/OTA 的应急重试）
    --skip-tests) SKIP_TESTS=1 ;;
    *)
      echo "!! 未知参数：$arg" >&2
      echo "用法：$0 [--no-install] [--local-only] [--prepare-only] [--publish-prepared] [--skip-build] [--skip-tests]" >&2
      exit 2
      ;;
  esac
done

if [ "$USE_PREPARED" -eq 1 ] && { [ "$PREPARE_ONLY" -eq 1 ] || [ "$SKIP_TESTS" -eq 1 ] || [ "$LOCAL_ONLY" -eq 1 ]; }; then
  echo "!! --publish-prepared 不可混用候选生成、本机模式或跳过测试；已有候选只能核验后发布" >&2
  exit 2
fi
if [ "$PREPARE_ONLY" -eq 1 ] && [ "$LOCAL_ONLY" -eq 1 ]; then
  echo "!! --prepare-only 与 --local-only 不能同时使用" >&2
  exit 2
fi

# 已准备候选只做发布前核验和不可逆发布，不重新打包同一份源码。
if [ "$USE_PREPARED" -eq 1 ] && [ "$SKIP_TESTS" -eq 0 ]; then
  DO_BUILD=0
fi

PUBLIC_REGRESSION="${SF_PUBLIC_REGRESSION:-0}"
if [ "$PUBLIC_REGRESSION" = "1" ]; then
  echo "!! SF_PUBLIC_REGRESSION=1 仅用于公开源码回归，不具备发布资格；build_release.sh 拒绝运行。" >&2
  exit 2
fi
VENV_PY="$PROJ/.venv/bin/python3"
# v1.4.55 全局改名：产物与安装路径都是 Skyrocket.app
APP_NAME="Skyrocket"
APP_BUNDLE="$APP_NAME.app"
INSTALL_DIR="/Applications/$APP_BUNDLE"
DMG_NAME="$APP_NAME"
DESKTOP_OUTPUT_DIR="$HOME/Desktop/Skyrocket"
if [ ! -x "$VENV_PY" ]; then
  echo "!! 未找到工程内虚拟环境解释器：$VENV_PY" >&2
  echo "!! 请先重建 .venv（Python 3.14.10），依赖见 requirements.txt" >&2
  exit 1
fi

# 质量记录是发布资格的输入，不应等到 3.75 的昂贵产物核验之后才发现缺失。
# 发布重试必须显式绑定本轮同源记录；只允许复用已固定候选，不允许用旧记录冒充。
VERSION="$("$VENV_PY" -c "import sf_constants as c; print(c.APP_VERSION)")"
echo "== 版本号: v$VERSION =="
RELEASE_STATE="${SF_RELEASE_STATE:-$PROJ/build/release-state-v${VERSION}.json}"
RELEASE_EVIDENCE_DIR="$(dirname "$RELEASE_STATE")"
RELEASE_ANCHOR="$RELEASE_EVIDENCE_DIR/release-anchor.json"
SNAPSHOT_RECEIPT="$RELEASE_EVIDENCE_DIR/public-snapshot-receipt-v${VERSION}.json"
RELEASE_REPORT="$RELEASE_STATE.report.json"
step_begin "质量记录与发布基线校验"
QUALITY_RECORD="${SF_QUALITY_RECORD:-}"
if [ -z "$QUALITY_RECORD" ]; then
  echo "!! 缺少 SF_QUALITY_RECORD：请绑定本轮质量记录后再发布" >&2
  echo "   示例：SF_QUALITY_RECORD=\"$PROJ/build/quality-v${VERSION:-候选版本}.json\" ./build_release.sh --publish-prepared" >&2
  exit 1
fi
if [ ! -f "$QUALITY_RECORD" ]; then
  echo "!! SF_QUALITY_RECORD 不是文件：$QUALITY_RECORD" >&2
  exit 1
fi
"$VENV_PY" tools/quality_evidence.py validate "$QUALITY_RECORD" \
  || { echo "!! SF_QUALITY_RECORD 结构无效，未进入发布前置核验" >&2; exit 1; }

# 3.9 诊断覆盖闸门要的发布基线也在这里先查，不等到圆角、二进制兼容和首装路线三道昂贵核验之后。
# 区间必须由真实发布基线给定，不许按版本号推断。实测（v1.4.101 之后一轮）：同一条命令
# 不给基线退 1、点名一个本轮根本没碰的模块；给上一版发布头退 0 —— 红的是尺子量错了
# 目标，不是代码。只靠人在文档里记得 export，等于这道关迟早自己说谎（同 S7-② 那一族）。
# 2026-10-27 起闸门工具自己也不再推断：不给 --range 或 --baseline 就退 2 拒答，所以这里的
# 检查只是把同一件事提前到昂贵核验之前，提示文字要与工具的说法一致。
if [ -z "${SF_RELEASE_BASELINE:-}" ]; then
  echo "!! 3.9 拒绝下结论：没有 SF_RELEASE_BASELINE。诊断覆盖闸门不给发布基线就拒答（退出码 2）," >&2
  echo "   版本号不能替代真实区间，否则上一版已经发出去的改动会被算进「本轮」。请先 export SF_RELEASE_BASELINE=<上一版发布头>," >&2
  echo "   取法：outputs/release-candidates/v<上一版>/post_release.json 里的 release_source.head" >&2
  exit 1
fi

# 2026-11-27：质量记录与真实发布基线已经先完成结构校验；从这里开始创建本轮 source_open
# 状态和 immutable anchor。它位于前置核验/公开快照之前，使失败 receipt 能绑定本轮身份；
# local-only 不创建发布状态，publish-prepared 复用既有候选状态。
# 候选在公开快照后、冻结前失败时，状态会停在 source_qualified；同源重试必须保留它，
# 不能再调用只接受 source_open 的 prepare-open 覆盖或拒绝该状态。
if [ "$LOCAL_ONLY" -eq 0 ] && [ "$USE_PREPARED" -eq 0 ] && [ -f "$RELEASE_STATE" ] \
  && "$VENV_PY" tools/release_state.py validate --root "$PROJ" --state "$RELEASE_STATE" --stage source_qualified >/dev/null; then
  echo "== 复用同源 source_qualified 候选状态，继续冻结候选 =="
elif [ "$LOCAL_ONLY" -eq 0 ] && [ "$USE_PREPARED" -eq 0 ]; then
  "$VENV_PY" tools/release_state.py prepare-open --root "$PROJ" --state "$RELEASE_STATE" \
    --version "$VERSION" --baseline "$SF_RELEASE_BASELINE" \
    || { echo "!! 本轮发布 anchor/state 初始化失败，拒绝进入前置核验" >&2; exit 1; }
fi
if [ "$LOCAL_ONLY" -eq 0 ]; then
  "$VENV_PY" tools/release_session.py hold-lock --root "$PROJ" --state "$RELEASE_STATE" >/tmp/skyrocket-release-session.$$.log 2>&1 &
  SESSION_LOCK_PID=$!
  # `ps -o lstart=` 的前导空格需要去掉，但日期为个位数时 Dec 和日号之间的双空格
  # 必须保留；否则 stop-helper 的逐字身份核验拒绝停止 helper，EXIT trap 随后的 wait 会永久卡住发布。
  SESSION_LOCK_STARTED="$(ps -p "$SESSION_LOCK_PID" -o lstart= 2>/dev/null | "$VENV_PY" -c 'import sys; print(sys.stdin.read().strip())')"
  sleep 0.1
  if ! kill -0 "$SESSION_LOCK_PID" 2>/dev/null || [ -z "$SESSION_LOCK_STARTED" ]; then
    cat "/tmp/skyrocket-release-session.$$.log" >&2 || true
    echo "!! 无法取得本轮 anchor session lock，拒绝继续" >&2
    exit 1
  fi
fi

# These checks are read-only and independent. Run them together so a normal
# release does not pay independent startup/scan costs back-to-back. Each
# result is still collected and every failure blocks the release.
if [ "$LOCAL_ONLY" -eq 1 ]; then
  export SF_LOCAL_ONLY=1
else
  unset SF_LOCAL_ONLY
fi
if [ "$LOCAL_ONLY" -eq 1 ]; then
  "$VENV_PY" tools/render_install_guide.py --local-only \
    || { echo "!! 本机版安装说明渲染失败，拒绝打包" >&2; exit 1; }
fi
PRECHECK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/skyrocket-release-precheck.XXXXXX")"
cleanup_prechecks() {
  [ -d "$PRECHECK_DIR" ] || return 0
  mv "$PRECHECK_DIR" "${TMPDIR:-/tmp}/skyrocket-release-precheck-finished.$$.${RANDOM}" 2>/dev/null || true
}
trap 'cleanup_prechecks; release_lock' EXIT
step_begin "前置核验（签名/公开文档/公开历史/公开树，并行）"
echo "== 发版前置核验：固定签名 / 公开文档 / 既有公开历史 / 公开树（并行）=="
"$VENV_PY" tools/stable_signing.py preflight >"$PRECHECK_DIR/signing.log" 2>&1 &
PRECHECK_SIGNING=$!
"$VENV_PY" tools/public_docs_check.py >"$PRECHECK_DIR/docs.log" 2>&1 &
PRECHECK_DOCS=$!
if [ "$LOCAL_ONLY" -eq 0 ]; then
  "$VENV_PY" tools/public_release.py --audit-public-history >"$PRECHECK_DIR/history.log" 2>&1 &
  PRECHECK_HISTORY=$!
else
  printf '%s\n' 'local-only: no public history/network preflight requested' >"$PRECHECK_DIR/history.log"
  PRECHECK_HISTORY=0
fi
# 公开导出审计只读：不带 --publish 时只把已提交的树导进 build/ 并扫一遍，不提交、不推送、不上传。
# 所以 --prepare-only 也要跑：v1.4.105 的公开源码审计到发布阶段才拒绝（示例邮箱写进了一条注释），
# 那时候候选已经冻结，只能退役整个候选再重做，白白多花一轮完整回归与打包。
"$VENV_PY" tools/public_release.py >"$PRECHECK_DIR/public.log" 2>&1 &
PRECHECK_PUBLIC=$!
PRECHECK_FAILED=0
wait "$PRECHECK_SIGNING" || PRECHECK_FAILED=1
wait "$PRECHECK_DOCS" || PRECHECK_FAILED=1
if [ "$PRECHECK_HISTORY" -ne 0 ]; then
  wait "$PRECHECK_HISTORY" || PRECHECK_FAILED=1
fi
wait "$PRECHECK_PUBLIC" || PRECHECK_FAILED=1
for precheck_log in "$PRECHECK_DIR"/*.log; do
  cat "$precheck_log"
done
if [ "$PRECHECK_FAILED" -ne 0 ]; then
  echo "!! 发版前置核验未通过，未移动旧产物" >&2
  exit 1
fi
if [ "$LOCAL_ONLY" -eq 1 ]; then
  "$VENV_PY" tools/render_install_guide.py --local-only --check \
    || { echo "!! 本机版安装说明未同源或误写线上下载，拒绝打包" >&2; exit 1; }
elif grep -q '本构建仅用于本机覆盖安装' "$PROJ/README.md"; then
  echo "!! 当前文档标为本机版；公开发版须先更新 README 并重渲染完整安装说明" >&2
  exit 1
fi

# ---- 0-) 公开快照回归（用户 2026-11-05 要求；v1.4.111 事故）----
# 公开 CI 跑的是脱敏后的公开快照，不是开发树。开发树里全绿的测试，到了快照里可能读不到被丢弃的
# 内部文件而变红（v1.4.102、v1.4.104、v1.4.111 三次，成因各不相同），而公开 CI 排在发布之后：
# 发布撤不回，只能再发一版。这里把同一口径的回归提前到所有不可逆动作之前：导出快照副本，
# 在副本里按公开 CI 的环境跑一整轮 run_tests.sh；红了就中止，不移动任何产物。
# 只导出和本地运行，不提交到公开仓库、不推送、不上传（见 tools/public_release.py 的 regress_snapshot）。
# 不跑的三种情况：本机模式不发公开快照；--publish-prepared 的候选在 --prepare-only 时已经跑过，
# 发布阶段只核验不重做；--skip-tests 是“同一份代码重做 DMG/OTA”，回归关卡本身也被跳过。
if [ "$LOCAL_ONLY" -eq 0 ] && [ "$USE_PREPARED" -eq 0 ] && [ "$SKIP_TESTS" -eq 0 ]; then
  step_begin "0- 公开快照回归（导出快照副本里跑完整回归）"
  "$VENV_PY" tools/public_release.py --regress-snapshot \
    --snapshot-anchor "${RELEASE_ANCHOR:-$PROJ/build/release-anchor.json}" \
    --evidence-out "${SNAPSHOT_RECEIPT:-$PROJ/build/public-snapshot-receipt-v${VERSION}.json}" || {
    echo "!! 公开快照回归未通过 —— 中止发版（公开 CI 会同样变红）；未移动旧产物" >&2
    echo "!!   若上面写的是「检测到正在运行的正式版」：先退出 Skyrocket 再重跑。" >&2
    exit 1; }
fi

# ---- 0) 回归关卡（v1.4.59 起，S7-②）----
# 为什么要把它做成打包前的第一件事，而不是文档里的一句「发版前先跑回归」：
# 30 轮走查实测 build_release.sh 从未调用过 run_tests.sh / static_gate —— 所有产物核验
# 都排在打包之后，而它做的每一步都不可逆（覆盖桌面 DMG、替换 /Applications、把线上 OTA
# 清单指针切到这一版）。「记得跑回归」这件事从来没有被强制执行过一次，所以它迟早不发生。
# 现在的行为：时间戳与当前代码同源就直接过（不重跑，省两分钟）；不可用就自动补跑一整轮
# 回归，红则中止发版。只有显式 --skip-tests 才跳过，且大声打印 WARNING。
# 判据实现见 tools/gate_stamp.py（内容指纹而非 HEAD，带 11 项变异自检）。
step_begin "0 回归关卡（核验时间戳，不同源则补跑整轮）"
GATE_STAMP_VALID=0
if [ "$SKIP_TESTS" -eq 1 ]; then
  echo "!! WARNING: --skip-tests 生效 —— 本轮**没有**核验回归关卡，直接进打包。" >&2
  echo "!!          这个开关只用于同一份代码重做 DMG/OTA；改了代码还用它，等于回到 S7-②。" >&2
elif "$VENV_PY" tools/gate_stamp.py check \
  && "$VENV_PY" tools/coverage_provenance.py check; then
  GATE_STAMP_VALID=1
else
  echo "== 关卡时间戳不可用：先补跑 ./run_tests.sh（约 2 分钟）=="
  # 2026-11-02 走查 F-J-04：补跑前先洗掉 run_tests.sh 的探针短路开关（取到就 exit 0、零用例），
  # 免得环境里残留一个，这一步把“没跑回归”当成“补跑成功”。
  env -u SF_GUARD_PROBE -u SF_LOCK_PROBE -u SF_LOCK_PROBE_DIR ./run_tests.sh || {
    echo "!! 回归关卡未过 —— 中止发版（不覆盖桌面 DMG、不动 /Applications、不切 OTA）" >&2
    echo "!!   若上面写的是「检测到正在运行的正式版」：先退出 Skyrocket 再重跑。" >&2
    exit 1; }
  # 退出码 0 不代表落下了完整回归的关卡戳和覆盖率凭据，所有发版路径都必须复验。
  "$VENV_PY" tools/gate_stamp.py check \
    && "$VENV_PY" tools/coverage_provenance.py check \
    || {
      echo "!! 补跑 run_tests.sh 退出码为 0，但关卡时间戳/覆盖率回执仍不可用 —— 中止发版" >&2
      echo "!!   常见原因：环境里设了 SF_SKIP_COVERAGE / SF_RANDOM_ORDER（这两档不落戳）。" >&2
      exit 1; }
  GATE_STAMP_VALID=1
fi

# ---- 1) 版本号与发布状态收口 ----
step_begin "1 版本号与发布状态初始化"
if [ "$LOCAL_ONLY" -eq 0 ]; then
  release_summary() {
    local result=$?
    trap - EXIT
    if [ -f "$RELEASE_STATE" ]; then
      if ! "$VENV_PY" tools/release_state.py report --state "$RELEASE_STATE" \
        --out "$RELEASE_REPORT" --quality "$QUALITY_RECORD"; then
        echo "!! 发布总报告生成失败，不能报告完整交付" >&2
        [ "$result" -ne 0 ] || result=1
      fi
    fi
    cleanup_prechecks
    release_lock
    exit "$result"
  }
  trap release_summary EXIT
if [ "$LOCAL_ONLY" -eq 0 ] && [ "$USE_PREPARED" -eq 0 ]; then
  "$VENV_PY" tools/release_state.py prepare-source --state "$RELEASE_STATE" --version "$VERSION" \
    --snapshot-receipt "${SNAPSHOT_RECEIPT:-$PROJ/build/public-snapshot-receipt-v${VERSION}.json}"
elif [ "$LOCAL_ONLY" -eq 0 ]; then
  "$VENV_PY" tools/release_state.py validate-frozen --root "$PROJ" --state "$RELEASE_STATE" --stage candidate_ready
fi
fi

# ---- 2) 上一轮产物改名移走（避免 PyInstaller 批量删除触发拦截）----
step_begin "2 移走上一轮产物并清扫临时副本"
STAMP="$(date +%Y%m%d_%H%M%S)"
PREV="$PROJ/build/_prev"
PREV_TMP="/tmp/sf_prev_targetprice_${STAMP}_$$"
mkdir -p "$PROJ/build"
if [ "$DO_BUILD" -eq 1 ]; then
  # 只在真正要重新打包时才搬走上一轮产物（--skip-build 时 dist/ 是输入，必须保留）
  if [ -e "$PREV" ]; then
    # 再上一轮的产物送系统临时目录（macOS 自动回收）
    mv "$PREV" "$PREV_TMP"
    # 2026-09-22 崩溃复盘：_prev 里含 dist/ 与 dmg_root_*/ 的完整「实时股价-目标价版.app」，
    # 落入 /tmp 后仍可被双击或被系统重新拉起，旧副本在 Qt 导入期 SIGSEGV，
    # 用户看到的就是"程序意外退出"。整体改名去掉 .app 后缀，
    # LaunchServices 即不再把这些目录当应用包（-depth 保证先处理内层再动外层）。
    find "$PREV_TMP" -depth -name "*.app" -exec sh -c 'mv "$1" "$1.stale"' _ {} \; 2>/dev/null || true
  fi
  mkdir -p "$PREV"
  [ -d "$PROJ/build/StockFloat" ] && mv "$PROJ/build/StockFloat" "$PREV/StockFloat"
  [ -d "$PROJ/build/dmg_root" ] && mv "$PROJ/build/dmg_root" "$PREV/dmg_root"
  [ -d "$PROJ/dist" ] && mv "$PROJ/dist" "$PREV/dist"
  true  # mv 短路保护：上面的 [ -d ] && mv 在目录不存在时返回 1
fi

# ---- 2.5) 临时目录残留副本清扫（v1.4.5 守卫管不到 ≤1.4.4 的旧副本，只能改名）----
# 2026-09-22 / 09-23 两份"程序意外退出"报告（均为 v1.3.97）的崩溃路径都是
# /private/tmp/*/实时股价-目标价版.app：历史 OTA 验证（如 /tmp/ota14xx）与发版移走
# 的产物里留有完整可启动副本，被系统重新拉起后在 PyQt6 导入期 SIGSEGV。
# 上面第 2 步只处理本轮 _prev，这里把临时目录里所有本程序的可启动副本一并中性化。
# 只改名不删除、只认本程序 bundle id，失败不阻断发版。
"$VENV_PY" tools/sweep_temp_apps.py --apply --exclude "$PROJ" 2>&1 | tail -8 \
  || echo "   （临时目录清扫未完成，不影响本次发版）" >&2

# ---- 3) PyInstaller 打包 ----
step_begin "3 PyInstaller 打包、固定签名与版本闸门"
if [ "$DO_BUILD" -eq 1 ]; then
  echo "== PyInstaller 打包 StockFloat.spec =="
  # 不要加 --clean：它删缓存同样会触发批量删除拦截。
  "$VENV_PY" -m PyInstaller StockFloat.spec --noconfirm >/tmp/sf_targetprice_pyinstaller.log 2>&1 \
    || { echo "!! 打包失败，日志：/tmp/sf_targetprice_pyinstaller.log" >&2; tail -40 /tmp/sf_targetprice_pyinstaller.log >&2; exit 1; }
fi
if [ ! -d "$PROJ/dist/$APP_BUNDLE" ]; then
  echo "!! 未找到产物 dist/${APP_BUNDLE}（请先完整构建，或去掉 --skip-build）" >&2
  exit 1
fi
echo "   产物: dist/$APP_BUNDLE ($(du -sh "$PROJ/dist/$APP_BUNDLE" | cut -f1))"

# Keep the same certificate-pinned designated requirement across releases.
# An existing --skip-build artifact must already have that identity; do not
# silently re-sign an old app or permit an ad-hoc fallback.
if [ "$DO_BUILD" -eq 1 ]; then
  "$VENV_PY" tools/stable_signing.py sign --app "$PROJ/dist/$APP_BUNDLE" \
    || { echo "!! 固定签名失败，拒绝生成 DMG、安装或发布 OTA" >&2; exit 1; }
fi
"$VENV_PY" tools/stable_signing.py check --app "$PROJ/dist/$APP_BUNDLE" \
  || { echo "!! 应用签名身份已变化，不能保证升级保留授权，拒绝发布" >&2; exit 1; }

# ---- 3.5) 版本闸门：dist/ 内 .app 的打包版本必须 == APP_VERSION ----
# v1.2.95 第8轮走查：--skip-build 时 dist/ 是上一轮残留产物，若来自旧版本却仍被
# DMG+安装，会发出"版本号对、内容旧"的安装包且零报错。此闸门在 DMG 之前硬拦：
# 版本不符直接中止，要求走完整构建。完整构建（刚打出来的包）版本必然一致，不受影响。
if ! "$VENV_PY" tools/dist_version_check.py "$PROJ/dist/$APP_BUNDLE" "$VERSION"; then
  echo "!! 版本闸门未过：dist/$APP_BUNDLE 的打包版本与 sf_constants.APP_VERSION(v$VERSION) 不一致" >&2
  echo "!! 请去掉 --skip-build 重新完整构建，避免把陈旧产物当新版发出去" >&2
  exit 1
fi

# ---- 3.6) 产物核验三件套（必须在 DMG / 安装 / OTA 之前，因为那三步不可逆）----
# 为什么三件都要、且都要**硬拦**：v1.4.30 之前 build_release.sh 从头到尾
# 没有调用过任何产物核验 —— tools/verify_dmg_pyz.py 写得再好，没人跑就等于没有。
# 而这三件各守一类"源码全绿也漏出去"的缺陷：
#   ① release_feature_check：本轮改动是否真的进了包（特征清单没填/还是上一轮的
#      版本号 → 直接拒绝出包；防"每次无脑 PASS"的核验器）；
#   ② bundle_closure_check：代码 import 的模块包内齐不齐（v1.3.74 漏 _cffi_backend
#      让已安装程序点「检查更新」就中断，那类问题至今没有自动校验）；
#   ③ smoke_frozen_app：把产物真起一次、等首帧、再干净退出（v1.4.18 下载完退出
#      必崩 rc=139、以及"双击没反应一行日志都不写"的缺插件类故障）。
# 想跳过请显式改脚本并说明理由：这里刻意不提供 --skip 开关。
step_begin "3.6 产物核验（特征/import 闭包/真产物冒烟）"
echo "== 3.6 产物核验：本轮特征 / import 闭包 / 真产物冒烟 =="
"$VENV_PY" tools/release_feature_check.py "$PROJ/dist/$APP_BUNDLE" \
  || { echo "!! 本轮产物特征核验未过：不要把证明不了本次改动的包发出去" >&2; exit 1; }
"$VENV_PY" tools/bundle_closure_check.py "$PROJ/dist/$APP_BUNDLE" \
  || { echo "!! 打包 import 闭包不完整：把缺的模块加进 StockFloat.spec 的 hiddenimports 重打包" >&2; exit 1; }
"$VENV_PY" tools/smoke_frozen_app.py "$PROJ/dist/$APP_BUNDLE" --timeout 30 \
  || { echo "!! 真产物冒烟未过：产物起不来/没画首帧/退出链炸，别发" >&2; exit 1; }
echo "   产物核验三件套全部通过"

# ---- 3.65) Permanent card-corner gate (2026-10-15) ----
# Always runs, including --skip-tests/--skip-build retries; keep it before DMG/install/OTA.
step_begin "3.65 卡片圆角（含重试）"
echo "== 3.65 卡片圆角：像素矩阵 / 包内几何同源 / 原生四角与交互走查 =="
CARD_OK=0
for card_attempt in 1 2 3; do
  CARD_OUT="$PROJ/build/card-corners-v$VERSION-attempt-$card_attempt"
  if "$VENV_PY" tools/verify_card_corners.py --app "$PROJ/dist/$APP_BUNDLE" --native --out "$CARD_OUT"; then
    CARD_OK=1
    break
  fi
  [ "$card_attempt" -lt 3 ] && sleep 2
done
[ "$CARD_OK" -eq 1 ] || { echo "!! 卡片圆角门禁未过：三次独立采集均失败，拒绝发布" >&2; exit 1; }

# ---- 3.7) 逃逸复盘闸门（2026-10-09 起，进 DMG / 安装 / OTA 之前）----
# 为什么放这里：负责人定的进度指标只有两个 —— 线上逃逸数、平均定位时长。要让它们真的
# 能下降，唯一可靠的办法是把「逃逸复盘」做成出包的前置条件，而不是靠人记得去做：
#   · 台账 tools/escapes_ledger.json 里没有本号的复盘声明 → 拒发（口头报数不算）；
#   · 本轮发现/收口的线上逃逸没登记「补了哪道防线」→ 拒发（防线没补，下轮还会再来一条）；
#   · 条目既没有定位时刻、也没写「为什么记不到」→ 拒发（null 必须带理由，不许回填估算）。
# 演练请指向临时副本：tools/quality_trend.py --ledger /tmp/x.json --open ...，
# 别把假缺陷写进唯一数据源（本轮真实踩过，已把这条写成 --self-test 的断言）。
# 填法：tools/quality_trend.py --round "$VERSION" --escapes N --defense "防线落点"
#       本轮 0 逃逸也要明写 --escapes 0 --zero-reason "为什么是 0"
step_begin "3.7 逃逸复盘"
echo "== 3.7 逃逸复盘：台账自洽 + 本轮复盘声明 =="
# quality_trend's mutation tests are already part of the full regression suite.
# When the content-fingerprint gate is valid, running them again here only
# starts another interpreter and repeats the same read-only work. Keep the
# direct check for --skip-tests retries, where the regression proof is absent.
if [ "$GATE_STAMP_VALID" -eq 0 ]; then
  "$VENV_PY" tools/quality_trend.py --self-test \
    || { echo "!! 复盘闸门没过自己的变异自检：它现在可能是一条永不失败的检查" >&2; exit 1; }
else
  echo "   quality_trend 自检已由同源 run_tests.sh 覆盖，跳过重复执行"
fi
"$VENV_PY" tools/quality_trend.py --gate "$VERSION" \
  || { echo "!! 逃逸复盘未收口：先写本轮复盘声明与防线落点，再出包" >&2; exit 1; }

# ---- 3.75) Real binary compatibility, before DMG/install/OTA ----
step_begin "3.75 二进制与 Qt 运行库兼容"
echo "== 3.75 macOS 26/27 二进制与 Qt 运行库兼容核验 =="
"$VENV_PY" tools/verify_macos_compat.py "$PROJ/dist/$APP_BUNDLE" --runtime \
  || { echo "!! 包内系统门槛、架构或依赖不兼容，拒绝发布" >&2; exit 1; }

# 记录结构已在最早的只读前置阶段校验；这里保留阶段说明，正式资格仍需等
# APP、DMG、ZIP 和 OTA 清单全部固定后执行 qualify。

# ---- 3.8) 首装与更新路线核验（v1.4.58 起）----
# 为什么值得为它多花两分钟：对外那句「装完第一次就能打开」一直没有机器判据，只靠人
# 照指引走一遍。这条闸门把判据换成可观测事实（装完那个 bundle 上有没有来历标签、
# 更新助手停在哪一步）。它第一次跑就抓到一处真实缺陷：v1.4.55 改名时漏改
# updater/update_helper.sh 的包内顶层名，装机版助手对线上 1.4.57 资产必失败
# archive_layout_invalid —— 也就是改名之后自动更新从未成功过，而全量回归一直是绿的。
step_begin "3.8 首装与更新路线"
echo "== 3.8 首装路线：curl 零放行 / DMG 双击 / 助手认两代包名 =="
"$VENV_PY" tools/verify_install_paths.py \
  || { echo "!! 安装路线核验未过：照指引装完仍会被拦，或助手认不出本轮包名" >&2; exit 1; }
# ⚠ 安装说明的渲染**不在这里**，在第 6.2 步（OTA 发布之后）。原因见那里的注释。

# ---- 3.9) 诊断覆盖闸门（2026-10-13 起，负责人口径："每次发版都必须检查"）----
# 为什么要进链而不是写文档：40 版逐版对账（outputs/诊断导出逐版核查-v1.4.27至v1.4.66-2026-10-12.md）
# 的结论是 39 个实发版本里 29 个引入了当时远程读不出来的状态，而全量回归两年全绿 ——
# "本轮改动有没有对应地补进诊断包"这件事从来没被任何关卡看过，所以它迟早不发生。
# 判据三档：curated（导出面符号闭包读得到）／auto（sf_diag 按命名约定自动采走）／
# 在 diag_coverage.txt 当前版本段留一行 skip 理由。三档都不沾又没申报 → 拒绝出包。
# 排在 DMG / 安装 / OTA 之前：那三步都不可逆（同 3.6 的理由）。
step_begin "3.9 诊断覆盖"
echo "== 3.9 诊断覆盖：本轮改过的模块，包里要么有现场、要么有写得出来的理由 =="
# 发布基线 SF_RELEASE_BASELINE 的必填检查在脚本前部（质量记录校验之后）。
"$VENV_PY" tools/diag_coverage_check.py --version "$VERSION" --baseline "$SF_RELEASE_BASELINE" \
  || { echo "!! 诊断覆盖核对未过：本轮改的模块在诊断包里既没有现场、也没有申报理由" >&2; exit 1; }

# ---- 4) DMG ----
step_begin "4 DMG（组装、压缩、挂载复验）"
if [ "$USE_PREPARED" -eq 1 ]; then
  DESKTOP_DMG="$DESKTOP_OUTPUT_DIR/${DMG_NAME}-V${VERSION}.dmg"
  DMG_OUT="$PROJ/build/${DMG_NAME}-V${VERSION}.dmg"
  [ -f "$DMG_OUT" ] || { echo "!! 缺少已准备 DMG：$DMG_OUT" >&2; exit 1; }
  "$VENV_PY" tools/verify_install_paths.py --prepared-dmg "$DMG_OUT" \
    || { echo "!! 已准备 DMG 的卷内结构、安装器外观或安装路线核验未过，拒绝继续发布" >&2; exit 1; }
  echo "== 使用已准备 DMG（已重新挂载并完成卷内安装复验）=="
else
DESKTOP_DMG="$DESKTOP_OUTPUT_DIR/${DMG_NAME}-V${VERSION}.dmg"
DMG_ROOT="$PROJ/build/dmg_root"
DMG_OUT="$PROJ/build/${DMG_NAME}-V${VERSION}.dmg"
mkdir -p "$DMG_ROOT"
  cp -R "$PROJ/dist/$APP_BUNDLE" "$DMG_ROOT/"
ln -sfn /Applications "$DMG_ROOT/Applications"
# 双击安装脚本放进 DMG 根（v1.4.58 起）。为什么放这儿：实测卷里的文件本身**不带**
# 来历标签（标签是"把 .app 拖进应用程序"那一刻传染的），所以这个脚本能被直接双击运行，
# 而它自己负责清掉刚拷出来那一份的标签 —— 用户不必打开终端、也不必去系统设置里点两下。
# 名字按 installer/*.command 发现，这里不写死（2026-10-12 改中文名「一键安装.command」时定的）：
# 文件名只有一个、引用它的地方有三处，写死就等于"改一处漏两处"——而漏掉的那两处不会报错，
# 只会让卷里安静地少掉一键安装，用户剩下的是"拖拽 + 被 Gatekeeper 拦"那一面墙。
INSTALLER_COUNT=0
INSTALLER_SCRIPT=""
for cand in "$PROJ"/installer/*.command; do
  [ -e "$cand" ] || continue
  INSTALLER_COUNT=$((INSTALLER_COUNT + 1))
  INSTALLER_SCRIPT="$cand"
done
if [ "$INSTALLER_COUNT" -ne 1 ]; then
  echo "!! installer/ 下应当恰好有一个双击安装脚本，实际 $INSTALLER_COUNT 个" >&2
  echo "   发版链按 installer/*.command 认它：多一枚少一枚都是一处漂移，别靠猜" >&2
  exit 1
fi
INSTALLER_BASE="$(basename "$INSTALLER_SCRIPT")"
cp -f "$INSTALLER_SCRIPT" "$DMG_ROOT/"
for doc in README.md SECURITY.md LICENSE NOTICE.md; do
  cp -f "$PROJ/$doc" "$DMG_ROOT/"
done
mkdir -p "$DMG_ROOT/docs"
cp -f "$PROJ/docs/INSTALL.md" "$DMG_ROOT/docs/INSTALL.md"
chmod +x "$DMG_ROOT/$INSTALLER_BASE"
# 放没放进去，用卷里的可执行位说话（cp 被拦、名字撞车，最后都是用户双击不到）
[ -x "$DMG_ROOT/$INSTALLER_BASE" ] \
  || { echo "!! 卷内没备好 ${INSTALLER_BASE}，发版停在这里（否则用户只剩拖拽那条路）" >&2; exit 1; }
# 给它做外观（自绘那枚"银灰驱动器 + 下箭头"图标 + 把 `.command` 从显示名里去掉）。
# FinderInfo 必须在可写中间卷内写入，避免 srcfolder 复制在不同 macOS 主机上出现差异。
# -volname 必须是 ASCII：中文卷标会让 hdiutil 报 "create failed - 无此文件或目录"
# 先造可写 HFS+ 中间镜像。FinderInfo 必须写进这个卷内，而不是只写在 DMG_ROOT
# 后直接压缩：不同 macOS 主机对 srcfolder 复制 FinderInfo 的保留行为并不一致。
DMG_RW="$PROJ/build/${DMG_NAME}-V${VERSION}.rw.dmg"
hdiutil create -ov -volname "Skyrocket_v${VERSION}" \
    -fs HFS+ -srcfolder "$DMG_ROOT" \
    -format UDRW -imagekey zlib-level=9 \
    "$DMG_RW" >/dev/null

# 在最终镜像的可写卷内贴图标并隐藏后缀；卸载后才允许转换成只读 UDZO。
DMG_RW_MNT="$PROJ/build/dmg_rw_mount_$STAMP"
DMG_RW_APPLY_FAILED=0
mkdir -p "$DMG_RW_MNT"
if hdiutil attach -nobrowse -readwrite -mountpoint "$DMG_RW_MNT" "$DMG_RW" >/dev/null 2>&1; then
  if QT_QPA_PLATFORM=offscreen "$VENV_PY" tools/apply_installer_icon.py \
        "$DMG_RW_MNT/$INSTALLER_BASE" >/dev/null 2>&1; then
    echo "   可写卷内一键安装脚本：${INSTALLER_BASE}（图标与隐藏后缀已写入最终镜像）"
  else
    DMG_RW_APPLY_FAILED=1
  fi
  if ! detach_dmg_or_fail "$DMG_RW_MNT"; then
    exit 1
  fi
  rmdir "$DMG_RW_MNT" || { echo "!! 可写 DMG 挂载目录未能清理：$DMG_RW_MNT" >&2; exit 1; }
  if [ "$DMG_RW_APPLY_FAILED" -eq 1 ]; then
    echo "!! 可写卷内安装脚本外观写入失败，发版停在这里" >&2
    exit 1
  fi
else
  rmdir "$DMG_RW_MNT" 2>/dev/null || true
  echo "!! 挂不上可写中间 DMG，卷内 FinderInfo 没有写入" >&2
  exit 1
fi

# 输出文件名可以是中文，故直接以中文名生成，无需 mv。
# 同版本候选重试时 convert 不覆盖既有输出；先保留它作可回退证据，再生成新字节。
[ ! -e "$DMG_OUT" ] || mv "$DMG_OUT" "$PREV/dmg_out_${STAMP}.dmg"
hdiutil convert "$DMG_RW" -format UDZO -imagekey zlib-level=9 \
    -o "$DMG_OUT" >/dev/null
mv "$DMG_RW" "$PREV/dmg_rw_$STAMP"
mv "$DMG_ROOT" "$PREV/dmg_root_$STAMP"

# 元数据能不能**活着进卷**是另一件事：最终 UDZO 挂上真产物，把那一枚脚本的图标与显示名都读回来一遍，再卸载。
# 挂不上就停下，不猜它没问题。
DMG_MNT="$PROJ/build/dmg_mount_$STAMP"
DMG_CHECK_FAILED=0
mkdir -p "$DMG_MNT"
if hdiutil attach -nobrowse -readonly -mountpoint "$DMG_MNT" "$DMG_OUT" >/dev/null 2>&1; then
  if QT_QPA_PLATFORM=offscreen "$VENV_PY" tools/apply_installer_icon.py \
        "$DMG_MNT/$INSTALLER_BASE" --check >/dev/null 2>&1; then
    echo "   卷内外观复验：挂载真 DMG 读回图标与显示名通过"
  else
    DMG_CHECK_FAILED=1
  fi
  if ! detach_dmg_or_fail "$DMG_MNT"; then
    exit 1
  fi
  rmdir "$DMG_MNT" || { echo "!! 最终 DMG 挂载目录未能清理：$DMG_MNT" >&2; exit 1; }
  if [ "$DMG_CHECK_FAILED" -eq 1 ]; then
    echo "!! 卷里的安装脚本外观不对（图标或隐藏后缀没能进 DMG）—— 这一版别发" >&2
    exit 1
  fi
else
  rmdir "$DMG_MNT" 2>/dev/null || true
  echo "!! 挂不上刚做出来的 DMG，卷内外观这一条没验到 —— 停在这里，不猜它没问题" >&2
  exit 1
fi
# 普通构建路径也必须验收**最终 DMG 字节**：仅检查构建前的 dist app，或只读卷内
# 图标元数据，都不能证明用户双击安装后的标签清理、安装日志和首次启动仍然成立。
"$VENV_PY" tools/verify_install_paths.py --prepared-dmg "$DMG_OUT" \
  || { echo "!! 最终 DMG 的隔离安装与首次启动复验未过，拒绝继续发布" >&2; exit 1; }
echo "   最终 DMG：隔离安装、来历标签清理、安装日志与首次启动复验通过"

echo "== DMG 构建完毕 =="
ls -lh "$DMG_OUT" | awk '{print "   " $5, $9}'
if [ "$PREPARE_ONLY" -eq 1 ]; then
  echo "   prepare-only：不复制到桌面分发目录"
fi
fi

# ---- 5) 候选 OTA 资产（正式资格检查前只生成，不上传、不覆盖桌面）----
step_begin "5 候选更新资产"
if [ "$LOCAL_ONLY" -eq 0 ]; then
  NOTES_FILE="$PROJ/release_notes.txt"
  [ -s "$NOTES_FILE" ] || { echo "!! 发布说明缺失或为空：$NOTES_FILE" >&2; exit 1; }
  UPDATE_ASSET_DIR="$PROJ/build/update_assets/V$VERSION"
  if [ "$USE_PREPARED" -eq 0 ]; then
    "$VENV_PY" tools/make_update_assets.py "$PROJ/dist/$APP_BUNDLE" --output "$UPDATE_ASSET_DIR"
  else
    echo "   使用已准备 OTA 资产（不重新生成）"
  fi
  UPDATE_ZIP="$UPDATE_ASSET_DIR/Skyrocket-${VERSION}-macos.zip"
  UPDATE_JSON="$UPDATE_ASSET_DIR/Skyrocket-update.json"
  [ -f "$UPDATE_ZIP" ] && [ -f "$UPDATE_JSON" ] \
    || { echo "!! 候选 OTA 资产未完整生成，拒绝进入正式资格检查" >&2; exit 1; }
  echo "   候选自动更新资产: $UPDATE_ASSET_DIR"
fi

if [ "$PREPARE_ONLY" -eq 1 ]; then
  "$VENV_PY" tools/release_state.py candidate --state "$RELEASE_STATE" --version "$VERSION" \
    --app "$PROJ/dist/$APP_BUNDLE" --dmg "$DMG_OUT" --zip "$UPDATE_ZIP" --ota "$UPDATE_JSON"
  echo "== 仅制作候选产物：跳过正式资格、安装、桌面覆盖和远端发布 =="
  echo "   APP: $PROJ/dist/$APP_BUNDLE"
  echo "   DMG: $DMG_OUT"
  echo "   ZIP: $UPDATE_ZIP"
  echo "   OTA: $UPDATE_JSON"
  step_report || true
  exit 0
fi

step_begin "正式资格检查与发布状态切换"
# 产物角色在这里才全部存在。正式资格检查必须早于 /Applications、桌面清理和远端写入；
# publish_update_release.py 还会在读取凭据前用同一个入口再核验一次固定字节。
if [ "$LOCAL_ONLY" -eq 0 ]; then
  "$VENV_PY" tools/quality_evidence.py qualify "$QUALITY_RECORD" \
    || { echo "!! 正式候选资格未通过，拒绝安装、覆盖桌面或发布 OTA" >&2; exit 1; }
  if [ "$USE_PREPARED" -eq 0 ]; then
    "$VENV_PY" tools/release_state.py candidate --state "$RELEASE_STATE" --version "$VERSION" \
      --app "$PROJ/dist/$APP_BUNDLE" --dmg "$DMG_OUT" --zip "$UPDATE_ZIP" --ota "$UPDATE_JSON"
  else
    "$VENV_PY" tools/release_state.py validate-frozen --root "$PROJ" --state "$RELEASE_STATE" --stage candidate_ready
  fi
  RELEASE_LIMITATIONS="${SF_RELEASE_LIMITATIONS:-$PROJ/build/limitations-v${VERSION}.json}"
  RELEASE_OLD_APP="${SF_RELEASE_OLD_APP:-}"
  if [ ! -s "$RELEASE_LIMITATIONS" ]; then
    echo "!! 候选限制文件不存在或为空：${RELEASE_LIMITATIONS}；未进入不可逆发布阶段" >&2
    exit 1
  fi
  if [ -z "$RELEASE_OLD_APP" ] || [ ! -d "$RELEASE_OLD_APP" ]; then
    echo "!! 缺少本轮真实旧版 APP：请设置 SF_RELEASE_OLD_APP 后再发布" >&2
    exit 1
  fi
  "$VENV_PY" tools/release_evidence.py bind --root "$PROJ" --version "$VERSION" \
    --limitations-file "$RELEASE_LIMITATIONS" --old-app "$RELEASE_OLD_APP" \
    --quality "$QUALITY_RECORD" --app "$PROJ/dist/$APP_BUNDLE" --zip "$UPDATE_ZIP" --state "$RELEASE_STATE" \
    || { echo "!! 候选冻结证据未绑定到发布状态，拒绝进入不可逆阶段" >&2; exit 1; }
  "$VENV_PY" tools/release_state.py ota-preflight --root "$PROJ" --state "$RELEASE_STATE" \
    --manifest "$UPDATE_JSON" --zip "$UPDATE_ZIP" \
    || { echo "!! OTA 冻结候选/本地 manifest 绑定核验失败，未知状态拒绝进入外部写入" >&2; exit 1; }
  "$VENV_PY" tools/publish_update_release.py --check-version \
    --manifest "$UPDATE_JSON" \
    || { echo "!! 候选版本低于线上版本或线上版本不可读，未安装、未覆盖桌面、未发布 OTA" >&2; exit 1; }
  "$VENV_PY" tools/release_state.py begin-publish --state "$RELEASE_STATE" --quality "$QUALITY_RECORD" --prepared
fi

# BEGIN publish_desktop_dmg
publish_desktop_dmg() {
  local source="$1" destination="$2" directory old
  directory="$(dirname "$destination")"
  mkdir -p "$directory"
  cp -p "$source" "$destination"
  echo "   桌面分发包: $destination"
  for old in "$directory"/Skyrocket-V*.dmg "$directory"/实时股价-目标价版-V*.dmg; do
    [ -e "$old" ] || continue
    [ "$old" = "$destination" ] && continue
    mv "$old" "$HOME/.Trash/" 2>/dev/null || true
  done
}
# END publish_desktop_dmg
step_begin "5.1 桌面 DMG 覆盖与安装到应用程序"
publish_desktop_dmg "$DMG_OUT" "$DESKTOP_DMG"

# ---- 5.1) 安装到 /Applications（默认行为）----
if [ "$DO_INSTALL" -eq 1 ]; then
  APP_DST="$INSTALL_DIR"
  INSTALL_RECOVERY=""
  restore_installed_apps() {
    local record original backup
    [ -n "$INSTALL_RECOVERY" ] || return 0
    while IFS='|' read -r original backup; do
      [ -n "$original" ] && [ -d "$backup" ] || continue
      if mv "$backup" "$original"; then
        echo "   已恢复旧包: $original"
      else
        echo "!! 旧包恢复失败，仍在: $backup" >&2
      fi
    done <<EOF
$INSTALL_RECOVERY
EOF
  }
  install_failed() {
    local reason="$1"
    local broken="$2"
    if [ -n "$broken" ] && [ -d "$broken" ]; then
      if mv "$broken" "$PROJ/build/_failed_install_$(basename "$broken")_$STAMP.app" 2>/dev/null; then
        echo "   未完成新包已移出 /Applications"
      else
        echo "!! 未完成新包仍在: ${broken}；为避免把旧包嵌进坏包目录，旧包保留在 build 回退副本中" >&2
        echo "!! 本机安装失败：$reason" >&2
        exit 1
      fi
    fi
    restore_installed_apps
    echo "!! 本机安装失败：$reason" >&2
    exit 1
  }
  # 当前和历史名称都要备份；记录原路径，复制失败时才知道每一份该放回哪里。
  for installed in "$APP_DST" "$(dirname "$APP_DST")/实时股价-目标价版.app"; do
    [ -e "$installed" ] || continue
    case "$installed" in
      "$APP_DST") backup="$PROJ/build/_rollback_Skyrocket_$STAMP.app" ;;
      *) backup="$PROJ/build/_rollback_$(basename "${installed%.app}")_$STAMP.app" ;;
    esac
    if ! mv "$installed" "$backup"; then
      restore_installed_apps
      echo "!! 旧包备份失败，未继续复制新包: $installed" >&2
      exit 1
    fi
    INSTALL_RECOVERY="${INSTALL_RECOVERY}${installed}|${backup}
"
    echo "   旧包已备份: $backup"
  done
  if ! cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"; then
    install_failed "复制新包到 /Applications 失败，旧包已尝试恢复" "$APP_DST"
  fi
  if [ ! -d "$APP_DST" ]; then
    install_failed "复制结束后没有找到新包，旧包已尝试恢复" "$APP_DST"
  fi
  if ! /usr/bin/codesign --verify --deep --strict "$APP_DST" >/dev/null 2>&1; then
    install_failed "复制后的新包签名校验失败，旧包已尝试恢复" "$APP_DST"
  fi
  echo "   已安装: $APP_DST"
  echo "   版本: $(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' \
        "$APP_DST/Contents/Info.plist")"

  # ---- 回退副本回收：只保留最近 2 份（v1.4.61 起挪到"新包已装上"之后）----
  # 为什么必须在这之后：这段原先紧跟在 mv 备份后面，而它是一条 `ls | sort | awk | while`
  # 管道 —— 第二个通配（改名前的 `_rollback_实时股价_*.app`）在无匹配时 ls 仍返回非零
  # （stderr 被 2>/dev/null 吞掉，看不出来），脚本头部 `set -euo pipefail` 就地打死整条链，
  # 于是停在一个**「旧包已移走、新包还没拷」**的位置：/Applications 里谁都没有，
  # 用户点 Dock 图标起不来程序。v1.4.60 与 v1.4.61 两次"被超时切断"其实都是它，
  # 我一度把它误记成命令执行时限（已更正）。
  # 现在的形状：① 排在安装与版本回显之后，撤不回的动作都已完成；② 整条管道 `|| true`，
  # 清理是尽力而为，不许把发版打死；③ 每挪走一份都打印一行，不再静默。
  # 注意 macOS(BSD) 的 head 不支持 `head -n -2` 负行数，用 awk 输出"除最后 2 个以外"。
  # 回退副本名是 `_rollback_<产品名>_<时间戳>.app`。上面的备份循环会按「应用程序」里实际
  # 存在的那一代名字生成它（当前是 Skyrocket，改名前是 实时股价-目标价版），而旧写法的第二个
  # 通配 `实时股价_*` 对不上后者的真实文件名，改名前那一代的备份于是永远清不掉；另外按整个
  # 文件名排序时，不同产品名的前缀会压过时间戳。现在统一匹配 `_rollback_*.app`，
  # 只按末尾的时间戳（`date +%Y%m%d_%H%M%S`，15 个字符）排序。
  stale_rollbacks="$( { rb_stamp_re='_[0-9]{8}_[0-9]{6}$'
                        for rb in "$PROJ"/build/_rollback_*.app; do
                          [ -e "$rb" ] || continue
                          rb_name="$(basename "$rb" .app)"
                          # 名字不以 `_YYYYMMDD_HHMMSS` 结尾的（手工放进来的）不碰也不参与排序
                          # （不用 case：bash 3.2 在 $( ) 里会把 case 模式的右括号当成替换结尾）
                          [[ "$rb_name" =~ $rb_stamp_re ]] || continue
                          printf '%s\t%s\n' "${rb_name: -15}" "$rb"
                        done; } | sort \
      | awk -F'\t' '{a[NR]=$2} END{for(i=1;i<=NR-2;i++) print a[i]}' || true)"
  if [ -n "$stale_rollbacks" ]; then
    printf '%s\n' "$stale_rollbacks" | while IFS= read -r old; do
      [ -n "$old" ] || continue
      if mv "$old" "/tmp/$(basename "$old").$STAMP"; then
        echo "   旧回退副本送临时目录回收: $(basename "$old")"
      else
        echo "   !! 旧回退副本挪不动（不影响本轮发版）: $old" >&2
      fi
    done
  fi
else
  echo "== 跳过 /Applications 安装（--no-install）=="
fi

if [ "$LOCAL_ONLY" -eq 0 ]; then
# ---- 6) 公开资产上传与 OTA 清单切换 ----
# 公开源码、DMG、校验清单先上传并复制成固定快照；OTA 发布器在切指针前逐字节读回四项资产。
step_begin "6 公开资产、更新包上传并切换线上清单"
PUBLIC_ASSET_DIR="$PROJ/build/public_assets/V$VERSION"
mkdir -p "$PUBLIC_ASSET_DIR"
"$VENV_PY" tools/public_release.py --publish --assets-output "$PUBLIC_ASSET_DIR" \
  || { echo "!! 公开源码或分发资料未齐，拒绝切换 OTA 清单" >&2; exit 1; }
"$VENV_PY" tools/publish_update_release.py --assets "$UPDATE_ASSET_DIR" \
  --public-assets "$PUBLIC_ASSET_DIR" --notes "$NOTES_FILE" \
  --receipt-store "$RELEASE_EVIDENCE_DIR/ota-receipts.json" --release-state "$RELEASE_STATE" --resume
echo "   GitHub 发布说明来源: $NOTES_FILE"

# ---- 6.0) 公开下载入口（必须在 OTA 发布与公开发布之后部署并读回） ----
# 安装说明改走入口后，入口本身就是交付路径。部署失败或仍是旧版都不能继续生成
# 对外命令，否则本地检查只能看到入口的 302，无法证明对应 GitHub 资产真的能下载。
step_begin "6.1 公开下载入口部署与读回"
echo "== 6.1 公开下载入口部署与读回 =="
(
  cd "$PROJ/services/download-analytics"
  # 自动带出处：部署脚本自己取发布树的 HEAD 与页面/工具两份指纹，部署记录不再是没有提交号的黑盒。
  SF_DEPLOY_PROVENANCE=auto node deploy-pages.mjs
) || { echo "!! 公开下载入口部署或读回失败，别生成对外安装命令" >&2; exit 1; }

# ---- 6.2) 对外安装说明（必须在 OTA 与公开入口之后渲染并核验）----
# 顺序不是偏好：说明里的 curl 命令必须经过已部署入口，最终落到本轮 GitHub 资产。
step_begin "6.2 对外安装说明"
echo "== 6.2 对外安装说明（含最终 GitHub 资产可达性核对）=="
"$VENV_PY" tools/render_install_guide.py \
  || { echo "!! 安装说明渲染失败，或命令块不合 FR-12 约束（不许 sudo/删除）" >&2; exit 1; }
"$VENV_PY" tools/render_install_guide.py --check \
  || { echo "!! 安装说明与本轮不同源，或线上还取不到这一轮的包 —— 别对外发" >&2; exit 1; }

# ---- 7) 源码同步到 origin（v1.4.62 补）----
# 为什么必须有这一步：2026-10-10 对账实测，origin 停在 v1.4.45，而本地已经是 v1.4.61 ——
# **16 个已经发到用户手上的版本在 GitHub 上没有对应源码**，而且 workflow 只在 push 时触发，
# 于是那 16 个版本一次 CI 都没跑过。全仓 `git push` 命中 0 处（脚本、文档、钩子都没提），
# 所以这不是"忘了推"，是规范里没有这一步 —— 和 S7-② 那条"build_release.sh 从没调用过
# run_tests.sh"是同一个根子：只靠人记得的事，迟早不发生。
# 为什么排在 OTA 之后：推源码不该成为出包的前置条件（网络或权限问题不该让一次已经
# 完成的发版回滚），但失败必须大声，并写进结尾那行结论里，不许静默吞掉。
step_begin "7 推送当前分支到远端"
echo "== 7) 源码同步到 origin =="
SYNC_NOTE=""
SRC_BRANCH=""
if SRC_BRANCH="$(git -C "$PROJ" symbolic-ref --quiet --short HEAD 2>/tmp/sf_branch_err.log)"; then
  if [ "$SRC_BRANCH" = "HEAD" ] || git -C "$PROJ" show-ref --verify --quiet refs/heads/HEAD; then
    echo "!! 当前 Git 引用存在保留名称 HEAD，源码同步拒绝继续" >&2
    SRC_BRANCH=""
  fi
else
  echo "!! 无法确定当前 Git 分支，源码未同步" >&2
fi
DIRTY_COUNT="$(git -C "$PROJ" status --porcelain | wc -l | tr -d ' ')"
if [ "$DIRTY_COUNT" != "0" ]; then
  echo "   ⚠ 工作区还有 $DIRTY_COUNT 个文件未提交：push 只同步已提交的部分，"
  echo "     对外可见的源码可能比装机版里那份少（未提交的改动同样进包）。"
fi
if [ -z "$SRC_BRANCH" ]; then
  SYNC_NOTE="源码未同步"
  echo "   已记录源码未同步：当前分支不可安全解析，发布后需在明确分支上补推" >&2
else
  if git -C "$PROJ" rev-parse --verify --quiet "origin/$SRC_BRANCH" >/dev/null; then
    AHEAD="$(git -C "$PROJ" rev-list --count "origin/$SRC_BRANCH..HEAD")"
  else
    AHEAD="（远端还没有 $SRC_BRANCH 这个分支）"
  fi
  if git -C "$PROJ" push -q origin "HEAD:refs/heads/$SRC_BRANCH" 2>/tmp/sf_push_err.log; then
    NOW="$(git -C "$PROJ" rev-list --count "origin/$SRC_BRANCH..HEAD" 2>/dev/null || echo '?')"
    if [ "$NOW" = "0" ]; then
      echo "   已同步：推前落后 $AHEAD 笔，现在 origin/$SRC_BRANCH 与 HEAD 一致"
    else
      echo "!! push 返回 0 却仍有 $NOW 笔没同步 —— 推上去的不是这个分支，去人工确认" >&2
      SYNC_NOTE="源码未同步"
    fi
  else
    echo "!! 推 origin/$SRC_BRANCH 失败：这一版的源码没有对外备份，CI 也不会因此跑起来" >&2
    tail -3 /tmp/sf_push_err.log >&2 || true
    SYNC_NOTE="源码未同步"
  fi
fi

# ---- 7.1) 桌面分发目录对账（2026-10-22 用户要求的永久规则，见 AGENTS.md「桌面分发目录」）----
# 为什么需要：上面第 6 步只会往桌面分发目录写 DMG、ZIP、Skyrocket-update.json 三样，目录里其余文件
# 没有任何一步碰过，旧了也不报错（实测：一份说明文档停在 10-10，旧一代清单停在 1.4.54）。
# 本步核对版本绑定件与冻结件，通过后改写已登记文档的对账段；排在 OTA 与源码同步之后，所以
# 失败只写进结尾结论、不回滚已完成的发布（同 SYNC_NOTE 的口径），但绝不静默。
step_begin "7.1 桌面分发目录对账"
echo "== 7.1 桌面分发目录与本轮对账 =="
DESKTOP_NOTE=""
DESKTOP_RC=0
"$VENV_PY" tools/desktop_folder_sync.py --refresh --version "$VERSION" || DESKTOP_RC=$?
case "$DESKTOP_RC" in
  0) ;;
  3) DESKTOP_NOTE="桌面文档正文有失效引用待人工订正" ;;
  *) DESKTOP_NOTE="桌面分发目录与本轮不一致" ;;
esac

else
  echo "== 本机模式：不生成/发布 OTA，不发布公开源码，不推送开发分支 =="
fi

# ---- 8) 发版最后一步：最终应用冷启动复验（永久规则）----
# 这一步必须排在 OTA、公开资料和源码同步等动作之后：前面的成功不能替代"用户拿到的
# 最终包确实能正常启动"。默认检查刚安装到 /Applications 的 bundle；--no-install
# 时检查本轮 dist 产物。smoke_frozen_app 会隔离用户数据，只终止自己拉起的进程。
FINAL_APP="$PROJ/dist/$APP_BUNDLE"
if [ "$DO_INSTALL" -eq 1 ]; then
  FINAL_APP="$INSTALL_DIR"
fi
step_begin "8 最终启动复验"
echo "== 8) 最终启动复验：$FINAL_APP =="
"$VENV_PY" tools/smoke_frozen_app.py "$FINAL_APP" --platform cocoa --timeout 30 \
  || { echo "!! 最终启动复验未过：本版不能报告为完整交付" >&2; exit 1; }

step_report || true
echo
if [ "$LOCAL_ONLY" -eq 1 ]; then
  echo "== 本机覆盖完成 v${VERSION}（未发布 GitHub/OTA）=="
elif [ -n "$SYNC_NOTE" ]; then
  echo "== 发布动作完成 v${VERSION}，但遗留一项：${SYNC_NOTE}（发布后验收待完成） =="
  if [ "$SRC_BRANCH" = "HEAD" ]; then
    echo "   请确认目标分支和提交，再按源码同步流程处理"
  else
    echo "   修好后手工执行：git push origin $SRC_BRANCH"
  fi
else
  echo "== 发布动作完成 v${VERSION}，发布后验收待完成 =="
fi
if [ -n "${DESKTOP_NOTE:-}" ]; then
  echo "!! 遗留一项：${DESKTOP_NOTE}。修好后手工执行：./.venv/bin/python tools/desktop_folder_sync.py --refresh" >&2
fi
