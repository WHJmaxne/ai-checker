"""Wire the account -> upstream-target capability into adapters.

Newline-agnostic: some files were appended to via a shell heredoc and carry
CRLF, which breaks naive LF anchors.
"""
import pathlib


def read_text_any(path: pathlib.Path):
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), newline


def write_text_any(path: pathlib.Path, text: str, newline: str) -> None:
    if newline == "\r\n":
        text = text.replace("\n", "\r\n")
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- sub2api
p = pathlib.Path("aichecker/adapters/sub2api.py")
t, nl = read_text_any(p)

METHOD = '''    # ------------------------------------------------------------------
    async def upstream_accounts(self) -> list[dict[str, Any]]:
        """Raw account rows *including* their upstream credentials.

        Used for upstream-direct detection (no panel key needed).  Credential
        values are returned to the caller only; they must never be logged or
        written into findings/metrics.
        """
        if self.pg_dsn and _table_columns(self.pg_dsn, "accounts"):
            self.pg_used["accounts_raw"] = True
            return _pg_accounts_raw(self.pg_dsn)
        if await self.ensure_session():
            payload, _ = await self._try_paths("accounts")
            if payload is not None:
                items = _extract_items(payload)
                if items:
                    for item in items:
                        item.setdefault("credential_note",
                                        "接口未回传凭据时请用同机数据库读取")
                    return items
        return []

'''

anchor = "\n    async def balance_snapshot(self) -> dict[str, Any]:"
assert anchor in t, "anchor for sub2api upstream_accounts"
t = t.replace(anchor, "\n" + METHOD + "    async def balance_snapshot(self) -> dict[str, Any]:", 1)

RAW = '''

def _pg_accounts_raw(dsn: str) -> list[dict[str, Any]]:
    """Account rows WITH credentials (for upstream-direct detection).

    We deliberately read the credential column here: the caller is the
    operator's own machine and the values are used only to probe the upstream.
    """
    wanted = {
        "id": "id", "name": "name", "platform": "platform", "type": "type",
        "status": "status", "schedulable": "schedulable",
        "extra": "extra", "credentials": "credentials",
        "priority": "priority", "concurrency": "concurrency",
    }
    rows, _ = _pg_select(dsn, "accounts", wanted, limit=500, order_by="id")
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        for key in ("extra", "credentials"):
            value = item.get(key)
            if isinstance(value, str):
                try:
                    item[key] = json.loads(value)
                except Exception:
                    item[key] = {}
        out.append(item)
    return out
'''
t = t.rstrip() + "\n" + RAW
write_text_any(p, t, nl)
print("sub2api adapter: upstream_accounts() + _pg_accounts_raw() added")

# ---------------------------------------------------------------- new-api
p = pathlib.Path("aichecker/adapters/newapi.py")
t, nl = read_text_any(p)
METHOD2 = '''    # ------------------------------------------------------------------
    async def upstream_accounts(self) -> list[dict[str, Any]]:
        """Channel rows including their upstream key, for direct detection.

        new-api never returns channel keys over the API, so credentials only
        resolve via the panel's SQLite file (same-machine deployment); the API
        lane returns rows without credentials and the caller explains why.
        """
        rows: list[dict[str, Any]] = []
        if self.db_path:
            try:
                from ..discovery.local_files import read_panel_channel_credentials
                rows = read_panel_channel_credentials(self.db_path)
                if rows:
                    return rows
            except Exception:
                pass
        if not await self.ensure_session():
            return rows
        for channel in await self._list_channels_admin():
            rows.append({
                "id": channel.remote_id, "name": channel.name,
                "platform": channel.kind, "type": channel.kind,
                "status": channel.status, "base_url": channel.base_url,
                "models": channel.models, "credentials": {},
                "credential_note": "new-api 不回传渠道 key：请用同机数据库读取或手工粘贴",
            })
        return rows

'''
anchor2 = "\n    async def recent_logs(self, since_ts: float = 0, limit: int = 200) -> list[dict[str, Any]]:"
assert anchor2 in t, "anchor for newapi upstream_accounts"
t = t.replace(anchor2, "\n" + METHOD2 + anchor2.lstrip("\n"), 1)
write_text_any(p, t, nl)
print("new-api adapter: upstream_accounts() added")

# ---------------------------------------------------- local_files: channel keys
p = pathlib.Path("aichecker/discovery/local_files.py")
t, nl = read_text_any(p)
READER = '''

def read_panel_channel_credentials(db_path: str) -> list[dict[str, Any]]:
    """new-api/one-api channels WITH their upstream key (same-machine only).

    Like ``_read_panel_db`` but keeps ``key`` so upstream-direct detection can
    run.  Callers must mask the value before showing it to any UI/API.
    """
    out: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{pathlib.Path(db_path).as_posix()}?mode=ro",
                              uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0].lower(): r[0] for r in
                      con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            actual = tables.get("channels")
            if not actual:
                return []
            cols = [r[1] for r in con.execute('PRAGMA table_info("' + actual + '")')]
            select = [c for c in cols if c.lower() in {
                "id", "name", "type", "status", "key", "base_url", "models",
                "group", "group_name", "priority", "weight", "model_mapping"}]
            if not select:
                return []
            query = ("SELECT " + ", ".join('"' + c + '"' for c in select)
                     + ' FROM "' + actual + '" LIMIT 1000')
            for row in con.execute(query):
                item = {k: row[k] for k in row.keys()}
                models: list[str] = []
                raw_models = item.get("models")
                if isinstance(raw_models, str) and raw_models:
                    models = [m.strip() for m in raw_models.split(",") if m.strip()]
                out.append({
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "platform": str(item.get("type") or ""),
                    "type": str(item.get("type") or ""),
                    "status": str(item.get("status") or ""),
                    "base_url": str(item.get("base_url") or ""),
                    "models": models,
                    "credentials": {"api_key": str(item.get("key") or ""),
                                    "base_url": str(item.get("base_url") or "")},
                    "extra": {"weight": item.get("weight"),
                              "priority": item.get("priority"),
                              "group": item.get("group") or item.get("group_name"),
                              "model_mapping": item.get("model_mapping")},
                })
        finally:
            con.close()
    except Exception:
        return []
    return out
'''
t = t.rstrip() + "\n" + READER
write_text_any(p, t, nl)
print("local_files: read_panel_channel_credentials() added")
