"""面板 → 检测目标 → 定时调度 → 报告留存 同步工具（只读面板，只写本机 SQLite）。

产品语义（v2，取代旧的"白名单才建目标"）：

1. 配置（默认 ``data/check_models.yaml``，本工具只读不写）里的 ``accounts`` 是
   **预启用名单**，不再决定"扫哪些账号"；默认定时扫描实例里**正在调度中**、
   且类型符合 ``defaults.account_types``（缺省 ``[apikey]``）的渠道/账号；
2. 对每个合格账号，为它**声明/可用的所有模型**各建一个检测目标
   （new-api/one-api 取渠道 ``models``；sub2api 取 ``credentials.model_mapping``
   的键值并集 + extra/credentials 里的模型清单）；
3. 新建目标**默认不启用**（``enabled=0``）；仅当命中预启用名单
   （``accounts[].match`` 命中账号，且 ``models`` 含该模型或 ``"*"``）才 ``enabled=1``；
4. 已存在的目标**永不修改 enabled**（名单删掉/模型改名都不会禁用旧目标），
   人工在 Web/CLI 确认的启停状态是运行时唯一权威；
   ``--apply-allowlist`` 才显式按当前配置重算（命中的启用、未命中的停用）；
5. ``extra`` 里带规范化 ``account_type`` 与 ``account_name``，旧目标每轮回填
   （不动 enabled），便于按实例/账号类型/账号筛选。

安全边界：

* 配置文件**缺失/不可读** → 不建目标、不创建调度（``--list`` / ``--enable`` /
  ``--disable`` 等显式操作不受此限制，见下）；``accounts`` 为空/缺省只是
  "没有任何目标被预启用"，**不是**关闭扫描 —— 仍会扫描并生成 disabled 目标；
* ``defaults.scan_enabled: false``（缺省 true）→ 显式关闭"扫描 + 建目标"，
  但仍可手工 ``--list`` / ``--enable`` / ``--disable`` / ``--apply-allowlist``；
* 面板侧只调用 ``adapter.upstream_accounts()``（只读；不写面板、不登录变更）；
* 本机 SQLite 只写 ``targets`` / ``schedules``：新建目标、回填字段、维护唯一调度；
  手工/UI 建的目标（``extra.source != "panel_sync"``）不受本工具管辖；
* 维护的调度 ``target_ids`` **只含当前 enabled 的 panel_sync 目标**，每轮 sync
  末尾重算（Web 界面手工启用的目标最多等一个同步周期就被纳入巡检）；
  enabled 目标为 0 时调度置 ``enabled=0``（巡检暂停）；
* 每轮**真实写库**的 sync 会先清理僵尸 run：容器/进程重启后 run 的执行协程
  已随进程消失，``queued``/``running`` 且 ``created_at`` 超过
  ``defaults.stale_run_minutes``（缺省 90 分钟；``--stale-run-minutes`` 覆盖、
  ``0`` 禁用；``--no-cleanup-stale`` 整体关闭）的 run 被置为
  ``failed`` + ``finished_at`` + ``error='stale: ...'``。只改 runs 行与其幂等
  判断（``find_blocking_run``），**不删** findings/results/probe_records 证据；
  ``--dry-run`` 只报告"将清理 N 个"，绝不写库；
* sync 会把"已启用（enabled=1）但账号已不在本轮面板调度集合"的 panel_sync
  目标列进汇报（``orphan_enabled_targets``，日志最多展示 10 个）——**只警告、
  绝不自动停用**（人工启停是唯一权威；如需清理用 ``--disable --account <账号>``）；
* ``--export-reports`` 每轮按数据库 ``runs`` 表 id 集合对账 ``reports/index.json``：
  默认只报告指向已删除 run 的索引条目数与无主 ``run-<id>.json`` 文件数；
  ``--prune-orphans``（需搭配 ``--export-reports``）才删除，重复执行幂等；
* 凭据只写进目标行，从不打印（``--dump-accounts`` 也会脱敏）。

用法示例::

    python tools/panel_sync.py --dry-run               # 预演：只报告将要发生的变更
    python tools/panel_sync.py                         # sync：发现 → 账号 → 目标 → 调度
    python tools/panel_sync.py --no-discover --json    # 用库中已有实例，输出 JSON 汇总
    python tools/panel_sync.py --dump-accounts         # 打印账号判定字段（脱敏）
    python tools/panel_sync.py --list                  # 列出目标（id/实例/账号/类型/模型/启停/来源）
    python tools/panel_sync.py --instance sub2api --account-type apikey --list
    python tools/panel_sync.py --account yyt.im --enable   # 批量启用筛选命中的目标
    python tools/panel_sync.py --apply-allowlist           # 按配置名单重算启停
    python tools/panel_sync.py --full-run --export-reports
    python tools/panel_sync.py --full-run --parallel 4 # 4 个目标滚动并发（默认 1=串行）
    python tools/panel_sync.py --export-reports --prune-orphans  # 清理漂移的索引条目/无主文件
    python tools/panel_sync.py --stale-run-minutes 30 # 僵尸 run 清理阈值 30 分钟（0=禁用）
    python tools/panel_sync.py --no-cleanup-stale     # 本轮不清理僵尸 run
    python tools/panel_sync.py --db-root /panels --db-root /data/panels
    python tools/panel_sync.py --watch --interval 600  # 循环 sync + export，异常不退出

sync 在读账号**之前**会做一次"面板库关联"（自愈）：实例缺 ``meta.db_path`` 时，
复用 ``deploy/link_panel_dbs.py`` 的 ``link()`` 按库内 ``options.system_name``
（回退目录名）补上；``--no-discover`` 与 ``--dry-run`` 只报告"将关联"、绝不写库。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
import time
import traceback
from typing import Any, Callable

# 允许 `python tools/panel_sync.py` 直接运行（与仓库其他 tools/*.py 一致）。
ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aichecker.config import Config, PROJECT_ROOT, load_config  # noqa: E402
from aichecker.store import Store  # noqa: E402

DEFAULT_CONFIG_PATH = "data/check_models.yaml"
# 缺省参与的面板种类（配置未写 defaults.panels 时使用）。
DEFAULT_PANELS: tuple[str, ...] = ("new-api", "one-api", "sub2api")
# 目标 extra.source 标记：只操作本工具建的目标。
TARGET_SOURCE = "panel_sync"
# suite 里的哨兵项：标识"本工具维护的唯一调度"，引擎会静默跳过未知检测项。
SCHEDULE_TAG = "panel_sync"
REPORT_DIR_NAME = "reports"
# --full-run 单个 run 的等待上限（秒）；并行模式下按"单个 run 的超时"理解。
RUN_TIMEOUT_S = 3600.0
# --full-run 并行模式的完成轮询间隔（秒）。
PARALLEL_POLL_S = 0.4
# --export-reports 单次扫描的运行条数上限。
EXPORT_SCAN_LIMIT = 5000
# sync 自愈用的面板库关联模块（deploy/link_panel_dbs.py 的 link()）。
DB_LINK_FILE = "link_panel_dbs.py"
DB_LINK_MODULE = "link_panel_dbs"
# db 关联的默认扫描根（config.discovery.extra_scan_roots 为空时）。
DEFAULT_DB_SCAN_ROOTS: tuple[str, ...] = ("/panels",)

LogFn = Callable[[str], None]

# 缺省参与的账号类型（配置未写 defaults.account_types 时使用）。
DEFAULT_ACCOUNT_TYPES: tuple[str, ...] = ("apikey",)
ACCOUNT_TYPE_APIKEY = "apikey"

# 跳过/过滤原因（直方图使用固定分类，细节放在 skipped 明细里）。
SKIP_NOT_SCHEDULING = "点名账号未在调度中"
SKIP_FILTERED_QUIET = "未在调度中（未被点名，已过滤）"
SKIP_NO_MODELS = "账号未声明可用模型"
SKIP_NO_PLAN = "账号缺少可直连凭据/模型清单"
SKIP_CONFIG_UNAVAILABLE = "配置文件缺失/不可读（安全边界）"
# 兼容旧名（旧语义下"配置为空"= 不做事；新语义只用于配置不可用）。
SKIP_EMPTY_CONFIG = SKIP_CONFIG_UNAVAILABLE
SKIP_SCAN_DISABLED = "扫描已关闭（defaults.scan_enabled=false）"
SKIP_ACCOUNT_TYPE = "账号类型不符合（非 ApiKey）"
SKIP_ACCOUNT_FILTER = "账号未命中 --account 过滤"
PANEL_FILTERED = "面板种类未参与"
INSTANCE_FILTERED = "实例未命中 --instance 过滤"
# 僵尸 run 清理：进程重启/崩溃后遗留的 queued/running run 的缺省阈值（分钟）。
# 配置 defaults.stale_run_minutes 或 CLI --stale-run-minutes 覆盖；0 = 禁用。
DEFAULT_STALE_RUN_MINUTES = 90
# 清理时写进 run.error 的文案（只改 runs 行与其幂等判断，保留证据）。
STALE_RUN_ERROR = "stale: 进程中断（重启/崩溃），运行未完成"
# "未结束"的 run 状态：run 的执行协程随进程消失，重启后不会自行收敛。
UNFINISHED_RUN_STATUSES: tuple[str, ...] = ("queued", "running")
# 本工具管理、会随配置刷新的 extra 键（其余键视为外部标注，合并时保留）。
MANAGED_EXTRA_KEYS = frozenset({
    "source", "config_match", "account_id", "model", "suite_override",
    "account_type", "account_name",
})


# ===========================================================================
# 小工具
# ===========================================================================
def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)) and str(value).strip().startswith("{"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _int_list(value: Any) -> list[int]:
    out = []
    for item in _as_list(value):
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_list(value: Any) -> list[str]:
    """把 list / 逗号分隔字符串 / 单值 统一成去空字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value
                if isinstance(item, (str, int)) and str(item).strip()]
    return []


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def _fmt_time(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return "-"


def _account_targets_module() -> Any:
    """拿到 ``aichecker.probes.account_targets`` 模块（纯映射，无网络依赖）。

    `aichecker.probes` 包的 ``__init__`` 会连带导入 httpx/ProbeClient；本工具
    只需要这一个纯函数模块，因此在依赖不齐的环境（如只装了 pytest 的验证
    环境）里退化为按文件直接加载，保证本工具与测试都能独立运行。
    """
    cached = globals().get("_ACCOUNT_TARGETS_MOD")
    if cached is not None:
        return cached
    try:
        from aichecker.probes import account_targets as mod
    except ImportError:
        import importlib.util
        path = ROOT / "aichecker" / "probes" / "account_targets.py"
        spec = importlib.util.spec_from_file_location("_aichecker_account_targets", path)
        if spec is None or spec.loader is None:  # pragma: no cover - 环境损坏
            raise
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    globals()["_ACCOUNT_TARGETS_MOD"] = mod
    return mod


def sanitize_account_for_dump(account: dict[str, Any]) -> dict[str, Any]:
    """``--dump-accounts`` 用副本：保留判定字段原样，凭据类值脱敏。"""
    secret_keys = {"api_key", "apikey", "key", "api_token", "token", "access_token",
                   "session_key", "auth_token", "bearer_token", "password",
                   "secret", "cookie", "refresh_token"}

    def scrub(node: Any, depth: int = 0) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, value in node.items():
                if str(key).lower() in secret_keys and isinstance(value, str) and value:
                    out[key] = _mask(value)
                elif depth < 4:
                    out[key] = scrub(value, depth + 1)
                else:
                    out[key] = value
            return out
        if isinstance(node, list) and depth < 4:
            return [scrub(item, depth + 1) for item in node]
        return node

    return scrub(account)


# ===========================================================================
# 配置读取与匹配
# ===========================================================================
def load_panel_config(path: str | pathlib.Path) -> tuple[dict[str, Any], str]:
    """读取手动配置。返回 ``(数据, 错误说明)``；有错误时数据可能为空 dict。

    只有**文件缺失 / 解析失败 / 根节点不是 mapping** 才算错误（调用方据此 no-op、
    绝不建目标、不创建调度）。``accounts`` 为空或缺失只是"没有预启用名单"，
    **不是**错误：仍会照常扫描并生成默认 disabled 的目标；要彻底关闭扫描请用
    ``defaults.scan_enabled: false``。
    """
    p = pathlib.Path(path)
    if not p.exists():
        return {}, (f"配置文件不存在：{p}（不建目标、不创建调度；"
                    f"如需扫描请创建该文件，要显式关闭请在配置里写 "
                    f"defaults.scan_enabled=false）")
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return {}, f"配置文件读取失败：{type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return {}, "配置根节点不是 mapping"
    return data, ""


def panel_selected(kind: Any, panels: Any) -> bool:
    """instance.kind 是否命中 panels（大小写不敏感、子串匹配）。"""
    kind_low = str(kind or "").lower()
    if not kind_low:
        return False
    return any(token.lower() in kind_low for token in _text_list(panels))


_STATUS_ENABLED = {
    "1", "true", "yes", "on", "enabled", "enable", "active", "ok", "available",
    "healthy", "normal", "running", "schedulable", "scheduled", "in_use",
}
_STATUS_DISABLED = {
    "0", "2", "3", "false", "no", "off", "disabled", "disable", "inactive",
    "error", "failed", "failure", "banned", "blocked", "unschedulable",
    "exhausted", "depleted", "rate_limited", "overloaded", "expired",
    "suspended", "manual", "manual_disabled", "auto_disabled",
}
_STATUS_NEUTRAL = {"", "none", "null", "unknown", "-", "default", "auto"}
_STATUS_DISABLED_HINTS = ("disab", "inactive", "error", "banned", "block",
                          "limit", "overload", "expire", "suspend", "fail", "dead")

# sub2api 可能出现的"不可调度"标记（顶层或 credentials/extra 里）。
_NEGATIVE_MARKERS = ("rate_limited", "overloaded", "expired")
# 参与判定、且需要摊平的字段（credentials/extra 里也可能有）。
_FLAG_KEYS = ("status", "schedulable", "enabled", "disabled") + _NEGATIVE_MARKERS


def _flag(value: Any) -> bool | None:
    """三态布尔：True / False / None（无法判定）。宽容处理多种形状。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        if value in (2, 3):      # new-api 渠道：2=手动禁用、3=自动禁用
            return False
        return None
    text = str(value).strip().lower()
    if text in _STATUS_ENABLED:
        return True
    if text in _STATUS_DISABLED:
        return False
    if text in _STATUS_NEUTRAL:
        return None
    if any(hint in text for hint in _STATUS_DISABLED_HINTS):
        return False
    return None


def account_scheduling_state(account: dict[str, Any]) -> tuple[bool, str]:
    """判断账号是否"正在调度中"，返回 ``(是否调度中, 判定依据)``。

    判定优先级（宽容：各种字段形状都能处理）：
        1. 显式负面标记 rate_limited / overloaded / expired → 不调度；
        2. ``schedulable``（sub2api：True/False/'schedulable'/'unschedulable'）；
        3. ``status``（new-api：1 启用、2 手动禁用、3 自动禁用；
           sub2api：active/inactive/error）；
        4. ``enabled`` / ``disabled``；
        5. 都没有 → 视为调度中（无负面信号），依据文本写明以便人工核对。
    """
    account = account if isinstance(account, dict) else {}
    flags: dict[str, Any] = {}
    # 写入顺序 extra → credentials → 顶层：顶层同名键优先。
    for holder in (_as_dict(account.get("extra")), _as_dict(account.get("credentials")), account):
        for key in _FLAG_KEYS:
            if key in holder and holder.get(key) is not None:
                flags[key] = holder.get(key)

    for marker in _NEGATIVE_MARKERS:
        if _flag(flags.get(marker)) is True:
            return False, f"{marker}={flags.get(marker)!r}（限流/过载/过期标记）"
    if "schedulable" in flags:
        value = _flag(flags["schedulable"])
        if value is not None:
            return value, f"schedulable={flags['schedulable']!r}"
    if "status" in flags:
        value = _flag(flags["status"])
        if value is not None:
            return value, f"status={flags['status']!r}"
    if "enabled" in flags:
        value = _flag(flags["enabled"])
        if value is not None:
            return value, f"enabled={flags['enabled']!r}"
    if "disabled" in flags:
        value = _flag(flags["disabled"])
        if value is not None:
            return (not value), f"disabled={flags['disabled']!r}"
    return True, "无状态字段，默认视为调度中"


_MATCH_BASE_KEYS = ("base_url", "baseUrl", "api_base", "apiBase", "url", "host",
                    "endpoint", "upstream_url")


def account_match_texts(account: dict[str, Any]) -> list[str]:
    """可用来匹配配置 ``match`` 的文本集合（仅来自**账号行**本身）。

    包含：账号 ``name``（实测 sub2api 的账号名常写成上游/中转域名，例如
    ``https://yyt.im``）与账号各处的 ``base_url``（顶层 / credentials / extra）。
    注意：不含面板实例地址 —— 否则一条面板 URL 会命中该面板下所有账号，
    违反"未点名绝不建目标"。
    """
    account = account if isinstance(account, dict) else {}
    texts: list[str] = []
    name = account.get("name")
    if isinstance(name, str) and name.strip():
        texts.append(name.strip())
    for holder in (account, _as_dict(account.get("credentials")), _as_dict(account.get("extra"))):
        for key in _MATCH_BASE_KEYS:
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
    return texts


def account_matches(account: dict[str, Any], needle: Any) -> bool:
    """配置 ``match`` 与账号 name/base_url 做精确/子串匹配（忽略大小写）。

    空 match → 不匹配任何账号（避免误伤）。
    """
    needle_text = str(needle or "").strip().lower()
    if not needle_text:
        return False
    return any(needle_text in text.lower() for text in account_match_texts(account))


def target_key(instance_id: Any, base_url: Any, model: Any,
               account_id: Any) -> tuple[Any, str, str, str]:
    """目标去重键：``(instance_id, base_url, model, account_id)``。"""
    return (instance_id, str(base_url or ""), str(model or ""), str(account_id or ""))


# ===========================================================================
# 账号类型判定（默认可直连检测的只有 API Key 账号）
# ===========================================================================
# 字符串型类型字段的候选键（sub2api：type；兼容 credentials.account_type 等）。
_ACCOUNT_TYPE_KEYS = ("type", "account_type", "accountType", "auth_type", "authType")
# 规范化别名：去掉 ``_``/``-``/空格 后的小写形态 → 规范名。
_ACCOUNT_TYPE_ALIASES = {
    "apikey": "apikey",
    "setuptoken": "setup-token",
    "serviceaccount": "service_account",
}


def normalize_account_type(value: Any) -> str:
    """规范化类型文本：``api_key`` / ``api-key`` / ``API Key`` → ``apikey`` 等。"""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    compact = text.replace("_", "").replace("-", "").replace(" ", "")
    return _ACCOUNT_TYPE_ALIASES.get(compact, compact)


def _account_type_string(account: dict[str, Any]) -> tuple[str, str]:
    """找账号的**字符串型**类型字段，返回 ``(原值, 来源标签)``。

    优先级：账号行顶层 → credentials → extra；数字型（new-api/one-api 渠道
    ``type=1`` 等）不算类型名，交给凭据判定。
    """
    for holder_label, holder in (("", account),
                                 ("credentials.", _as_dict(account.get("credentials"))),
                                 ("extra.", _as_dict(account.get("extra")))):
        for key in _ACCOUNT_TYPE_KEYS:
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip(), f"{holder_label}{key}"
    return "", ""


def _apikey_credential_source(account: dict[str, Any]) -> str:
    """数字型渠道：凭据里能取到 api_key 时返回来源标签（``credentials.api_key`` 等）。"""
    for holder_label, holder in (("credentials.", _as_dict(account.get("credentials"))),
                                 ("", account)):
        for key in ("api_key", "apiKey", "apikey", "key"):
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                return f"{holder_label}{key}"
    return ""


def _is_numeric_type(raw: str) -> bool:
    """``type`` 是否为数字型渠道标记（new-api/one-api；可能是 1 或 "1"）。"""
    text = str(raw or "").strip()
    return bool(text) and text.replace(".", "", 1).isdigit()


def account_type_info(account: dict[str, Any], kind: Any = "") -> tuple[str, str]:
    """返回 ``(规范化类型, 判定依据)``；数字型渠道按凭据判定为 ``apikey``。"""
    account = account if isinstance(account, dict) else {}
    raw, where = _account_type_string(account)
    if raw and not _is_numeric_type(raw):
        return normalize_account_type(raw), f"{where}={raw}"
    key_source = _apikey_credential_source(account)
    if key_source:
        return ACCOUNT_TYPE_APIKEY, (
            f"{kind or '渠道'} 数字型 type={raw or '(无)'}，凭据可直连（{key_source}）")
    return "", f"数字型 type={raw or '(无)'} 且未取到 api_key"


def account_type_check(account: dict[str, Any], kind: Any,
                       allowed: Any = DEFAULT_ACCOUNT_TYPES) -> tuple[bool, str]:
    """判定账号类型是否在 ``allowed`` 内，返回 ``(是否通过, 可读依据)``。

    依据文本形如 ``type=apikey eligible=yes``，``--dump-accounts`` 与跳过明细
    都用它解释"为什么这个账号没有建目标"。
    """
    account = account if isinstance(account, dict) else {}
    allowed_norm = [normalize_account_type(t) for t in _text_list(allowed)]
    allowed_norm = [t for t in allowed_norm if t] or [ACCOUNT_TYPE_APIKEY]
    raw, where = _account_type_string(account)
    if raw and not _is_numeric_type(raw):
        norm = normalize_account_type(raw)
        if norm in allowed_norm:
            return True, f"{where}={raw} eligible=yes"
        return False, (f"{where}={raw} eligible=no"
                       f"（不在允许类型 {allowed_norm}）")
    key_source = _apikey_credential_source(account)
    tag = f"数字型 type={raw or '(无)'}"
    if key_source:
        if ACCOUNT_TYPE_APIKEY in allowed_norm:
            return True, f"{tag} 且取到 {key_source} → apikey eligible=yes"
        return False, (f"{tag} 且取到 {key_source}，但允许类型 {allowed_norm} "
                       f"不含 apikey eligible=no")
    return False, f"{tag} 且未取到 api_key eligible=no（允许类型 {allowed_norm}）"


def account_is_apikey(account: dict[str, Any], kind: Any = "") -> bool:
    """该账号是否为 API Key 类型（默认唯一合格类型）。

    * 有字符串型 type 字段（sub2api：``type``，也可能在 ``credentials.type`` /
      ``credentials.account_type``）→ 只有 ``apikey``（兼容 ``api_key`` /
      ``api-key``）才算通过；``oauth`` / ``setup-token`` / ``upstream`` /
      ``bedrock`` / ``service_account`` 一律不通过；
    * new-api/one-api 的渠道类型是数字 → 只要凭据里能取到 api_key
      （``credentials.api_key`` / 顶层 ``api_key`` / ``key``）就算 API Key 账号，
      取不到就不算。
    """
    return account_type_check(account, kind, (ACCOUNT_TYPE_APIKEY,))[0]


def effective_account_types(defaults: dict[str, Any],
                            cli_types: list[str] | None = None) -> list[str]:
    """生效类型：``--account-type`` 覆盖 ``defaults.account_types``；都无 → apikey。"""
    cli = _text_list(cli_types)
    if cli:
        return cli
    configured = _text_list(_as_dict(defaults).get("account_types"))
    return configured or list(DEFAULT_ACCOUNT_TYPES)


def effective_stale_run_minutes(defaults: dict[str, Any],
                                cli_minutes: int | None = None) -> int:
    """僵尸 run 清理的生效阈值（分钟）。

    优先级：``--stale-run-minutes`` > ``defaults.stale_run_minutes`` >
    ``DEFAULT_STALE_RUN_MINUTES``（90）。非法值回落到缺省；负值按 0 处理；
    ``0`` 表示禁用清理。
    """
    raw: Any = cli_minutes
    if raw is None:
        raw = _as_dict(defaults).get("stale_run_minutes")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_STALE_RUN_MINUTES
    try:
        minutes = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_STALE_RUN_MINUTES
    return max(0, minutes)


# ===========================================================================
# 模型清单（默认给账号声明/可用的所有模型都建目标）
# ===========================================================================
# 模型清单字段（extra/credentials/账号行里的各种写法）。
_MODEL_LIST_KEYS = ("models", "model_list", "available_models", "supported_models",
                    "model_allowlist")


def _model_items(value: Any) -> list[str]:
    """把模型字段摊平成字符串列表（list / dict / JSON 字符串 / 逗号字符串 / 单值）。"""
    if value is None:
        return []
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            out.extend(_model_items(key))
            out.extend(_model_items(item))
        return out
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_model_items(item))
        return out
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text[0] in "[{":
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, (list, dict)):
                return _model_items(parsed)
        return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(value, (int, float)):
        return [str(value)]
    return []


def account_models(account: dict[str, Any], kind: Any = "") -> list[str]:
    """账号声明/可用的全部模型（去重、保序）。

    * new-api/one-api：账号行里的 ``models`` 列表（逗号字符串也能解析）；
    * sub2api：``credentials.model_mapping``（字符串 JSON 也能解析）的**键与值
      的并集**；若还有 extra/credentials 里的 ``models`` / ``model_list`` /
      ``available_models`` / ``supported_models`` / ``model_allowlist`` 则并入；
    * 都没有 → 返回空列表（调用方记"未声明模型"跳过原因）。
    """
    account = account if isinstance(account, dict) else {}
    kind_low = str(kind or "").lower()
    holders = (account, _as_dict(account.get("credentials")),
               _as_dict(account.get("extra")))
    out: list[str] = []
    seen: set[str] = set()

    def add(values: list[str]) -> None:
        for item in values:
            text = str(item).strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)

    has_mapping = any(_as_dict(holder.get("model_mapping")) for holder in holders)
    # new-api/one-api 以渠道 ``models`` 为准（DB 里的 model_mapping 列不额外摊开）；
    # sub2api（或种类未知的实例）用 model_mapping 键值并集。
    is_newapi = any(token in kind_low for token in
                    ("new-api", "newapi", "one-api", "oneapi", "onehub", "veloera"))
    if "sub2api" in kind_low or (has_mapping and not is_newapi):
        for holder in holders:
            for key, value in _as_dict(holder.get("model_mapping")).items():
                add([str(key)])
                add(_model_items(value))
    for holder in holders:
        for key in _MODEL_LIST_KEYS:
            add(_model_items(holder.get(key)))
    return out


def entry_seeds_model(entry: dict[str, Any], model: str) -> bool:
    """预启用名单项是否点名该模型（``models: ["*"]`` = 该账号全部模型）。"""
    models = _text_list(_as_dict(entry).get("models"))
    return "*" in models or model in models


def account_label(account: dict[str, Any]) -> str:
    """账号展示名：name → base_url → ``account-<id>``。"""
    account = account if isinstance(account, dict) else {}
    name = str(account.get("name") or "").strip()
    if name:
        return name
    for holder in (account, _as_dict(account.get("credentials")),
                   _as_dict(account.get("extra"))):
        for key in _MATCH_BASE_KEYS:
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return f"account-{account.get('id') or '?'}"


# ===========================================================================
# 筛选（--instance / --account-type / --account）
# ===========================================================================
def _needles(tokens: Any) -> list[str]:
    return [str(token).strip().lower() for token in _text_list(tokens)
            if str(token).strip()]


def instance_matches_tokens(instance: dict[str, Any], tokens: Any) -> bool:
    """实例是否命中 ``--instance``（实例 id 相等 或 kind 子串，忽略大小写）。"""
    needles = _needles(tokens)
    if not needles:
        return True
    instance = instance if isinstance(instance, dict) else {}
    iid = str(instance.get("id") or "").lower()
    kind = str(instance.get("kind") or "").lower()
    return any(token == iid or token in kind for token in needles)


def account_matches_tokens(account: dict[str, Any], tokens: Any) -> bool:
    """账号是否命中 ``--account``（name/base_url/id 子串，忽略大小写）。"""
    needles = _needles(tokens)
    if not needles:
        return True
    account = account if isinstance(account, dict) else {}
    texts = [*account_match_texts(account), str(account.get("id") or "")]
    haystack = [text.lower() for text in texts if text]
    return any(token in text for token in needles for text in haystack)


def target_match_texts(target: dict[str, Any]) -> list[str]:
    """目标的账号筛选文本：extra.account_name / extra.account_id / base_url / name。"""
    target = target if isinstance(target, dict) else {}
    extra = _as_dict(target.get("extra"))
    texts = [str(extra.get("account_name") or ""), str(extra.get("account_id") or ""),
             str(target.get("base_url") or ""), str(target.get("name") or "")]
    return [text for text in texts if text]


def select_targets(store: Store, *, instances: Any = None, account_types: Any = None,
                   accounts: Any = None, source: str | None = TARGET_SOURCE
                   ) -> list[dict[str, Any]]:
    """按 ``--instance`` / ``--account-type`` / ``--account`` 筛选库中目标。

    ``source=None`` 时不限来源（``--list`` 用）；否则只保留该 ``extra.source``
    （``--enable`` / ``--disable`` 只操作 ``panel_sync`` 目标）。
    """
    instance_needles = _needles(instances)
    type_needles = {normalize_account_type(t) for t in _text_list(account_types)}
    type_needles.discard("")
    account_needles = _needles(accounts)
    kind_cache: dict[int, str] = {}
    out: list[dict[str, Any]] = []
    for target in store.list_targets(enabled_only=False):
        extra = _as_dict(target.get("extra"))
        if source is not None and str(extra.get("source") or "") != source:
            continue
        iid = target.get("instance_id")
        if instance_needles:
            key = int(iid) if iid else 0
            if key not in kind_cache:
                kind_cache[key] = (str((store.get_instance(key) or {}).get("kind") or "")
                                   if key else "")
            if not instance_matches_tokens({"id": key, "kind": kind_cache[key]},
                                           instance_needles):
                continue
        if type_needles:
            norm = normalize_account_type(extra.get("account_type"))
            if norm not in type_needles:
                continue
        if account_needles:
            haystack = [text.lower() for text in target_match_texts(target)]
            if not any(token in text for token in account_needles for text in haystack):
                continue
        out.append(target)
    return out


def enabled_panel_target_ids(store: Store) -> list[int]:
    """当前所有 enabled 的 panel_sync 目标 id（调度 target_ids 的唯一来源）。"""
    return sorted(int(t["id"]) for t in store.list_targets(enabled_only=True)
                  if str(_as_dict(t.get("extra")).get("source") or "") == TARGET_SOURCE)


def panel_pending_count(store: Store) -> int:
    """待人工确认数：当前 disabled 的 panel_sync 目标个数。"""
    return sum(1 for target in store.list_targets(enabled_only=False)
               if str(_as_dict(target.get("extra")).get("source") or "") == TARGET_SOURCE
               and not target.get("enabled"))


def set_targets_enabled(store: Store, enabled: bool, *, instances: Any = None,
                        account_types: Any = None, accounts: Any = None,
                        dry_run: bool = False) -> dict[str, Any]:
    """对筛选命中的 panel_sync 目标批量启停（``--enable`` / ``--disable``）。

    ``dry_run=True`` 只报告、不写库。
    """
    targets = select_targets(store, instances=instances, account_types=account_types,
                             accounts=accounts, source=TARGET_SOURCE)
    stats: dict[str, Any] = {
        "matched": len(targets), "enabled": 0, "disabled": 0, "unchanged": 0,
        "enabled_ids": [], "disabled_ids": [], "details": [], "dry_run": bool(dry_run),
        "want": "启用" if enabled else "停用",
    }
    for target in targets:
        target_id = int(target["id"])
        if bool(target.get("enabled")) == bool(enabled):
            stats["unchanged"] += 1
            continue
        bucket = "enabled" if enabled else "disabled"
        stats[bucket] += 1
        stats[f"{bucket}_ids"].append(target_id)
        extra = _as_dict(target.get("extra"))
        stats["details"].append({
            "target_id": target_id, "name": target.get("name"),
            "model": target.get("model"), "account_id": extra.get("account_id"),
            "account_name": extra.get("account_name"),
        })
        if not dry_run:
            store.update_target(target_id, enabled=1 if enabled else 0)
    if dry_run:
        stats["targets_pending_after"] = max(
            0, panel_pending_count(store) + stats["disabled"] - stats["enabled"])
    else:
        stats["targets_pending_after"] = panel_pending_count(store)
    return stats


def apply_allowlist_to_targets(store: Store, desired: dict[tuple, dict[str, Any]],
                               *, dry_run: bool = False) -> dict[str, Any]:
    """显式按当前配置的预启用名单重算启停（命中的启用、未命中的停用）。

    只作用于 ``extra.source == "panel_sync"`` 的目标；``desired`` 里
    ``enabled=True`` 的键视为"命中名单"。
    """
    hit_keys = {key for key, fields in desired.items() if fields.get("enabled")}
    stats: dict[str, Any] = {
        "hit": len(hit_keys), "enabled": 0, "disabled": 0, "unchanged": 0,
        "enabled_ids": [], "disabled_ids": [], "details": [], "dry_run": bool(dry_run),
    }
    for target in store.list_targets(enabled_only=False):
        extra = _as_dict(target.get("extra"))
        if str(extra.get("source") or "") != TARGET_SOURCE:
            continue
        key = target_key(target.get("instance_id"), target.get("base_url"),
                         target.get("model"), extra.get("account_id"))
        want = key in hit_keys
        if bool(target.get("enabled")) == want:
            stats["unchanged"] += 1
            continue
        bucket = "enabled" if want else "disabled"
        stats[bucket] += 1
        stats[f"{bucket}_ids"].append(int(target["id"]))
        stats["details"].append({"target_id": int(target["id"]),
                                 "name": target.get("name"),
                                 "model": target.get("model"), "enabled": want})
        if not dry_run:
            store.update_target(int(target["id"]), enabled=1 if want else 0)
    return stats


# ===========================================================================
# 面板账号读取（只读；唯一接触面板的地方）
# ===========================================================================
async def fetch_instance_accounts(instance: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """读取一个面板实例的上游账号（只读，不落库）。返回 ``(账号列表, 错误说明)``。

    适配器构造方式与 ``aichecker/web/app.py`` 保持一致：凭据优先取
    ``instance.meta`` 里的同名键。
    """
    try:
        from aichecker.adapters import adapter_for
    except Exception as exc:                      # 依赖缺失/环境损坏
        return [], f"适配器不可用：{type(exc).__name__}: {exc}"

    meta = _as_dict(instance.get("meta"))
    creds = {
        "username": str(meta.get("username") or ""),
        "password": str(meta.get("password") or ""),
        "access_token": str(meta.get("access_token") or ""),
        "admin_key": str(meta.get("admin_key") or ""),
    }
    try:
        adapter = adapter_for(
            str(instance.get("kind") or "unknown"),
            str(instance.get("base_url") or ""),
            db_path=str(meta.get("db_path") or ""),
            config_path=str(meta.get("config_path") or ""),
            **creds,
        )
    except Exception as exc:
        return [], f"适配器构造失败：{type(exc).__name__}: {exc}"
    try:
        async with adapter:
            accounts = await adapter.upstream_accounts()
    except Exception as exc:
        return [], f"读取账号失败：{type(exc).__name__}: {exc}"
    return [a for a in (accounts or []) if isinstance(a, dict)], ""


# ===========================================================================
# 面板库关联（自愈：复用 deploy/link_panel_dbs.py 的 link()）
# ===========================================================================
def _db_path_of(instance: dict[str, Any]) -> str:
    return str(_as_dict(instance.get("meta")).get("db_path") or "").strip()


def _find_loaded_linker() -> Any:
    """从 ``sys.modules`` 找已经加载的 ``deploy/link_panel_dbs.py`` 模块。

    测试若先自行加载/替换了该模块（例如 monkeypatch 它的 ``link``），这里复用同一个
    对象，避免 ``spec_from_file_location`` 又加载出一份"改不到"的新副本。
    """
    try:
        target = str((pathlib.Path(PROJECT_ROOT) / "deploy" / DB_LINK_FILE).resolve()).lower()
    except OSError:                                   # pragma: no cover - 路径损坏
        return None
    for module in list(sys.modules.values()):
        if module is None or not hasattr(module, "link"):
            continue
        file = getattr(module, "__file__", None)
        if not file:
            continue
        try:
            if str(pathlib.Path(file).resolve()).lower() == target:
                return module
        except Exception:                             # pragma: no cover - 异常 __file__
            continue
    return None


def load_db_linker() -> Any:
    """加载 ``deploy/link_panel_dbs.py`` 并返回模块（带缓存）。

    加载失败直接抛异常，由 :func:`link_panel_databases` 降级为警告。
    """
    cached = globals().get("_LINK_DBS_MOD")
    if cached is not None:
        return cached
    module = _find_loaded_linker()
    if module is None:
        import importlib.util

        path = pathlib.Path(PROJECT_ROOT) / "deploy" / DB_LINK_FILE
        spec = importlib.util.spec_from_file_location(DB_LINK_MODULE, path)
        if spec is None or spec.loader is None:       # pragma: no cover - 环境损坏
            raise ImportError(f"无法加载面板库关联模块：{path}")
        module = importlib.util.module_from_spec(spec)
        saved = sys.modules.get(DB_LINK_MODULE)
        sys.modules[DB_LINK_MODULE] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if saved is None:
                sys.modules.pop(DB_LINK_MODULE, None)
            else:
                sys.modules[DB_LINK_MODULE] = saved
            raise
    globals()["_LINK_DBS_MOD"] = module
    return module


class _LinkStoreView:
    """给 ``link()`` 用的受限 Store 视图。

    * ``list_instances()`` 只返回**本次参与 sync 的实例**（其余实例不碰）；
    * ``write=False``（--dry-run / --no-discover）时 ``upsert_instance`` 变成空操作；
    * 其余方法原样透传给真实 Store。
    """

    def __init__(self, store: Store, instances: list[dict[str, Any]], *,
                 write: bool = True) -> None:
        self._store = store
        self._instances = [dict(item) for item in instances]
        self._write = bool(write)
        self.writes_skipped = 0

    def list_instances(self) -> list[dict[str, Any]]:
        return list(self._instances)

    def upsert_instance(self, kind: str, base_url: str, **fields: Any) -> int:
        if not self._write:
            self.writes_skipped += 1
            return -1
        return self._store.upsert_instance(kind=kind, base_url=base_url, **fields)

    def __getattr__(self, name: str) -> Any:          # 其余只读方法原样透传
        return getattr(self._store, name)


def db_scan_roots(cfg: Config, roots: list[str] | None = None) -> list[str]:
    """扫描根优先级：``--db-root`` > ``config.discovery.extra_scan_roots`` > ``/panels``。"""
    override = [str(item).strip() for item in (roots or []) if str(item).strip()]
    if override:
        return override
    configured = _text_list(cfg.get("discovery", "extra_scan_roots", default=[]))
    return configured or list(DEFAULT_DB_SCAN_ROOTS)


def link_panel_databases(cfg: Config, store: Store, instances: list[dict[str, Any]], *,
                         roots: list[str] | None = None, write: bool = True,
                         log: LogFn = print) -> dict[str, Any]:
    """给缺 ``meta.db_path`` 的实例补上面板库路径（复用 deploy/link_panel_dbs.py）。

    只处理 ``instances``（本次参与 sync 的实例）；``write=False`` 只报告"将关联"、
    绝不写库。模块加载失败/``link()`` 抛异常都只记警告并继续，返回汇总：
    ``linked``（新关联/将关联数）、``skipped``（未关联的参与实例数）、``write``、
    ``roots`` / ``links`` / ``skipped_detail`` / ``errors``。
    """
    scan_roots = db_scan_roots(cfg, roots)
    report: dict[str, Any] = {
        "linked": 0, "skipped": len(instances), "write": bool(write),
        "roots": scan_roots, "links": [], "skipped_detail": [], "errors": [], "note": "",
    }
    if not instances:
        report["note"] = "无参与实例：跳过 db 关联"
        return report
    if not any(not _db_path_of(instance) for instance in instances):
        report["note"] = "参与实例均已有 db_path：跳过扫描"
        return report

    try:
        linker = load_db_linker()
    except Exception as exc:
        message = (f"面板库关联模块不可用（{type(exc).__name__}: {exc}）："
                   f"跳过 db 关联，继续 sync")
        report["errors"].append(message)
        report["note"] = "link 模块加载失败（降级）"
        log(f"[警告] {message}")
        return report

    view = _LinkStoreView(store, instances, write=write)
    try:
        raw = linker.link(view, scan_roots, log=lambda message: log(f"  [db] {message}"))
    except Exception as exc:
        message = f"面板库关联失败（{type(exc).__name__}: {exc}）：继续 sync"
        report["errors"].append(message)
        report["note"] = "link 执行失败（降级）"
        log(f"[警告] {message}")
        return report

    raw = raw if isinstance(raw, dict) else {}
    links = [item for item in _as_list(raw.get("links")) if isinstance(item, dict)]
    report["links"] = links
    report["skipped_detail"] = [item for item in _as_list(raw.get("skipped"))
                                if isinstance(item, dict)]
    report["linked"] = len(links)
    report["skipped"] = max(0, len(instances) - len(links))
    report["writes_skipped"] = int(view.writes_skipped)
    if not write:
        report["note"] = "只报告未写库（--dry-run / --no-discover）"
    return report


# ===========================================================================
# SQLite 并发参数
# ===========================================================================
def apply_sqlite_pragmas(store: Store) -> str:
    """对业务库执行一次 WAL + busy_timeout，降低与 Web 进程并发写的锁冲突。"""
    try:
        with store.conn() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA busy_timeout=5000")
        return ""
    except Exception as exc:
        return f"PRAGMA 设置失败（忽略）：{type(exc).__name__}: {exc}"


# ===========================================================================
# 目标对账（幂等；不覆盖人工启停）
# ===========================================================================
def merge_target_extra(current_extra: Any, new_extra: Any) -> dict[str, Any]:
    """合并 extra：刷新本工具管理的键，保留外部手工标注的键。"""
    merged = {key: value for key, value in _as_dict(current_extra).items()
              if key not in MANAGED_EXTRA_KEYS}
    merged.update(_as_dict(new_extra))
    return merged


def reconcile_targets(store: Store, desired: dict[tuple, dict[str, Any]],
                      *, dry_run: bool = False) -> dict[str, Any]:
    """把"面板/配置推导出的目标集合"与库中目标对齐。

    * 不存在相同键 ``(instance_id, base_url, model, account_id)`` → 新建：
      ``enabled`` 取 desired 的值（命中预启用名单才 1，否则 0 = 待人工确认）；
    * 已存在 → 复用并刷新名称/协议/key/extra（含 account_type / account_name
      回填），**绝不修改 enabled** —— 人工/Web 的启停是运行时唯一权威，
      要按配置重算请用 ``--apply-allowlist``；
    * 旧的"配置里没有就把目标 enabled 置 0"逻辑已删除：不再自动禁用任何目标，
      也不删除（保留历史运行记录）。
    """
    stats: dict[str, Any] = {
        "targets_created": 0, "targets_created_enabled": 0, "targets_created_pending": 0,
        "targets_reused": 0, "targets_reused_enabled": 0, "targets_reused_disabled": 0,
        "targets_updated": 0, "desired_enabled": 0, "desired_pending": 0,
        "target_ids": [], "created": [], "reused": [], "updated": [],
    }
    index: dict[tuple, dict[str, Any]] = {}
    for target in store.list_targets(enabled_only=False):
        account_id = str(_as_dict(target.get("extra")).get("account_id") or "")
        if not account_id:
            continue
        key = target_key(target.get("instance_id"), target.get("base_url"),
                         target.get("model"), account_id)
        index.setdefault(key, target)

    for key, fields in desired.items():
        if fields.get("enabled"):
            stats["desired_enabled"] += 1
        else:
            stats["desired_pending"] += 1
        current = index.get(key)
        if current is None:
            stats["targets_created"] += 1
            if fields.get("enabled"):
                stats["targets_created_enabled"] += 1
            else:
                stats["targets_created_pending"] += 1
            entry = {"target_id": None, "name": fields.get("name"),
                     "model": fields.get("model"), "base_url": fields.get("base_url"),
                     "enabled": bool(fields.get("enabled"))}
            if dry_run:
                entry["dry"] = True
                stats["created"].append(entry)
                continue
            target_id = store.add_target(**fields)
            entry["target_id"] = target_id
            stats["created"].append(entry)
            stats["target_ids"].append(target_id)
            continue

        target_id = int(current["id"])
        stats["targets_reused"] += 1
        stats["target_ids"].append(target_id)
        if current.get("enabled"):
            stats["targets_reused_enabled"] += 1
        else:
            stats["targets_reused_disabled"] += 1
        updates: dict[str, Any] = {}
        for field in ("name", "protocol", "api_key", "declared_model"):
            new_value = fields.get(field)
            if new_value in (None, "") or current.get(field) == new_value:
                continue
            updates[field] = new_value
        merged_extra = merge_target_extra(current.get("extra"), fields.get("extra"))
        if merged_extra != _as_dict(current.get("extra")):
            updates["extra"] = merged_extra
        # 注意：这里绝不设置 updates["enabled"] —— sync 永不覆盖人工启停。
        if updates:
            stats["targets_updated"] += 1
            stats["updated"].append({"target_id": target_id, "fields": sorted(updates)})
            if not dry_run:
                store.update_target(target_id, **updates)
        stats["reused"].append({"target_id": target_id, "name": fields.get("name"),
                                "model": fields.get("model"),
                                "enabled": bool(current.get("enabled"))})

    stats["target_ids"] = sorted({int(t) for t in stats["target_ids"]})
    stats["target_count"] = len(desired)
    return stats


# ===========================================================================
# 调度维护（唯一一条，且用 suite 哨兵标识）
# ===========================================================================
def find_managed_schedule(schedules: list[dict[str, Any]]) -> dict[str, Any] | None:
    """找到本工具维护的调度：suite 内含哨兵项 SCHEDULE_TAG。"""
    for schedule in schedules:
        suite = [str(item) for item in _as_list(schedule.get("suite"))]
        if SCHEDULE_TAG in suite:
            return schedule
    return None


def manage_schedule(store: Store, target_ids: list[Any], suite_patrol: list[str],
                    interval_minutes: int, *, dry_run: bool = False) -> dict[str, Any]:
    """维护唯一一条调度：``target_ids`` 应为**当前 enabled 的 panel_sync 目标**。

    * 存在则更新（目标集合/suite/间隔），不存在则创建；
    * ``target_ids`` 为空（无启用目标）→ 不创建空调度；已有调度置 ``enabled=0``
      并清空 target_ids，汇报"当前无启用目标，巡检已暂停"；
    * ``--dry-run`` 时允许 ids 里含 ``None`` 占位（预测的新建目标），只报告不写库。
    """
    suite = [SCHEDULE_TAG] + [s for s in suite_patrol if s != SCHEDULE_TAG]
    interval = max(1, int(interval_minutes or 30))
    current = find_managed_schedule(store.list_schedules())
    ids = list(target_ids)
    clean_ids = _int_list(ids)

    if not ids:
        note = "当前无启用目标，巡检已暂停"
        if current is None:
            return {"id": None, "created": False, "changed": False, "paused": True,
                    "target_count": 0, "interval_minutes": interval,
                    "next_run_at": None, "note": note}
        changed = (
            bool(current.get("enabled"))
            or bool(_int_list(current.get("target_ids")))
            or [str(s) for s in _as_list(current.get("suite"))] != suite
            or int(current.get("interval_minutes") or 0) != interval
        )
        if changed and not dry_run:
            store.update_schedule(int(current["id"]), target_ids=[], suite=suite,
                                  interval_minutes=interval, enabled=0)
        return {"id": current.get("id"), "created": False, "changed": bool(changed),
                "paused": True, "target_count": 0, "interval_minutes": interval,
                "next_run_at": None, "note": note}

    if current is None:
        if dry_run:
            return {"id": None, "created": True, "changed": True, "dry": True,
                    "target_count": len(ids), "interval_minutes": interval,
                    "next_run_at": time.time() + interval * 60,
                    "suite": suite, "note": "dry-run：将创建调度"}
        schedule_id = store.add_schedule(clean_ids, suite, interval)
        created = next((s for s in store.list_schedules()
                        if int(s.get("id") or 0) == int(schedule_id)), {})
        return {"id": schedule_id, "created": True, "changed": True,
                "target_count": len(ids), "interval_minutes": interval,
                "next_run_at": created.get("next_run_at"), "suite": suite,
                "note": "已创建调度"}

    changed = (
        _int_list(current.get("target_ids")) != clean_ids
        or len(clean_ids) != len(ids)          # dry-run 的 None 占位 = 有新目标要加入
        or [str(s) for s in _as_list(current.get("suite"))] != suite
        or int(current.get("interval_minutes") or 0) != interval
        or not current.get("enabled")
    )
    if changed and not dry_run:
        store.update_schedule(int(current["id"]), target_ids=clean_ids,
                              suite=suite, interval_minutes=interval, enabled=1)
    result = {"id": int(current["id"]), "created": False, "changed": changed,
              "target_count": len(ids), "interval_minutes": interval,
              "next_run_at": current.get("next_run_at"), "suite": suite,
              "note": ("已更新调度" if changed else "调度无变化（无需更新）")}
    if changed and dry_run:
        result["dry"] = True
        result["note"] = "dry-run：将更新调度"
    return result


def refresh_schedule(store: Store, panel_conf: dict[str, Any], *, dry_run: bool = False,
                     predicted_enabled_ids: list[int] | None = None,
                     predicted_new_enabled: int = 0) -> dict[str, Any]:
    """按"当前 enabled 的 panel_sync 目标"重算唯一调度（每轮 sync 末尾都调用）。

    ``dry_run`` 下库未更新：``predicted_enabled_ids`` 给出预测的完整启用集合
    （调用方基于当前库状态 + 本轮变更算好）；不传则退回当前库状态。
    """
    defaults = _as_dict(panel_conf.get("defaults"))
    suite_patrol = _text_list(defaults.get("suite_patrol"))
    interval_minutes = int(defaults.get("interval_minutes") or 30)
    if dry_run and predicted_enabled_ids is not None:
        ids: list[Any] = sorted({int(i) for i in predicted_enabled_ids})
    else:
        ids = list(enabled_panel_target_ids(store))
    if dry_run:
        ids = list(ids) + [None] * max(0, int(predicted_new_enabled or 0))
    return manage_schedule(store, ids, suite_patrol, interval_minutes, dry_run=dry_run)


# ===========================================================================
# 主流程：sync
# ===========================================================================
async def sync(cfg: Config, store: Store, panel_conf: dict[str, Any], *,
               do_discover: bool = True, dry_run: bool = False,
               dump_accounts: bool = False, limit: int = 0,
               db_roots: list[str] | None = None,
               log: LogFn = print, config_reason: str = "",
               apply_allowlist: bool = False,
               filter_instances: list[str] | None = None,
               filter_account_types: list[str] | None = None,
               filter_accounts: list[str] | None = None,
               cleanup_stale: bool = True,
               stale_run_minutes: int | None = None) -> dict[str, Any]:
    """发现 → 关联面板库 → 读账号 → 类型/调度过滤 → 全模型建目标 → 维护调度。

    目标集合 = 每个合格账号（类型命中 ``defaults.account_types`` 或
    ``--account-type``、在调度中、命中 ``--account`` 过滤）× 它声明/可用的**所有
    模型**。新建目标默认 ``enabled=0``，仅命中配置 ``accounts`` 预启用名单
    （``models`` 含该模型或 ``"*"``）才 ``enabled=1``；已存在目标的 ``enabled``
    永不被本函数修改（``apply_allowlist=True`` 时才显式重算）。

    真实写库的轮次会先做一次僵尸 run 清理（``cleanup_stale=True``，阈值取
    ``--stale-run-minutes`` > ``defaults.stale_run_minutes`` > 90，``0``=禁用）；
    ``--dry-run`` 只报告"将清理 N 个"，不写库。
    """
    report: dict[str, Any] = {
        "ok": True, "dry_run": bool(dry_run), "config_valid": True,
        "scan_enabled": True, "config_reason": str(config_reason or ""),
        "config_accounts": 0, "allowlist_entries": 0,
        "account_types": [], "instances_total": 0, "instances_selected": 0,
        "instances_panel_filtered": 0, "instances_cli_filtered": 0,
        "accounts_total": 0, "accounts_apikey": 0, "accounts_type_eligible": 0,
        "accounts_scheduling": 0, "accounts_considered": 0, "config_hits": 0,
        "models_total": 0, "desired_enabled": 0, "desired_pending": 0,
        "targets_created": 0, "targets_created_enabled": 0,
        "targets_created_pending": 0, "targets_reused": 0,
        "targets_reused_enabled": 0, "targets_reused_disabled": 0,
        "targets_updated": 0, "targets_pending": 0, "targets_disabled": 0,
        "target_ids": [], "schedule": {}, "db_link": {}, "skipped": [],
        "stale_runs": {}, "orphan_enabled_targets": [],
        "skip_histogram": {}, "errors": [], "notes": [],
    }
    skip_hist: dict[str, int] = report["skip_histogram"]
    skipped: list[dict[str, Any]] = report["skipped"]

    def note_skip(category: str, detail: str = "", quiet: bool = False, **info: Any) -> None:
        skip_hist[category] = skip_hist.get(category, 0) + 1
        if not quiet:
            skipped.append({"reason": category, "detail": detail, **info})

    defaults = _as_dict(panel_conf.get("defaults"))
    entries = [e for e in _as_list(panel_conf.get("accounts")) if isinstance(e, dict)]
    report["config_accounts"] = len(entries)
    report["allowlist_entries"] = len(entries)

    # 配置可用性：文件缺失/不可读 → no-op 安全边界；空文件/空名单是**有效配置**
    # （空名单只是"没有任何目标被预启用"，仍照常扫描）。
    config_ok = not config_reason
    scan_flag = _flag(defaults.get("scan_enabled"))
    scan_enabled = True if scan_flag is None else bool(scan_flag)
    report["config_valid"] = bool(config_ok)
    report["scan_enabled"] = bool(scan_enabled)
    apply_needed = bool(apply_allowlist) and config_ok
    read_needed = bool(config_ok and (scan_enabled or dump_accounts or apply_needed))

    if not config_ok:
        if not dump_accounts:
            reason = config_reason or "配置不可读：不建目标、不创建调度（安全边界）"
            report["notes"].append(reason)
            if apply_allowlist:
                report["notes"].append("--apply-allowlist 需要有效配置：本轮跳过")
            skip_hist[SKIP_EMPTY_CONFIG] = 1
            log(f"[跳过] {reason}")
            return report
        report["notes"].append("配置不可读：仅 dump（未建目标、未改调度）")
    elif not read_needed:
        note = ("defaults.scan_enabled=false：不扫描、不建目标"
                "（--list/--enable/--disable/--apply-allowlist 仍可用）")
        report["notes"].append(note)
        skip_hist[SKIP_SCAN_DISABLED] = 1
        log(f"[跳过] {note}")
        return report

    cfg.ensure_dirs()
    pragma_error = apply_sqlite_pragmas(store)
    if pragma_error:
        report["errors"].append(pragma_error)

    panels_default = _text_list(defaults.get("panels")) or list(DEFAULT_PANELS)
    allowed_types = effective_account_types(defaults, filter_account_types)
    report["account_types"] = allowed_types
    suite_patrol = _text_list(defaults.get("suite_patrol"))
    interval_minutes = int(defaults.get("interval_minutes") or 30)
    protocol_default = str(defaults.get("protocol") or "")
    if not suite_patrol:
        report["notes"].append("defaults.suite_patrol 为空：调度 suite 只含哨兵项，不会真正巡检")

    if do_discover:
        try:
            from aichecker.discovery.scanner import discover_all
            discovery = await discover_all(cfg, store)
            report["discovery"] = {
                "instances": len(discovery.get("instances") or []),
                "databases": len(discovery.get("databases") or []),
                "errors": [str(e) for e in (discovery.get("errors") or [])],
            }
        except Exception as exc:
            message = f"发现失败（忽略，继续用库中实例）：{type(exc).__name__}: {exc}"
            report["errors"].append(message)
            report["discovery"] = {"instances": 0, "errors": [str(exc)]}
            log(f"[警告] {message}")

    all_instances = store.list_instances()
    report["instances_total"] = len(all_instances)
    instances = [i for i in all_instances if panel_selected(i.get("kind"), panels_default)]

    def count_instances() -> None:
        report["instances_selected"] = len(instances)
        report["instances_panel_filtered"] = len(all_instances) - len(
            [i for i in all_instances if panel_selected(i.get("kind"), panels_default)])

    count_instances()
    if report["instances_panel_filtered"]:
        skip_hist[PANEL_FILTERED] = report["instances_panel_filtered"]
    if filter_instances:
        narrowed = [i for i in instances
                    if instance_matches_tokens(i, filter_instances)]
        report["instances_cli_filtered"] = len(instances) - len(narrowed)
        if report["instances_cli_filtered"]:
            skip_hist[INSTANCE_FILTERED] = report["instances_cli_filtered"]
        instances = narrowed
        report["instances_selected"] = len(instances)

    # ---- 面板库关联（自愈：读账号前补齐 meta.db_path） ---------------------
    # --dry-run / --no-discover 只报告"将关联"，绝不写库。
    write_links = not dry_run and do_discover
    report["db_link"] = link_panel_databases(
        cfg, store, instances, roots=db_roots, write=write_links, log=log)
    if write_links and report["db_link"].get("links"):
        # 重新读取实例，让下面的账号读取用上新写入的 db_path。
        all_instances = store.list_instances()
        instances = [i for i in all_instances if panel_selected(i.get("kind"), panels_default)]
        if filter_instances:
            instances = [i for i in instances
                         if instance_matches_tokens(i, filter_instances)]
        count_instances()
        report["instances_selected"] = len(instances)

    # ---- 收集账号（只读面板） ---------------------------------------------
    scanned_instances = {_int_or_none(i.get("id")) for i in instances}
    scanned_instances.discard(None)
    collected: list[dict[str, Any]] = []
    fetch_failed: set[int] = set()
    for instance in instances:
        accounts, error = await fetch_instance_accounts(instance)
        if error:
            message = (f"实例 #{instance.get('id')} {instance.get('kind')} "
                       f"{instance.get('base_url')}：{error}")
            report["errors"].append(message)
            log(f"[警告] {message}")
            failed_id = _int_or_none(instance.get("id"))
            if failed_id is not None:
                fetch_failed.add(failed_id)
        report["accounts_total"] += len(accounts)
        if dump_accounts:
            log(f"  实例 #{instance.get('id')} [{instance.get('kind')}] "
                f"{instance.get('base_url')} → 账号 {len(accounts)} 个")
        for account in accounts:
            scheduling, why = account_scheduling_state(account)
            kind = instance.get("kind")
            type_norm = account_type_info(account, kind)[0]
            type_ok, type_check_why = account_type_check(account, kind, allowed_types)
            if account_is_apikey(account, kind):
                report["accounts_apikey"] += 1
            if type_ok:
                report["accounts_type_eligible"] += 1
            if dump_accounts:
                log("    - " + json.dumps(sanitize_account_for_dump(account),
                                          ensure_ascii=False, default=str)[:900])
                log(f"      调度判定：{'调度中' if scheduling else '非调度'} ← {why}")
                log(f"      类型判定：{type_check_why}（允许类型 {allowed_types}）")
            collected.append({
                "instance": instance, "account": account, "scheduling": scheduling,
                "scheduling_reason": why, "type_norm": type_norm,
                "type_ok": type_ok, "type_check_reason": type_check_why,
            })

    # ---- 已启用但账号已不在面板调度中的目标（只警告，绝不自动停用） ---------
    # 面板里被停用/删除的账号会从"正在调度中"集合消失，但人工启用过的目标仍会被
    # 巡检（继续花钱）。这里只把它列进汇报：enabled 是人工权威，本工具不自动改。
    scheduling_pairs: set[tuple[int, str]] = set()
    for item in collected:
        if not item["scheduling"]:
            continue
        pair_instance = _int_or_none(item["instance"].get("id"))
        pair_account = str(item["account"].get("id") or "")
        if pair_instance is not None and pair_account:
            scheduling_pairs.add((pair_instance, pair_account))
    orphan_enabled: list[dict[str, Any]] = []
    for target in store.list_targets(enabled_only=True):
        extra = _as_dict(target.get("extra"))
        if str(extra.get("source") or "") != TARGET_SOURCE:
            continue
        target_instance = _int_or_none(target.get("instance_id"))
        target_account = str(extra.get("account_id") or "")
        # 本轮未扫到的实例 / 面板读取失败的实例 / 无 account_id 的旧目标：无法判定。
        if (target_instance is None or target_instance not in scanned_instances
                or target_instance in fetch_failed or not target_account):
            continue
        if (target_instance, target_account) in scheduling_pairs:
            continue
        orphan_enabled.append({
            "target_id": int(target["id"]),
            "instance_id": target_instance,
            "account_id": target_account,
            "account_name": str(extra.get("account_name") or ""),
            "model": target.get("model"),
        })
    orphan_enabled.sort(key=lambda item: item["target_id"])
    report["orphan_enabled_targets"] = orphan_enabled
    if orphan_enabled:
        report["notes"].append(
            f"{len(orphan_enabled)} 个已启用目标对应的账号已不在面板调度中"
            f"（可能已被面板停用/删除）；本工具不会自动停用，"
            f"如需清理可执行 --disable --account <账号>")

    active = [item for item in collected if item["scheduling"]]
    report["accounts_scheduling"] = len(active)
    if limit and limit > 0 and len(active) > limit:
        report["notes"].append(f"--limit {limit}：仅处理前 {limit} 个调度中账号")
        active = active[:limit]
    report["accounts_considered"] = len(active)

    # ---- 期望目标集合：合格账号 × 全部模型 --------------------------------
    desired: dict[tuple, dict[str, Any]] = {}
    account_targets = _account_targets_module()

    def entries_for(instance: dict[str, Any], account: dict[str, Any]) -> list[dict[str, Any]]:
        hits = []
        for entry in entries:
            entry_panels = _text_list(entry.get("panels")) or panels_default
            if not panel_selected(instance.get("kind"), entry_panels):
                continue
            if account_matches(account, entry.get("match")):
                hits.append(entry)
        return hits

    def handle(item: dict[str, Any]) -> None:
        instance, account = item["instance"], item["account"]
        account_id = str(account.get("id") or "")
        account_name = account_label(account)
        base_info = {"instance_id": instance.get("id"), "panel": instance.get("kind"),
                     "account_id": account_id, "account": account_name,
                     "account_type": item["type_norm"]}
        hits = entries_for(instance, account)
        if filter_accounts and not account_matches_tokens(account, filter_accounts):
            note_skip(SKIP_ACCOUNT_FILTER, detail="未命中 --account 过滤",
                      quiet=not hits, **base_info)
            return
        if not item["type_ok"]:
            # 非合格类型：只记跳过原因，绝不建目标。
            note_skip(SKIP_ACCOUNT_TYPE, detail=item["type_check_reason"],
                      quiet=not hits, **base_info)
            return
        if not item["scheduling"]:
            if hits:
                note_skip(SKIP_NOT_SCHEDULING, detail=item["scheduling_reason"], **base_info)
            else:
                note_skip(SKIP_FILTERED_QUIET, detail=item["scheduling_reason"],
                          quiet=True, **base_info)
            return
        models = account_models(account, instance.get("kind"))
        if not models:
            note_skip(SKIP_NO_MODELS, detail="账号未声明可用模型（无可建目标）",
                      quiet=not hits, **base_info)
            return
        for entry in hits:
            report["config_hits"] += 1
            if _text_list(entry.get("suite")):
                report["notes"].append(
                    f"配置项 {entry.get('match')} 的 suite 覆盖已写入目标 extra.suite_override；"
                    f"共享调度统一使用 defaults.suite_patrol")
        for model in models:
            seed_entry = next((e for e in hits if entry_seeds_model(e, model)), None)
            chosen = seed_entry if seed_entry is not None else (hits[0] if hits else None)
            match_text = str((chosen or {}).get("match") or "")
            protocol = str((chosen or {}).get("protocol") or protocol_default or "")
            entry_suite = _text_list((chosen or {}).get("suite"))
            plan = account_targets.account_to_target(
                account, model=model, protocol_override=protocol,
                instance_id=instance.get("id"))
            if not plan.get("ok"):
                detail = str(plan.get("reason") or "未知原因")
                credential_note = str(account.get("credential_note") or "")
                if credential_note:
                    detail = f"{detail}；{credential_note}"
                note_skip(SKIP_NO_PLAN, detail=detail, model=model,
                          match=match_text, **base_info)
                continue
            extra = dict(plan.get("extra") or {})
            extra.update({
                "source": TARGET_SOURCE,
                "config_match": match_text,
                "account_id": str(plan.get("account_id") or account_id),
                "account_type": item["type_norm"] or ACCOUNT_TYPE_APIKEY,
                "account_name": account_name,
                "model": model,
            })
            if entry_suite:
                extra["suite_override"] = entry_suite
            fields = {
                "instance_id": instance.get("id"),
                "channel_id": None,
                "name": plan.get("name") or f"{account_name}:{model}",
                "protocol": plan.get("protocol") or protocol or "openai_chat",
                "base_url": plan.get("base_url") or "",
                "api_key": plan.get("api_key") or "",
                "model": plan.get("model") or model,
                "headers": {},
                "declared_model": plan.get("declared_model") or model,
                # 默认不启用：仅命中预启用名单（含 "*" 通配）的新目标才 enabled=1。
                "enabled": seed_entry is not None,
                "extra": extra,
            }
            key = target_key(instance.get("id"), fields["base_url"],
                             fields["model"], extra["account_id"])
            desired[key] = fields

    for item in collected:
        if not item["scheduling"]:
            handle(item)
    for item in active:
        handle(item)

    # ---- 目标对账 + 调度维护 ----------------------------------------------
    # 仅 dump（配置不可读 / scan_enabled=false 且无显式操作）到此提前返回，绝不写库。
    build_targets = bool(config_ok and scan_enabled)
    if not build_targets and not apply_needed:
        report["notes"].append("仅 dump：未建目标、未改调度")
        return report

    # ---- 僵尸 run 清理（重启/崩溃遗留，默认开启） --------------------------
    # 只在本轮真实写库的路径上执行；--dry-run 只报告"将清理 N 个"；只改 runs 行。
    stale_threshold = effective_stale_run_minutes(defaults, stale_run_minutes)
    if not cleanup_stale:
        stale_threshold = 0
    report["stale_runs"] = cleanup_stale_runs(store, stale_threshold, dry_run=dry_run)
    if report["stale_runs"]["cleaned"]:
        report["notes"].append(
            f"僵尸运行清理：{report['stale_runs']['cleaned']} 个超时未结束的 run "
            f"已记为 failed（阈值 {report['stale_runs']['threshold_minutes']} 分钟）")

    if build_targets:
        stats = reconcile_targets(store, desired, dry_run=dry_run)
        report.update({key: stats[key] for key in (
            "targets_created", "targets_created_enabled", "targets_created_pending",
            "targets_reused", "targets_reused_enabled", "targets_reused_disabled",
            "targets_updated", "target_ids", "target_count")})
        report["created"] = stats["created"]
        report["reused"] = stats["reused"]
        report["updated"] = stats["updated"]
        report["models_total"] = len(desired)
        if not entries:
            report["notes"].append(
                "accounts 为空：没有任何目标被预启用（仍照常扫描；"
                "新建目标全部待人工确认）")
    else:
        report["notes"].append(
            "defaults.scan_enabled=false：未扫描建目标（仅按名单重算启停）")
    report["desired_enabled"] = sum(1 for fields in desired.values()
                                    if fields.get("enabled"))
    report["desired_pending"] = len(desired) - report["desired_enabled"]

    # ---- 显式按配置名单重算启停（仅 --apply-allowlist） --------------------
    allow_stats: dict[str, Any] | None = None
    if apply_allowlist:
        allow_stats = apply_allowlist_to_targets(store, desired, dry_run=dry_run)
        report["apply_allowlist"] = allow_stats
        report["targets_enabled"] = allow_stats["enabled"]
        report["targets_disabled"] = allow_stats["disabled"]
        if allow_stats["enabled"] or allow_stats["disabled"]:
            report["notes"].append(
                f"--apply-allowlist：启用 {allow_stats['enabled']} 个、"
                f"停用 {allow_stats['disabled']} 个（仅 panel_sync 目标）")

    # ---- 待人工确认（disabled 的 panel_sync 目标） -------------------------
    pending_now = panel_pending_count(store)
    if dry_run:
        delta = (allow_stats["disabled"] - allow_stats["enabled"]) if allow_stats else 0
        report["targets_pending"] = max(
            0, pending_now + stats["targets_created_pending"] + delta)
    else:
        report["targets_pending"] = pending_now

    # ---- 调度：target_ids 只含当前 enabled 的 panel_sync 目标（每轮重算） --
    if dry_run:
        predicted = set(enabled_panel_target_ids(store))
        if allow_stats:
            predicted |= {int(i) for i in allow_stats["enabled_ids"]}
            predicted -= {int(i) for i in allow_stats["disabled_ids"]}
        report["schedule"] = refresh_schedule(
            store, panel_conf, dry_run=True, predicted_enabled_ids=sorted(predicted),
            predicted_new_enabled=stats["targets_created_enabled"])
    else:
        report["schedule"] = refresh_schedule(store, panel_conf, dry_run=False)
    if report["schedule"].get("note"):
        report["notes"].append(report["schedule"]["note"])
    report["ok"] = not report["errors"]
    return report


# ===========================================================================
# 首轮全量（幂等）
# ===========================================================================
def suite_matches(run_suite: Any, suite: list[str]) -> bool:
    """比较两次 suite（顺序不敏感）。"""
    return sorted(str(x) for x in _as_list(run_suite)) == sorted(str(x) for x in suite)


def find_blocking_run(store: Store, target_id: int, suite: list[str],
                      statuses: tuple[str, ...] = ("queued", "running", "done")
                      ) -> dict[str, Any] | None:
    """该目标是否已有同 suite 的在跑/已完成运行（幂等跳过依据）。"""
    for run in store.list_runs(limit=100, target_id=target_id):
        if str(run.get("status") or "") in statuses and suite_matches(run.get("suite"), suite):
            return run
    return None


def cleanup_stale_runs(store: Store, minutes: int, *, dry_run: bool = False,
                       now: float | None = None) -> dict[str, Any]:
    """把进程重启/崩溃遗留的僵尸 run 收敛为 ``failed``（清理不动证据）。

    run 的执行协程存活在 web 进程内；容器/进程重启后 ``queued`` / ``running``
    的 run 永远不会结束，会让运行历史出现永远"运行中"的脏数据，并让
    ``find_blocking_run`` 把它们当成"已有运行"，导致目标再也不跑全量。

    * 只匹配 ``created_at < now - minutes*60`` 的未结束 run，**绝不碰**仍在跑的
      年轻 run；``queued`` 与 ``running`` 一并清理（二者都没有执行者）。
    * ``minutes <= 0`` → 禁用（不查库、不改库）；``dry_run=True`` 只报告将清理
      的 id，不写库。
    * 只更新 runs 行（status/finished_at/error），**不删** findings/results/
      probe_records，保留证据。

    返回 ``{threshold_minutes, matched, cleaned, ids, dry_run, disabled}``。
    """
    now_ts = time.time() if now is None else float(now)
    threshold = int(minutes or 0)
    result: dict[str, Any] = {
        "threshold_minutes": threshold, "matched": 0, "cleaned": 0,
        "ids": [], "dry_run": bool(dry_run), "disabled": threshold <= 0,
    }
    if threshold <= 0:
        return result
    cutoff = now_ts - threshold * 60
    placeholders = ", ".join("?" for _ in UNFINISHED_RUN_STATUSES)
    rows = store.query(
        f"SELECT id, target_id, status, created_at FROM runs"
        f" WHERE status IN ({placeholders}) AND created_at < ? ORDER BY id",
        (*UNFINISHED_RUN_STATUSES, cutoff))
    result["ids"] = [int(row["id"]) for row in rows]
    result["matched"] = len(rows)
    if dry_run:
        return result
    for row in rows:
        store.update_run(int(row["id"]), status="failed", finished_at=now_ts,
                         error=STALE_RUN_ERROR)
        result["cleaned"] += 1
    return result


def _overall_of(run: dict[str, Any]) -> Any:
    summary = run.get("summary")
    if isinstance(summary, str):
        try:
            summary = json.loads(summary)
        except Exception:
            summary = {}
    if isinstance(summary, dict):
        return summary.get("overall_status")
    return None


def _target_adapter_creds(store: Store, target: dict[str, Any]) -> dict[str, str] | None:
    """目标所属实例的适配器凭据（取法与 fetch_instance_accounts 一致；从不打印）。"""
    instance = (store.get_instance(int(target["instance_id"]))
                if target.get("instance_id") else None)
    if not instance:
        return None
    meta = _as_dict(instance.get("meta"))
    return {
        "username": str(meta.get("username") or ""),
        "password": str(meta.get("password") or ""),
        "access_token": str(meta.get("access_token") or ""),
        "admin_key": str(meta.get("admin_key") or ""),
    }


def _load_engine_class() -> Any:
    """引擎类（延迟导入；导入失败由 full_run 记为错误）。

    测试可 monkeypatch 本函数，或直接给本模块塞一个 ``Engine`` 属性。
    """
    cached = globals().get("Engine")
    if cached is not None:
        return cached
    from aichecker.engine.runner import Engine as engine_cls
    return engine_cls


async def full_run(cfg: Config, store: Store, panel_conf: dict[str, Any], *,
                   limit: int = 0, dry_run: bool = False, parallel: int = 1,
                   log: LogFn = print) -> dict[str, Any]:
    """对所有已同步目标跑一次 ``defaults.suite_full``（幂等：已有同 suite 运行则跳过）。

    ``parallel >= 2``：用 ``Engine.start_run``（非阻塞）滚动并发，同时最多 ``parallel``
    个 run，某个 run 进入 done/failed/canceled 就补下一个；单个 run 超过
    ``RUN_TIMEOUT_S`` 记为该目标的 ``timeout``（不牵连整批）。Ctrl-C 时把已启动
    未完成的 run 记为 ``interrupted`` 并返回（不主动调 cancel）。``parallel <= 1``
    保持原有逐个串行语义。

    汇总 ``ran`` 每项含 ``target_id / run_id / status / overall_status``。
    """
    defaults = _as_dict(panel_conf.get("defaults"))
    suite = _text_list(defaults.get("suite_full"))
    work = max(1, int(parallel or 1))
    report: dict[str, Any] = {"suite": suite, "ran": [], "skipped": [],
                              "would_run": [], "errors": [], "notes": [],
                              "not_started": [], "parallel": work, "interrupted": False}
    if not suite:
        report["errors"].append("defaults.suite_full 为空：未执行全量检测")
        return report

    targets = [t for t in store.list_targets(enabled_only=True)
               if str(_as_dict(t.get("extra")).get("source") or "") == TARGET_SOURCE]
    if limit and limit > 0:
        targets = targets[:limit]
    report["targets"] = len(targets)

    if dry_run:
        for target in targets:
            if find_blocking_run(store, int(target["id"]), suite) is None:
                report["would_run"].append(int(target["id"]))
        log(f"[dry-run] 将对 {len(report['would_run'])} 个目标跑 suite_full（{len(suite)} 项）")
        return report

    try:
        engine = _load_engine_class()(cfg, store)
    except Exception as exc:
        report["errors"].append(f"引擎不可用（缺少运行依赖）：{type(exc).__name__}: {exc}")
        return report

    # 幂等：已有同 suite 运行（queued/running/done）的目标先摘出去。
    pending: list[dict[str, Any]] = []
    for target in targets:
        target_id = int(target["id"])
        blocking = find_blocking_run(store, target_id, suite)
        if blocking is not None:
            report["skipped"].append({
                "target_id": target_id, "run_id": blocking.get("id"),
                "reason": f"已有同 suite 运行 #{blocking.get('id')}（{blocking.get('status')}）"})
            continue
        pending.append(target)

    if work == 1:                                   # 串行：保持原有语义
        for target in pending:
            target_id = int(target["id"])
            adapter_creds = _target_adapter_creds(store, target)
            try:
                log(f"  → 全量检测 target #{target_id} {target.get('name')}（{len(suite)} 项）")
                run_id = await engine.run_and_wait(target_id, list(suite), None,
                                                   adapter_creds, timeout_s=RUN_TIMEOUT_S)
                run = store.get_run(run_id) or {}
                report["ran"].append({"target_id": target_id, "run_id": run_id,
                                      "status": run.get("status"),
                                      "overall_status": _overall_of(run)})
            except Exception as exc:
                message = f"target #{target_id} 全量检测失败：{type(exc).__name__}: {exc}"
                report["errors"].append(message)
                log(f"[警告] {message}")
        return report

    # ---- 并行：start_run 滚动补充，最多 work 个同时跑 ----------------------
    queue = list(pending)
    running: dict[int, dict[str, Any]] = {}

    def finish(info: dict[str, Any], status: str, run: dict[str, Any] | None = None,
               note: str = "") -> None:
        report["ran"].append({"target_id": info["target_id"], "run_id": info["run_id"],
                              "status": status, "overall_status": _overall_of(run or {})})
        log(f"  ← 完成 target #{info['target_id']} {info.get('name') or ''}"
            f"：status={status}{note}")

    if queue:
        log(f"[并行] {work} 路并发、{len(queue)} 个目标，单 run 超时 {RUN_TIMEOUT_S:.0f}s")
    try:
        while queue or running:
            while queue and len(running) < work:
                target = queue[0]
                target_id = int(target["id"])
                try:
                    adapter_creds = _target_adapter_creds(store, target)
                    run_id = engine.start_run(target_id, list(suite), None, adapter_creds)
                except Exception as exc:            # 单个目标启动失败：只影响它自己
                    queue.pop(0)
                    message = f"target #{target_id} 启动失败：{type(exc).__name__}: {exc}"
                    report["errors"].append(message)
                    report["ran"].append({"target_id": target_id, "run_id": None,
                                          "status": "failed", "overall_status": None})
                    log(f"[警告] {message}")
                    continue
                queue.pop(0)                        # 启动成功才出队（中断时留在 not_started）
                running[run_id] = {"run_id": run_id, "target_id": target_id,
                                   "name": target.get("name"), "started_at": time.time()}
                log(f"  → 开始 target #{target_id} {target.get('name')}"
                    f"（并行 {len(running)}/{work}，run #{run_id}）")
            progressed = False
            for run_id in list(running):
                info = running[run_id]
                run = store.get_run(run_id) or {}
                status = str(run.get("status") or "")
                if status in ("done", "failed", "canceled"):
                    del running[run_id]
                    finish(info, status, run)
                    progressed = True
                    continue
                if time.time() - info["started_at"] > RUN_TIMEOUT_S:
                    canceled = False
                    cancel = getattr(engine, "cancel", None)
                    if callable(cancel):
                        try:
                            canceled = bool(cancel(run_id))
                        except Exception:           # 取消失败不影响记录
                            canceled = False
                    del running[run_id]
                    finish(info, "timeout", run,
                           note=f"（超过 {RUN_TIMEOUT_S:.0f}s，"
                                + ("已请求取消）" if canceled else "未取消）"))
                    progressed = True
            if running and not progressed:
                await asyncio.sleep(PARALLEL_POLL_S)
    except KeyboardInterrupt:
        report["interrupted"] = True
        report["notes"].append("收到 Ctrl-C：已启动的未完成 run 记为 interrupted（不主动取消）")
        for run_id, info in sorted(running.items()):
            report["ran"].append({"target_id": info["target_id"], "run_id": run_id,
                                  "status": "interrupted", "overall_status": None})
            log(f"  ← 中断 target #{info['target_id']} {info.get('name') or ''}"
                f"：run #{run_id} 已启动未完成（未取消）")
        running.clear()
        report["not_started"] = [int(target["id"]) for target in queue]
        if report["not_started"]:
            report["notes"].append(f"未启动目标：{report['not_started']}")
    return report


# ===========================================================================
# 报告留存
# ===========================================================================
def export_reports(cfg: Config, store: Store, *, log: LogFn = print,
                   limit: int = 0, prune_orphans: bool = False) -> dict[str, Any]:
    """把尚未导出的 finished runs 写成 ``<evidence_dir>/reports/run-<id>.json``。

    导出结构与 ``aichecker/web/app.py`` 的 ``GET /api/runs/{id}/export`` 一致
    （exported_at / tool / run / results / findings / probes），并维护
    ``reports/index.json`` 作为留存索引（含 run/target/状态/文件/导出时间）。

    每轮导出后按数据库 ``runs`` 表的 id 集合对账（只增不减的索引会与真实 run
    集合漂移）：默认**只报告**指向已删除 run 的索引条目与无主 ``run-<id>.json``
    文件；``prune_orphans=True``（``--prune-orphans``，需与 ``--export-reports``
    搭配）才删除它们，重复执行幂等。
    """
    from aichecker import __version__

    reports_dir = pathlib.Path(cfg.evidence_dir) / REPORT_DIR_NAME
    reports_dir.mkdir(parents=True, exist_ok=True)
    index_path = reports_dir / "index.json"
    index = _as_dict(json.loads(index_path.read_text(encoding="utf-8"))
                     if index_path.exists() else {})
    index_entries: dict[int, dict[str, Any]] = {}
    for entry in _as_list(index.get("reports")):
        if isinstance(entry, dict) and str(entry.get("run_id", "")).strip().isdigit():
            index_entries[int(entry["run_id"])] = entry

    exported: list[int] = []
    skipped = 0
    errors: list[str] = []
    for run in store.list_runs(limit=limit or EXPORT_SCAN_LIMIT):
        if str(run.get("status") or "") not in ("done", "failed", "canceled"):
            continue
        run_id = int(run["id"])
        path = reports_dir / f"run-{run_id}.json"
        if run_id in index_entries and path.exists():
            skipped += 1
            continue
        from aichecker.engine.reporting import public_run, public_result, public_report
        results = store.list_results(run_id)
        payload = {
            "exported_at": time.time(),
            "tool": f"aichecker {__version__}",
            "run": public_run(run, results),
            "results": [public_result(result) for result in results],
            "findings": public_report(store.list_findings(run_id=run_id, limit=2000)),
            "probes": public_report(store.list_probe_records(run_id, limit=5000)),
        }
        try:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                            encoding="utf-8")
        except Exception as exc:
            errors.append(f"run #{run_id} 导出失败：{type(exc).__name__}: {exc}")
            continue
        index_entries[run_id] = {
            "run_id": run_id,
            "target_id": run.get("target_id"),
            "status": run.get("status"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"),
            "findings": len(payload["findings"]),
            "file": path.name,
            "exported_at": payload["exported_at"],
        }
        exported.append(run_id)

    # ---- 索引/文件 vs 数据库 runs 的对账（默认只报告，--prune-orphans 才删） --
    db_run_ids = {int(row["id"]) for row in store.query("SELECT id FROM runs")}
    orphan_entries = sorted(rid for rid in index_entries if rid not in db_run_ids)
    orphan_files: list[pathlib.Path] = []
    for path in reports_dir.glob("run-*.json"):
        suffix = path.stem[len("run-"):]
        if not suffix.isdigit():
            continue
        file_run_id = int(suffix)
        # 无主文件 = run 已不在库、且索引里也没有它的条目（--prune-orphans 时才删）。
        if file_run_id not in db_run_ids and file_run_id not in index_entries:
            orphan_files.append(path)
    orphan_files.sort()
    log(f"报告对账：索引 {len(index_entries)} 条，其中指向已删除 run 的 "
        f"{len(orphan_entries)} 条；无主文件 {len(orphan_files)} 个")
    pruned_entries = 0
    pruned_files = 0
    if prune_orphans:
        for run_id in orphan_entries:
            index_entries.pop(run_id, None)
            pruned_entries += 1
            path = reports_dir / f"run-{run_id}.json"
            if path.exists():
                try:
                    path.unlink()
                    pruned_files += 1
                except OSError as exc:
                    errors.append(f"孤立文件删除失败 {path.name}："
                                  f"{type(exc).__name__}: {exc}")
        for path in orphan_files:
            try:
                path.unlink()
                pruned_files += 1
            except OSError as exc:
                errors.append(f"孤立文件删除失败 {path.name}："
                              f"{type(exc).__name__}: {exc}")
        log(f"报告对账：--prune-orphans 删除索引条目 {pruned_entries} 条、"
            f"无主文件 {pruned_files} 个")

    new_index = {
        "version": 1,
        "updated_at": time.time(),
        "reports_dir": str(reports_dir),
        "count": len(index_entries),
        "last_exported": sorted(exported)[-10:],
        "reports": [index_entries[rid] for rid in sorted(index_entries)],
    }
    try:
        index_path.write_text(json.dumps(new_index, ensure_ascii=False, indent=2, default=str),
                              encoding="utf-8")
    except Exception as exc:
        errors.append(f"index.json 写入失败：{type(exc).__name__}: {exc}")

    result = {"reports_dir": str(reports_dir), "exported": exported,
              "skipped": skipped, "count": len(index_entries), "errors": errors,
              "orphan_entries": orphan_entries,
              "orphan_files": [path.name for path in orphan_files],
              "pruned_entries": pruned_entries, "pruned_files": pruned_files,
              "prune_orphans": bool(prune_orphans)}
    log(f"[留存] 新导出 {len(exported)} 个、已存在 {skipped} 个 → {reports_dir}")
    return result


def print_listed_targets(entries: list[dict[str, Any]], log: LogFn = print) -> None:
    """打印 ``--list`` 的目标清单（id/实例/账号/类型/模型/启用状态/来源）。"""
    log(f"目标清单：{len(entries)} 个")
    for item in entries:
        log(f"  #{item.get('target_id')} 实例#{item.get('instance_id')}"
            f"[{item.get('instance_kind') or '-'}] 账号={item.get('account_name') or '-'}"
            f"（{item.get('account_id') or '-'}） 类型={item.get('account_type') or '-'}"
            f" 模型={item.get('model')} 启用={'是' if item.get('enabled') else '否'}"
            f" 来源={item.get('source') or '-'}")


def describe_targets(store: Store, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把目标行整理成 ``--list`` / JSON 输出的字段（id/实例/账号/类型/模型/启停/来源）。"""
    kind_cache: dict[int, str] = {}
    entries: list[dict[str, Any]] = []
    for target in targets:
        extra = _as_dict(target.get("extra"))
        iid = target.get("instance_id")
        key = int(iid) if iid else 0
        if key not in kind_cache:
            kind_cache[key] = (str((store.get_instance(key) or {}).get("kind") or "")
                               if key else "")
        entries.append({
            "target_id": int(target["id"]),
            "instance_id": iid,
            "instance_kind": kind_cache[key],
            "account_id": extra.get("account_id"),
            "account_name": extra.get("account_name"),
            "account_type": normalize_account_type(extra.get("account_type")),
            "model": target.get("model"),
            "enabled": bool(target.get("enabled")),
            "source": extra.get("source") or "",
            "name": target.get("name"),
        })
    return entries


# ===========================================================================
# CLI
# ===========================================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="panel_sync",
        description="面板 → 检测目标 → 定时调度 → 报告留存 同步工具"
                    "（只读面板，仅写本机 SQLite 的 targets/schedules）")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH,
                        help=f"手动配置路径（默认 {DEFAULT_CONFIG_PATH}）")
    parser.add_argument("--no-discover", action="store_true",
                        help="跳过 discover_all，直接用库中已有实例")
    parser.add_argument("--dry-run", action="store_true",
                        help="只报告将要发生的变更，不写库")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出汇总")
    parser.add_argument("--dump-accounts", action="store_true",
                        help="打印每个账号的原始判定字段（凭据脱敏）")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多处理的调度中账号数（0=不限；--full-run 时限制目标数）")
    parser.add_argument("--full-run", action="store_true",
                        help="对已同步目标跑一次 suite_full（同 suite 已有运行则跳过）")
    parser.add_argument("--parallel", type=int, default=1, metavar="N",
                        help="--full-run 同时运行的目标数（默认 1=逐个串行；N>=2 滚动并发）")
    parser.add_argument("--stale-run-minutes", type=int, default=None, metavar="N",
                        help="僵尸 run 清理阈值分钟（覆盖 defaults.stale_run_minutes；"
                             "0=禁用；缺省 90）")
    parser.add_argument("--no-cleanup-stale", action="store_true",
                        help="关闭僵尸 run 清理（重启/崩溃遗留的 queued/running "
                             "保持原状态，不记为 failed）")
    parser.add_argument("--db-root", action="append", default=None, metavar="DIR",
                        help="sync 关联面板库时扫描的根目录，可重复；"
                             "缺省取 discovery.extra_scan_roots，为空则 /panels")
    parser.add_argument("--instance", action="append", default=None, metavar="ID|KIND",
                        help="只处理指定实例（可重复；接受实例 id 或 kind 子串，"
                             "如 sub2api）；作用于 sync / --enable / --disable / --list")
    parser.add_argument("--account-type", action="append", default=None, metavar="TYPE",
                        help="只处理指定账号类型（可重复；覆盖 defaults.account_types，"
                             "如 apikey、oauth）；作用于 sync / --enable / --disable / --list")
    parser.add_argument("--account", action="append", default=None, metavar="TOKEN",
                        help="只处理账号 name/base_url/id 命中子串的账号与目标（可重复）")
    ops = parser.add_mutually_exclusive_group()
    ops.add_argument("--enable", action="store_true",
                     help="启用筛选命中的 panel_sync 目标（与 --dry-run 组合只报告）")
    ops.add_argument("--disable", action="store_true",
                     help="停用筛选命中的 panel_sync 目标（与 --dry-run 组合只报告）")
    parser.add_argument("--list", dest="list_targets", action="store_true",
                        help="按筛选列出检测目标（id/实例/账号/类型/模型/启用状态/来源）")
    parser.add_argument("--apply-allowlist", action="store_true",
                        help="显式按配置 accounts 预启用名单重算启停"
                             "（命中的启用、未命中的停用；仅 panel_sync 目标）")
    parser.add_argument("--export-reports", action="store_true",
                        help="导出 finished runs 到 <evidence_dir>/reports/ 并维护 index.json")
    parser.add_argument("--prune-orphans", action="store_true",
                        help="配合 --export-reports：删除指向已删除 run 的索引条目与无主 "
                             "run-<id>.json 文件（缺省只报告不删除）")
    parser.add_argument("--watch", action="store_true",
                        help="循环执行 sync + export，单轮异常不退出")
    parser.add_argument("--interval", type=float, default=600.0,
                        help="--watch 的循环间隔秒数（默认 600）")
    return parser


def _print_sync_report(report: dict[str, Any], log: LogFn) -> None:
    prefix = "[dry-run] " if report.get("dry_run") else ""
    if report.get("config_valid") is False:
        log(f"{prefix}配置：不可读/缺失 → 未扫描、未建目标（安全边界）")
    elif report.get("scan_enabled") is False:
        extra = ("；--apply-allowlist 已按名单重算启停"
                 if report.get("apply_allowlist") else "")
        log(f"{prefix}配置：有效；扫描已关闭（defaults.scan_enabled=false）{extra}")
    elif int(report.get("allowlist_entries", report.get("config_accounts", 0)) or 0) == 0:
        log(f"{prefix}配置：有效；预启用名单为空（0 条）→ 未预启用任何目标，"
            f"新建目标全部待人工确认")
    accounts_total = report.get("accounts_total", 0)
    log(f"{prefix}实例 {report.get('instances_total', 0)} 个 → 参与面板 "
        f"{report.get('instances_selected', 0)} 个（面板过滤 "
        f"{report.get('instances_panel_filtered', 0)} 个、--instance 过滤 "
        f"{report.get('instances_cli_filtered', 0)} 个）")
    log(f"{prefix}账号 {accounts_total} 个：仅 ApiKey 账号 "
        f"{report.get('accounts_apikey', 0)}/{accounts_total} 个，调度中 "
        f"{report.get('accounts_scheduling', 0)} 个，参与处理 "
        f"{report.get('accounts_considered', 0)} 个；配置点名命中 "
        f"{report.get('config_hits', 0)} 次")
    log(f"{prefix}模型总数 {report.get('models_total', 0)} 个（账号×模型）")
    log(f"{prefix}目标：新建 {report.get('targets_created', 0)}"
        f"（启用 {report.get('targets_created_enabled', 0)} / 待确认 "
        f"{report.get('targets_created_pending', 0)}）、已存在 "
        f"{report.get('targets_reused', 0)}（启用 "
        f"{report.get('targets_reused_enabled', 0)} / 停用 "
        f"{report.get('targets_reused_disabled', 0)}）"
        f"（当前 {report.get('target_count', 0)} 个）")
    log(f"{prefix}待人工确认（disabled）{report.get('targets_pending', 0)} 个")
    stale = report.get("stale_runs")
    if isinstance(stale, dict) and "threshold_minutes" in stale:
        if stale.get("disabled"):
            log(f"{prefix}僵尸运行清理：已禁用（阈值 0 分钟）")
        elif stale.get("dry_run"):
            log(f"{prefix}僵尸运行清理：将清理 {stale.get('matched', 0)} 个"
                f"（阈值 {stale.get('threshold_minutes')} 分钟）")
        else:
            log(f"{prefix}僵尸运行清理：{stale.get('cleaned', 0)} 个"
                f"（阈值 {stale.get('threshold_minutes')} 分钟）")
    orphans = report.get("orphan_enabled_targets") or []
    if orphans:
        shown = orphans[:10]
        detail = "、".join(
            f"target #{item.get('target_id')}(inst={item.get('instance_id')} "
            f"acct={item.get('account_name') or item.get('account_id')})"
            for item in shown)
        if len(orphans) > len(shown):
            detail += f"、…（其余 {len(orphans) - len(shown)} 个省略）"
        log(f"{prefix}注意：{len(orphans)} 个已启用目标对应的账号已不在面板调度中"
            f"（可能已被面板停用/删除）：{detail}")
    allow = report.get("apply_allowlist")
    if isinstance(allow, dict):
        log(f"{prefix}apply-allowlist：启用 {allow.get('enabled', 0)}、停用 "
            f"{allow.get('disabled', 0)}（未变化 {allow.get('unchanged', 0)}；"
            f"仅 panel_sync 目标）")
    db_link = report.get("db_link")
    if isinstance(db_link, dict) and db_link:
        verb = "新关联" if db_link.get("write") else "将关联"
        suffix = "" if db_link.get("write") else "（只报告，未写库）"
        log(f"{prefix}db 关联：{verb} {db_link.get('linked', 0)} 个"
            f"（跳过 {db_link.get('skipped', 0)}）{suffix}")
    schedule = report.get("schedule") or {}
    if schedule.get("id") or schedule.get("created"):
        log(f"{prefix}调度 #{schedule.get('id')}：{schedule.get('note')}"
            f"，目标 {schedule.get('target_count', 0)} 个"
            f"，间隔 {schedule.get('interval_minutes')} 分钟"
            f"，下次运行 {_fmt_time(schedule.get('next_run_at'))}")
    histogram = report.get("skip_histogram") or {}
    if histogram:
        parts = "；".join(f"{reason} {count}" for reason, count in
                          sorted(histogram.items(), key=lambda kv: -kv[1]))
        log(f"{prefix}跳过/过滤：{parts}")
    for item in (report.get("skipped") or [])[:30]:
        log(f"  - [{item.get('reason')}] {item.get('account')} "
            f"model={item.get('model') or '-'}：{item.get('detail')}")
    for note in report.get("notes") or []:
        log(f"  * {note}")
    for error in report.get("errors") or []:
        log(f"  ! {error}")


def run_once(cfg: Config, store: Store, args: argparse.Namespace,
             panel_conf: dict[str, Any], config_reason: str,
             log: LogFn = print) -> dict[str, Any]:
    """一轮完整动作：sync → 显式启停/清单 → 可选 --full-run / --export-reports。

    顺序固定为"先 sync（不覆盖 enabled）、再执行显式启停"：``--apply-allowlist``
    紧随 sync（配置驱动的重算），``--enable`` / ``--disable`` 最后执行并在同一轮
    内重算调度；``--list`` 展示本轮结束后的最终状态。
    """
    out: dict[str, Any] = {"started_at": time.time(), "dry_run": bool(args.dry_run),
                           "config_path": str(args.config), "config_error": config_reason}
    filter_instances = getattr(args, "instance", None)
    filter_account_types = getattr(args, "account_type", None)
    filter_accounts = getattr(args, "account", None)
    sync_report = asyncio.run(sync(
        cfg, store, panel_conf, do_discover=not args.no_discover, dry_run=args.dry_run,
        dump_accounts=args.dump_accounts, limit=args.limit,
        db_roots=getattr(args, "db_root", None), log=log,
        config_reason=config_reason,
        apply_allowlist=bool(getattr(args, "apply_allowlist", False)),
        filter_instances=filter_instances,
        filter_account_types=filter_account_types,
        filter_accounts=filter_accounts,
        cleanup_stale=not bool(getattr(args, "no_cleanup_stale", False)),
        stale_run_minutes=getattr(args, "stale_run_minutes", None)))
    out["sync"] = sync_report
    op_lines: list[str] = []

    # ---- 显式启停（--enable / --disable；只动 panel_sync 目标） ------------
    enable = bool(getattr(args, "enable", False))
    disable = bool(getattr(args, "disable", False))
    if enable or disable:
        op = set_targets_enabled(store, enabled=enable, instances=filter_instances,
                                 account_types=filter_account_types,
                                 accounts=filter_accounts, dry_run=args.dry_run)
        key = "enable" if enable else "disable"
        out[key] = op
        verb = "启用" if enable else "停用"
        changed = op["enabled"] if enable else op["disabled"]
        suffix = "（dry-run：未写库）" if args.dry_run else ""
        predicted: list[int] | None = None
        if args.dry_run:
            ids = set(enabled_panel_target_ids(store))
            ids |= {int(i) for i in op["enabled_ids"]}
            ids -= {int(i) for i in op["disabled_ids"]}
            predicted = sorted(ids)
            op["targets_pending_after"] = max(
                0, int(sync_report.get("targets_pending") or 0)
                + len(op["disabled_ids"]) - len(op["enabled_ids"]))
        else:
            op["targets_pending_after"] = panel_pending_count(store)
        sync_report["targets_pending"] = op["targets_pending_after"]
        op_lines.append(f"{verb}：命中 {op['matched']} 个 panel_sync 目标，本次{verb} "
                        f"{changed} 个（未变化 {op['unchanged']} 个），待人工确认 "
                        f"{op['targets_pending_after']} 个{suffix}")
        refresh = refresh_schedule(store, panel_conf, dry_run=args.dry_run,
                                   predicted_enabled_ids=predicted)
        out["schedule_refresh"] = refresh
        op_lines.append(f"调度刷新 #{refresh.get('id')}：{refresh.get('note')}"
                        f"，目标 {refresh.get('target_count', 0)} 个")

    _print_sync_report(sync_report, log)
    for line in op_lines:
        log(line)

    # ---- --list：按筛选列出目标（本轮最终状态） ----------------------------
    if getattr(args, "list_targets", False):
        listed = describe_targets(store, select_targets(
            store, instances=filter_instances, account_types=filter_account_types,
            accounts=filter_accounts, source=None))
        out["listed"] = listed
        print_listed_targets(listed, log)

    if args.full_run:
        try:
            full_report = asyncio.run(full_run(cfg, store, panel_conf, limit=args.limit,
                                               dry_run=args.dry_run,
                                               parallel=getattr(args, "parallel", 1),
                                               log=log))
        except Exception as exc:
            full_report = {"errors": [f"{type(exc).__name__}: {exc}"]}
        out["full_run"] = full_report
        ran = full_report.get("ran") or []
        timeouts = sum(1 for item in ran if item.get("status") == "timeout")
        interrupted = sum(1 for item in ran if item.get("status") == "interrupted")
        log(f"全量检测：完成 {len(ran)} 个、"
            f"跳过 {len(full_report.get('skipped') or [])} 个、"
            f"待跑 {len(full_report.get('would_run') or [])} 个"
            + (f"、超时 {timeouts} 个" if timeouts else "")
            + (f"、中断 {interrupted} 个" if interrupted else ""))
        for error in full_report.get("errors") or []:
            log(f"  ! {error}")
    if args.export_reports and not (out.get("full_run") or {}).get("interrupted"):
        try:
            out["export"] = export_reports(
                cfg, store, log=log,
                prune_orphans=bool(getattr(args, "prune_orphans", False)))
        except Exception as exc:
            out["export"] = {"errors": [f"{type(exc).__name__}: {exc}"]}
            log(f"  ! 导出失败：{type(exc).__name__}: {exc}")
    elif args.export_reports:
        log("[中断] 跳过报告导出")
    elif getattr(args, "prune_orphans", False):
        log("[prune-orphans] 需与 --export-reports 搭配，本轮无动作")

    out["errors"] = list((out.get("sync") or {}).get("errors") or [])
    out["errors"] += list((out.get("full_run") or {}).get("errors") or [])
    out["errors"] += list((out.get("export") or {}).get("errors") or [])
    return out


def watch(cfg: Config, store: Store, args: argparse.Namespace, log: LogFn = print) -> int:
    """循环执行 sync + export；单轮异常捕获后继续，不退出（Ctrl-C 结束）。"""
    interval = max(5.0, float(args.interval or 600.0))
    log(f"[panel_sync] watch 模式：每 {interval:.0f}s 执行 sync + export（Ctrl-C 退出）")
    cycle = 0
    while True:
        cycle += 1
        log(f"[panel_sync] ===== 第 {cycle} 轮 @ {time.strftime('%Y-%m-%d %H:%M:%S')} =====")
        panel_conf, config_reason = load_panel_config(args.config)
        try:
            report = asyncio.run(sync(
                cfg, store, panel_conf, do_discover=not args.no_discover,
                dry_run=args.dry_run, dump_accounts=args.dump_accounts,
                limit=args.limit, db_roots=getattr(args, "db_root", None),
                log=log, config_reason=config_reason,
                apply_allowlist=bool(getattr(args, "apply_allowlist", False)),
                filter_instances=getattr(args, "instance", None),
                filter_account_types=getattr(args, "account_type", None),
                filter_accounts=getattr(args, "account", None),
                cleanup_stale=not bool(getattr(args, "no_cleanup_stale", False)),
                stale_run_minutes=getattr(args, "stale_run_minutes", None)))
            _print_sync_report(report, log)
        except Exception as exc:
            log(f"[panel_sync] sync 异常（继续下一轮）：{type(exc).__name__}: {exc}")
            traceback.print_exc()
        if args.full_run:
            try:
                full_report = asyncio.run(full_run(cfg, store, panel_conf,
                                                   limit=args.limit, dry_run=args.dry_run,
                                                   parallel=getattr(args, "parallel", 1),
                                                   log=log))
                log(f"全量检测：完成 {len(full_report.get('ran') or [])} 个、"
                    f"跳过 {len(full_report.get('skipped') or [])} 个")
                if full_report.get("interrupted"):
                    log("[panel_sync] full-run 收到 Ctrl-C：watch 退出")
                    return 0
            except Exception as exc:
                log(f"[panel_sync] full-run 异常（继续）：{type(exc).__name__}: {exc}")
        try:
            if args.dry_run:
                log("[dry-run] 跳过报告导出")
            else:
                export_reports(cfg, store, log=log,
                               prune_orphans=bool(getattr(args, "prune_orphans", False)))
        except Exception as exc:
            log(f"[panel_sync] export 异常（继续）：{type(exc).__name__}: {exc}")
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            log("[panel_sync] 已手动退出")
            return 0


def resolve_config_path(raw: str) -> pathlib.Path:
    """解析 --config：相对路径先按 cwd，找不到再回退到项目根（换目录运行也不丢配置）。"""
    path = pathlib.Path(raw)
    if path.is_absolute() or path.exists():
        return path
    fallback = ROOT / path
    return fallback if fallback.exists() else path


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.config = str(resolve_config_path(args.config))
    cfg = load_config()
    # 目录创建交给 sync()（dry-run / 配置缺失时不做多余写入）；Store 只读也要先有库文件。
    store = Store(cfg)
    panel_conf, config_reason = load_panel_config(args.config)
    log = print

    log(f"[panel_sync] 配置 {args.config}"
        + (f"（{config_reason}）" if config_reason else ""))
    if args.watch:
        try:
            return watch(cfg, store, args, log)
        except KeyboardInterrupt:
            log("[panel_sync] 已手动退出")
            return 0

    try:
        result = run_once(cfg, store, args, panel_conf, config_reason, log)
    except KeyboardInterrupt:
        log("[panel_sync] 已手动中断（Ctrl-C）")
        return 0
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if result["errors"]:
        log(f"[panel_sync] 完成，但有 {len(result['errors'])} 个错误")
        return 1
    log("[panel_sync] 完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
