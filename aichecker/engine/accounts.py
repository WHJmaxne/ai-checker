"""Panel accounts -> detection targets (upstream-direct检测).

Reads the accounts/subscription pool of a panel (read-only) and turns each one
into a **direct** target: ``base_url`` + ``api_key`` come from the account's own
credentials, so no panel-issued key, no relay, and no balance are involved.

Secret handling: credentials exist only in the created target row; everything
returned to callers/logs is masked (``mask_secret``).
"""
from __future__ import annotations

from typing import Any

from ..probes.account_targets import account_to_target, mask_secret
from ..store import Store


async def create_targets_from_accounts(
    store: Store,
    instance_id: int,
    adapter: Any,
    model: str = "",
    limit: int = 50,
    run: bool = False,
    engine: Any = None,
    suite: list[str] | None = None,
) -> dict[str, Any]:
    if adapter is None:
        return {"ok": False, "error": "该实例没有可用的适配器",
                "created": [], "skipped": []}
    try:
        accounts = await adapter.upstream_accounts()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                "created": [], "skipped": []}

    instance = store.get_instance(instance_id) or {}
    kind = str(instance.get("kind") or "")
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    run_ids: list[int] = []

    if not accounts:
        hint = ("面板没有可读的上游账户："
                "new-api 请在“同步渠道”提供同机数据库路径，"
                "sub2api 请配置 PostgreSQL 只读连接（配置文件的 DSN 会被自动使用）")
        if getattr(adapter, "compliance_required", False):
            hint += "；该面板管理接口处于合规未确认状态（423），只读数据库通道不受影响"
        if getattr(adapter, "last_error", ""):
            hint += f"；适配器说明：{adapter.last_error}"
        return {"ok": True, "accounts_total": 0, "created": [], "skipped": [],
                "hint": hint, "adapter_kind": adapter.kind}

    for account in accounts[:limit]:
        plan = account_to_target(account, model=model, instance_id=instance_id)
        if not plan.get("ok"):
            skipped.append({
                "account_id": plan.get("account_id"), "name": plan.get("name"),
                "reason": plan.get("reason"),
                "base_url": plan.get("base_url", ""),
                "models": plan.get("models", [])[:10],
                "note": account.get("credential_note", ""),
            })
            continue
        target_id = store.add_target(
            instance_id=instance_id, channel_id=None,
            name=plan["name"], protocol=plan["protocol"],
            base_url=plan["base_url"], api_key=plan["api_key"],
            model=plan["model"], declared_model=plan["declared_model"],
            headers={}, extra=plan["extra"])
        entry = {
            "target_id": target_id,
            "account_id": plan["account_id"],
            "name": plan["name"],
            "base_url": plan["base_url"],
            "protocol": plan["protocol"],
            "model": plan["model"],
            "api_key_masked": mask_secret(plan["api_key"]),
            "credential_sources": plan["extra"].get("credential_sources", {}),
        }
        created.append(entry)
        if run and engine is not None:
            run_ids.append(engine.start_run(target_id, suite, None, None))

    return {
        "ok": True,
        "adapter_kind": getattr(adapter, "kind", kind),
        "accounts_total": len(accounts),
        "created": created,
        "skipped": skipped,
        "run_ids": run_ids,
        "hint": ("" if created else
                 "没有账户可用于直连检测：见 skipped 的原因（多为缺少凭据或模型清单）"),
    }
