import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib import error, request

from pymongo import MongoClient

# Groq default (OpenAI-compatible endpoint). Aap LLM_BASE_URL / LLM_MODEL env se badal saktay hain.
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GROQ_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB_NAME = os.getenv("MONGO_DB", "pulsepos_ai")

BASE_DIR = Path(__file__).resolve().parent
STORE_DOCS_DIR = Path(os.getenv("STORE_DOCS_DIR", str(BASE_DIR / "store_docs")))

_MONGO_CLIENT: Optional[MongoClient] = None


def _get_mongo_collection():
    global _MONGO_CLIENT
    try:
        if _MONGO_CLIENT is None:
            _MONGO_CLIENT = MongoClient(
                MONGO_URI,
                maxPoolSize=50,
                serverSelectionTimeoutMS=1500,
            )
        _MONGO_CLIENT.admin.command("ping")
        return _MONGO_CLIENT[MONGO_DB_NAME]["chat_sessions"]
    except Exception:
        _MONGO_CLIENT = None
        return None


def _session_key(user_id: int, role_label: str) -> str:
    return f"{int(user_id)}:{(role_label or 'cashier').strip().lower()}"


def load_chat_history(user_id: int, role_label: str = "", limit: int = 8) -> List[Dict[str, str]]:
    col = _get_mongo_collection()
    if col is None:
        return []
    query = {"session_key": _session_key(user_id, role_label)} if role_label else {"user_id": user_id}
    doc = col.find_one(query, {"_id": 0, "messages": 1})
    if not doc or not doc.get("messages"):
        return []
    return doc["messages"][-limit:]


def get_user_chat_history(user: Dict[str, Any], limit: int = 20) -> List[Dict[str, str]]:
    role_label = (user.get("role") or "cashier").lower()
    raw = load_chat_history(user["id"], role_label=role_label, limit=limit)
    prefix = f"[{role_label}] "
    cleaned: List[Dict[str, str]] = []
    for m in raw:
        role = m.get("role", "assistant")
        content = m.get("content", "")
        if role == "user" and content.startswith(prefix):
            content = content[len(prefix) :]
        cleaned.append({"role": role, "content": content})
    return cleaned


def save_chat_turn(user_id: int, role_label: str, user_msg: str, assistant_msg: str) -> None:
    col = _get_mongo_collection()
    if col is None:
        return
    now = datetime.now(timezone.utc)
    clean_role = (role_label or "cashier").strip().lower()
    s_key = _session_key(user_id, clean_role)
    new_msgs = [
        {"role": "user", "content": f"[{clean_role}] {user_msg}"},
        {"role": "assistant", "content": assistant_msg},
    ]
    col.update_one(
        {"session_key": s_key},
        {
            "$set": {"user_id": user_id, "role_label": clean_role, "updated_at": now},
            "$push": {"messages": {"$each": new_msgs, "$slice": -30}},
        },
        upsert=True,
    )


# --- Local Store Docs RAG Loader & Search ---
def _extract_pdf_text(file_path: Path) -> str:
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(file_path))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(p for p in pages if p)
    except Exception:
        pass

    try:
        import fitz  # type: ignore

        doc = fitz.open(str(file_path))
        pages = [(page.get_text("text") or "").strip() for page in doc]
        doc.close()
        return "\n\n".join(p for p in pages if p)
    except Exception:
        return ""


def _read_single_doc(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix in (".md", ".txt", ".csv", ".log"):
        try:
            return file_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""
    if suffix == ".pdf":
        return _extract_pdf_text(file_path)
    return ""


def _chunk_text(text: str, chunk_size: int = 500, overlap: int = 80) -> List[str]:
    clean = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    if not clean:
        return []
    if len(clean) <= chunk_size:
        return [clean]

    chunks: List[str] = []
    start = 0
    step = max(100, chunk_size - overlap)
    while start < len(clean):
        end = min(len(clean), start + chunk_size)
        piece = clean[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(clean):
            break
        start += step
    return chunks


def _tokenize(text: str) -> List[str]:
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in text)
    return [tok for tok in cleaned.split() if len(tok) > 1]


def tool_search_store_docs(query: str, top_k: int = 4) -> Dict[str, Any]:
    safe_k = max(1, min(int(top_k), 8))
    if not STORE_DOCS_DIR.exists() or not STORE_DOCS_DIR.is_dir():
        return {
            "query": query,
            "docs_found": 0,
            "matches": [],
            "note": f"Directory '{STORE_DOCS_DIR}' not found.",
        }

    files = sorted(
        p
        for p in STORE_DOCS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in (".md", ".txt", ".pdf", ".csv", ".log")
    )
    if not files:
        return {
            "query": query,
            "docs_found": 0,
            "matches": [],
            "note": "No supported policy/manual files found in store_docs.",
        }

    q_tokens = _tokenize(query or "")
    q_lower = (query or "").strip().lower()
    scored_chunks: List[tuple[int, str, str]] = []

    for fpath in files:
        raw_text = _read_single_doc(fpath)
        if not raw_text.strip():
            continue
        for chunk in _chunk_text(raw_text):
            c_lower = chunk.lower()
            c_tokens = set(_tokenize(chunk))
            score = sum(1 for qt in q_tokens if qt in c_tokens)
            if q_lower and q_lower in c_lower:
                score += 4
            if fpath.stem.lower().replace("_", " ") in q_lower:
                score += 2
            if score > 0 or not q_tokens:
                scored_chunks.append((score if q_tokens else 1, fpath.name, chunk))

    scored_chunks.sort(key=lambda item: item[0], reverse=True)
    top_matches = [
        {"source": src, "score": sc, "content": ch}
        for sc, src, ch in scored_chunks[:safe_k]
    ]

    return {
        "query": query,
        "files_scanned": [f.name for f in files],
        "matches_count": len(top_matches),
        "matches": top_matches,
    }


# --- Safe SQL Read Tools ---
def tool_check_low_stock(conn_factory, threshold: int = 10) -> Dict[str, Any]:
    safe_threshold = max(0, min(int(threshold), 10000))
    conn = conn_factory()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, sku, name, category, price, stock
            FROM dbo.products
            WHERE stock <= ?
            ORDER BY stock ASC, name ASC
            """,
            (safe_threshold,),
        )
        rows = [
            {
                "id": r[0],
                "sku": r[1],
                "name": r[2],
                "category": r[3],
                "price": float(r[4]),
                "stock": r[5],
            }
            for r in cur.fetchall()
        ]
        return {"threshold": safe_threshold, "low_stock_count": len(rows), "items": rows}
    finally:
        conn.close()


def tool_search_products(conn_factory, query: str) -> Dict[str, Any]:
    q = (query or "").strip()
    conn = conn_factory()
    try:
        cur = conn.cursor()
        if not q:
            cur.execute(
                """
                SELECT TOP 20 id, sku, name, category, price, stock
                FROM dbo.products
                ORDER BY id DESC
                """
            )
        else:
            like_val = f"%{q}%"
            cur.execute(
                """
                SELECT TOP 20 id, sku, name, category, price, stock
                FROM dbo.products
                WHERE name LIKE ? OR sku LIKE ? OR category LIKE ?
                ORDER BY stock ASC
                """,
                (like_val, like_val, like_val),
            )

        rows = [
            {
                "id": r[0],
                "sku": r[1],
                "name": r[2],
                "category": r[3],
                "price": float(r[4]),
                "stock": r[5],
            }
            for r in cur.fetchall()
        ]
        return {"query": q, "count": len(rows), "products": rows}
    finally:
        conn.close()


def tool_get_sales_summary(
    conn_factory,
    user: Dict[str, Any],
    days: int = 7,
) -> Dict[str, Any]:
    safe_days = max(1, min(int(days), 365))
    since_dt = datetime.now() - timedelta(days=safe_days)
    is_admin = user.get("role") == "admin"

    conn = conn_factory()
    try:
        cur = conn.cursor()
        if is_admin:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_orders,
                    SUM(CASE WHEN status = 'Completed' THEN 1 ELSE 0 END) AS completed_orders,
                    ISNULL(SUM(CASE WHEN status = 'Completed' THEN total_amount ELSE 0 END), 0) AS completed_revenue
                FROM dbo.sales
                WHERE created_at >= ?
                """,
                (since_dt,),
            )
            r = cur.fetchone()
            return {
                "scope": "all_store_sales",
                "days": safe_days,
                "total_orders": int(r[0] or 0),
                "completed_orders": int(r[1] or 0),
                "completed_revenue": float(r[2] or 0),
            }
        else:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS my_orders,
                    SUM(CASE WHEN status = 'Completed' THEN 1 ELSE 0 END) AS my_completed_orders,
                    ISNULL(SUM(CASE WHEN status = 'Completed' THEN total_amount ELSE 0 END), 0) AS my_completed_sales
                FROM dbo.sales
                WHERE created_at >= ? AND created_by = ?
                """,
                (since_dt, user["id"]),
            )
            r = cur.fetchone()
            return {
                "scope": "own_sales_only",
                "cashier_name": user.get("full_name"),
                "days": safe_days,
                "my_orders": int(r[0] or 0),
                "my_completed_orders": int(r[1] or 0),
                "my_completed_sales": float(r[2] or 0),
            }
    finally:
        conn.close()


# --- Admin-Only AI Action Tools ---
def _next_auto_sku(conn) -> str:
    cur = conn.cursor()
    cur.execute(
        """
        IF OBJECT_ID('dbo.product_sku_seq', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.product_sku_seq (
                id INT IDENTITY(1,1) PRIMARY KEY,
                created_at DATETIME2 NOT NULL DEFAULT SYSDATETIME()
            );
        END
        """
    )
    cur.execute("SELECT sku FROM dbo.products WHERE sku LIKE 'POS-%'")
    max_num = 100
    for (sku_val,) in cur.fetchall():
        if sku_val:
            suffix = str(sku_val).replace("POS-", "", 1).strip()
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))

    cur.execute("SELECT ISNULL(MAX(id), 0) FROM dbo.product_sku_seq")
    seq_max = int(cur.fetchone()[0] or 0)
    target_next = max(max_num + 1, seq_max + 1)

    while seq_max + 1 < target_next:
        cur.execute("INSERT INTO dbo.product_sku_seq DEFAULT VALUES")
        seq_max += 1

    while True:
        cur.execute("INSERT INTO dbo.product_sku_seq DEFAULT VALUES")
        cur.execute("SELECT CAST(SCOPE_IDENTITY() AS INT)")
        next_num = int(cur.fetchone()[0])
        candidate = f"POS-{next_num:03d}"
        cur.execute("SELECT 1 FROM dbo.products WHERE sku = ?", (candidate,))
        if not cur.fetchone():
            return candidate


def tool_admin_create_product(
    conn_factory,
    user: Dict[str, Any],
    name: str,
    price: float,
    stock: int = 10,
    category: str = "General",
    sku: str = "",
) -> Dict[str, Any]:
    if user.get("role") != "admin":
        return {"error": "Permission denied: Only an Admin can create products."}

    clean_name = (name or "").strip()
    if not clean_name:
        return {"error": "Product name is required."}
    safe_price = max(0.0, float(price))
    safe_stock = max(0, int(stock))
    clean_cat = (category or "General").strip() or "General"

    conn = conn_factory()
    try:
        cur = conn.cursor()
        clean_sku = (sku or "").strip()
        if not clean_sku:
            clean_sku = _next_auto_sku(conn)
        else:
            cur.execute("SELECT id FROM dbo.products WHERE sku = ?", (clean_sku,))
            if cur.fetchone():
                return {"error": f"SKU '{clean_sku}' already exists."}

        cur.execute(
            """
            INSERT INTO dbo.products (sku, name, category, price, stock)
            OUTPUT INSERTED.id
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_sku, clean_name, clean_cat, Decimal(str(round(safe_price, 2))), safe_stock),
        )
        new_id = int(cur.fetchone()[0])
        conn.commit()
        return {
            "status": "created",
            "id": new_id,
            "sku": clean_sku,
            "name": clean_name,
            "category": clean_cat,
            "price": safe_price,
            "stock": safe_stock,
        }
    except Exception as exc:
        conn.rollback()
        return {"error": f"Failed to create product: {exc}"}
    finally:
        conn.close()


def tool_admin_update_product(
    conn_factory,
    user: Dict[str, Any],
    identifier: str,
    new_stock: Optional[int] = None,
    stock_delta: Optional[int] = None,
    new_price: Optional[float] = None,
    new_category: Optional[str] = None,
) -> Dict[str, Any]:
    if user.get("role") != "admin":
        return {"error": "Permission denied: Only an Admin can update product stock or price."}

    ident = (identifier or "").strip()
    if not ident:
        return {"error": "Product SKU or name is required."}

    conn = conn_factory()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, sku, name, category, price, stock
            FROM dbo.products
            WHERE LOWER(sku) = LOWER(?) OR LOWER(name) = LOWER(?)
            """,
            (ident, ident),
        )
        matches = cur.fetchall()
        if not matches:
            like_val = f"%{ident}%"
            cur.execute(
                """
                SELECT id, sku, name, category, price, stock
                FROM dbo.products
                WHERE sku LIKE ? OR name LIKE ?
                """,
                (like_val, like_val),
            )
            matches = cur.fetchall()

        if not matches:
            return {"error": f"No product found matching '{ident}'."}
        if len(matches) > 1:
            return {
                "error": "Multiple products matched. Please specify exact SKU.",
                "matches": [{"sku": m[1], "name": m[2]} for m in matches],
            }

        prod_id, sku, name, cat, old_price, old_stock = matches[0]
        final_stock = int(old_stock)
        if new_stock is not None:
            final_stock = max(0, int(new_stock))
        elif stock_delta is not None:
            final_stock = max(0, int(old_stock) + int(stock_delta))

        final_price = float(old_price) if new_price is None else max(0.0, float(new_price))
        final_cat = cat if not (new_category or "").strip() else new_category.strip()

        cur.execute(
            """
            UPDATE dbo.products
            SET stock = ?, price = ?, category = ?
            WHERE id = ?
            """,
            (final_stock, Decimal(str(round(final_price, 2))), final_cat, prod_id),
        )
        conn.commit()
        return {
            "status": "updated",
            "id": prod_id,
            "sku": sku,
            "name": name,
            "old_stock": int(old_stock),
            "new_stock": final_stock,
            "old_price": float(old_price),
            "new_price": final_price,
            "category": final_cat,
        }
    except Exception as exc:
        conn.rollback()
        return {"error": f"Failed to update product: {exc}"}
    finally:
        conn.close()


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "check_low_stock",
            "description": "Find products whose current stock is less than or equal to a threshold.",
            "parameters": {
                "type": "object",
                "properties": {
                    "threshold": {"type": "integer", "description": "Stock limit, default 10"}
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_products",
            "description": "Search products by name, SKU, or category to check price and live stock.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keyword such as scanner, paper, POS-101"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sales_summary",
            "description": "Get sales count and revenue summary for the last N days (respects user role permissions).",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Number of past days, e.g. 1 for today, 7 for last week"}
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_store_docs",
            "description": "Search local store policy, SOP, warranty, and hardware manual files for rules and procedures.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Topic or question such as return policy, refund, cash shortage, warranty, scanner troubleshooting",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "admin_create_product",
            "description": "Admin-only: Add a new product to the store catalog with auto-generated sequential SKU if SKU is omitted.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Product name"},
                    "price": {"type": "number", "description": "Unit price in PKR"},
                    "stock": {"type": "integer", "description": "Initial stock quantity, default 10"},
                    "category": {"type": "string", "description": "Product category, default General"},
                    "sku": {"type": "string", "description": "Optional custom SKU; leave empty for auto sequence"},
                },
                "required": ["name", "price"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "admin_update_product",
            "description": "Admin-only: Update an existing product's stock (set exact stock or add/subtract delta), price, or category.",
            "parameters": {
                "type": "object",
                "properties": {
                    "identifier": {"type": "string", "description": "Product SKU (e.g. POS-102) or exact product name"},
                    "new_stock": {"type": "integer", "description": "Set exact stock quantity"},
                    "stock_delta": {"type": "integer", "description": "Add or subtract stock (e.g. +20 or -5)"},
                    "new_price": {"type": "number", "description": "New price in PKR"},
                    "new_category": {"type": "string", "description": "New category"},
                },
                "required": ["identifier"],
            },
        },
    },
]


def _call_llm(messages: List[Dict[str, Any]], use_tools: bool = True) -> Dict[str, Any]:
    if not LLM_API_KEY:
        raise RuntimeError("Missing LLM_API_KEY or GROQ_API_KEY environment variable")

    payload: Dict[str, Any] = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": 0.2,
    }
    if use_tools:
        payload["tools"] = TOOLS_SCHEMA
        payload["tool_choice"] = "auto"

    req = request.Request(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
            "User-Agent": "PulsePOS-Copilot/1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM HTTP {exc.code}: {body}") from exc


def run_copilot_chat(conn_factory, user: Dict[str, Any], message: str) -> Dict[str, Any]:
    role_label = (user.get("role") or "cashier").lower()
    history = load_chat_history(user["id"], role_label=role_label, limit=6)

    system_prompt = (
        "You are PulsePOS AI Store Copilot. Answer concisely in the user's language (English or Roman Urdu). "
        f"Current logged-in user: {user.get('full_name')} (role: {role_label}). "
        "Always use SQL tools for live stock, product lookup, or sales numbers, and use search_store_docs for "
        "store policies, return/refund rules, SOPs, warranty, or hardware troubleshooting instead of guessing. "
        "Only if role is 'admin', you may use admin_create_product or admin_update_product when requested; "
        "if a cashier asks to add/modify products or stock, politely refuse because only Admin has that permission. "
        "Mention the source document name briefly when answering from store docs. "
        "Never invent numbers or expose internal SQL errors."
    )

    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    messages.extend(history)
    messages.append({"role": "user", "content": message})

    tools_used: List[str] = []
    catalog_changed = False

    for _ in range(3):  # up to 3 tool-calling rounds
        data = _call_llm(messages, use_tools=True)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or []

        if not tool_calls:
            final_text = (msg.get("content") or "").strip() or "Koi jawab generate nahi ho saka."
            save_chat_turn(user["id"], role_label, message, final_text)
            return {"reply": final_text, "tools_used": tools_used, "catalog_changed": catalog_changed}

        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get("function") or {}
            fn_name = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {}

            tools_used.append(fn_name)
            if fn_name == "check_low_stock":
                result = tool_check_low_stock(conn_factory, threshold=args.get("threshold", 10))
            elif fn_name == "search_products":
                result = tool_search_products(conn_factory, query=args.get("query", ""))
            elif fn_name == "get_sales_summary":
                result = tool_get_sales_summary(conn_factory, user=user, days=args.get("days", 7))
            elif fn_name == "search_store_docs":
                result = tool_search_store_docs(query=args.get("query", ""))
            elif fn_name == "admin_create_product":
                result = tool_admin_create_product(
                    conn_factory,
                    user=user,
                    name=args.get("name", ""),
                    price=args.get("price", 0),
                    stock=args.get("stock", 10),
                    category=args.get("category", "General"),
                    sku=args.get("sku", ""),
                )
                if result.get("status") == "created":
                    catalog_changed = True
            elif fn_name == "admin_update_product":
                result = tool_admin_update_product(
                    conn_factory,
                    user=user,
                    identifier=args.get("identifier", ""),
                    new_stock=args.get("new_stock"),
                    stock_delta=args.get("stock_delta"),
                    new_price=args.get("new_price"),
                    new_category=args.get("new_category"),
                )
                if result.get("status") == "updated":
                    catalog_changed = True
            else:
                result = {"error": f"Unknown tool '{fn_name}'"}

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": json.dumps(result, default=str),
                }
            )

    fallback = _call_llm(messages, use_tools=False)
    final_text = ((fallback.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
    final_text = final_text or "Data fetch ho gaya hai, lekin summary complete nahi ho saki."
    save_chat_turn(user["id"], role_label, message, final_text)
    return {"reply": final_text, "tools_used": tools_used, "catalog_changed": catalog_changed}