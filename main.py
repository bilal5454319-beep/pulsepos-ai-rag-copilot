import hashlib
import os
import secrets
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

import pyodbc
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr, Field

from ai_copilot import get_user_chat_history, run_copilot_chat

pyodbc.pooling = True

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="PulsePOS — SQL Server (RBAC)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SQL_SERVER = os.getenv("SQL_SERVER", r"DESKTOP-G72CV6R\SQLEXPRESS")
SQL_DB = os.getenv("SQL_DB", "pos_sql")
ODBC_DRIVER = os.getenv("ODBC_DRIVER", "ODBC Driver 17 for SQL Server")

CONN_STR = (
    f"DRIVER={{{ODBC_DRIVER}}};"
    f"SERVER={SQL_SERVER};"
    f"DATABASE={SQL_DB};"
    f"Trusted_Connection=yes;"
)

ACTIVE_TOKENS: Dict[str, dict] = {}
TAX_RATE = Decimal("0.05")


def get_conn():
    return pyodbc.connect(CONN_STR, autocommit=False)


def _ensure_sessions_table(conn):
    cur = conn.cursor()
    cur.execute(
        """
        IF OBJECT_ID('dbo.user_sessions', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.user_sessions (
                token VARCHAR(128) PRIMARY KEY,
                user_id INT NOT NULL,
                full_name NVARCHAR(120) NOT NULL,
                email NVARCHAR(160) NOT NULL,
                role VARCHAR(20) NOT NULL,
                created_at DATETIME2 NOT NULL DEFAULT SYSDATETIME()
            );
            CREATE INDEX IX_user_sessions_user_id ON dbo.user_sessions(user_id);
        END
        """
    )


def _ensure_sku_sequence(conn):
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


def _generate_next_sku(conn) -> str:
    _ensure_sku_sequence(conn)
    cur = conn.cursor()

    # Existing POS-### numbers ka max nikal kar sequence ko us se aage align rakhein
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


def save_session_token(token: str, user: dict):
    ACTIVE_TOKENS[token] = user
    conn = get_conn()
    try:
        _ensure_sessions_table(conn)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO dbo.user_sessions (token, user_id, full_name, email, role)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token, user["id"], user["full_name"], user["email"], user["role"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


def get_session_user(token: str) -> Optional[dict]:
    if token in ACTIVE_TOKENS:
        return ACTIVE_TOKENS[token]
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id, full_name, email, role FROM dbo.user_sessions WHERE token = ?",
            (token,),
        )
        row = cur.fetchone()
        if row:
            user = {"id": row[0], "full_name": row[1], "email": row[2], "role": row[3]}
            ACTIVE_TOKENS[token] = user
            return user
        return None
    except Exception:
        return None
    finally:
        conn.close()


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if "$" not in stored_hash:
        return False
    salt, _ = stored_hash.split("$", 1)
    return hash_password(password, salt) == stored_hash


def require_user(authorization: Optional[str] = Header(default=None)) -> dict:
    if not authorization:
        raise HTTPException(status_code=401, detail="Login required")
    token = authorization.replace("Bearer ", "").strip()
    user = get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Session expired. Please login again")
    return user


def require_admin(user: dict):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required for this action")


class SignupRequest(BaseModel):
    full_name: str = Field(..., min_length=2)
    email: EmailStr
    password: str = Field(..., min_length=4)
    role: str = Field(default="cashier")


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1)
    role: Optional[str] = Field(default=None)


class ProductIn(BaseModel):
    sku: str = Field(default="")
    name: str = Field(..., min_length=1)
    category: str = Field(default="General", min_length=1)
    price: float = Field(..., ge=0)
    stock: int = Field(..., ge=0)


class SaleItemIn(BaseModel):
    product_id: int
    quantity: int = Field(..., gt=0)


class SaleCreate(BaseModel):
    customer_name: str = Field(default="Walk-in Customer", min_length=1)
    payment_method: str = Field(default="Cash")
    items: List[SaleItemIn] = Field(..., min_length=1)


class SaleStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(Completed|Refunded|Cancelled)$")


class CopilotChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)


@app.get("/")
def serve_ui():
    index_file = BASE_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_file)


@app.get("/styles.css")
def serve_css():
    css_file = BASE_DIR / "styles.css"
    if not css_file.exists():
        raise HTTPException(status_code=404, detail="styles.css not found")
    return FileResponse(css_file)


@app.get("/app.js")
def serve_js():
    js_file = BASE_DIR / "app.js"
    if not js_file.exists():
        raise HTTPException(status_code=404, detail="app.js not found")
    return FileResponse(js_file)


@app.post("/auth/signup")
def signup(payload: SignupRequest):
    role = payload.role.lower() if payload.role.lower() in ("admin", "cashier") else "cashier"
    email_clean = payload.email.strip().lower()
    pw_hash = hash_password(payload.password)

    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM dbo.users WHERE email = ?", (email_clean,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="Email already registered")

        cur.execute(
            """
            INSERT INTO dbo.users (full_name, email, password_hash, role)
            OUTPUT INSERTED.id, INSERTED.full_name, INSERTED.email, INSERTED.role
            VALUES (?, ?, ?, ?)
            """,
            (payload.full_name.strip(), email_clean, pw_hash, role),
        )
        row = cur.fetchone()
        conn.commit()

        token = secrets.token_hex(24)
        user = {"id": row[0], "full_name": row[1], "email": row[2], "role": row[3]}
        save_session_token(token, user)
        return {"token": token, "user": user, "message": f"Account created ({user['role']})"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/auth/login")
def login(payload: LoginRequest):
    email_clean = payload.email.strip().lower()
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, full_name, email, password_hash, role FROM dbo.users WHERE email = ?",
            (email_clean,),
        )
        row = cur.fetchone()
        if not row or not verify_password(payload.password, row[3]):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        actual_role = row[4].lower()
        if payload.role and payload.role.strip().lower() != actual_role:
            raise HTTPException(
                status_code=403,
                detail=f"Role mismatch: This account is registered as '{actual_role.upper()}', not '{payload.role.upper()}'.",
            )

        token = secrets.token_hex(24)
        user = {"id": row[0], "full_name": row[1], "email": row[2], "role": row[4]}
        save_session_token(token, user)
        return {"token": token, "user": user, "message": f"Signed in as {user['full_name']} ({user['role']})"}
    finally:
        conn.close()


@app.get("/users")
def list_users(authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, full_name, email, role, created_at FROM dbo.users ORDER BY id DESC")
        return [
            {
                "id": r[0],
                "full_name": r[1],
                "email": r[2],
                "role": r[3],
                "created_at": str(r[4]),
            }
            for r in cur.fetchall()
        ]
    finally:
        conn.close()


@app.get("/products")
def list_products(
    q: Optional[str] = None,
    category: Optional[str] = None,
    authorization: Optional[str] = Header(default=None),
):
    require_user(authorization)
    conn = get_conn()
    try:
        cur = conn.cursor()
        sql = "SELECT id, sku, name, category, price, stock, created_at FROM dbo.products WHERE 1=1"
        params = []
        if q and q.strip():
            like_val = f"%{q.strip()}%"
            sql += " AND (name LIKE ? OR sku LIKE ? OR category LIKE ?)"
            params.extend([like_val, like_val, like_val])
        if category and category.strip() and category.lower() != "all":
            sql += " AND category = ?"
            params.append(category.strip())
        sql += " ORDER BY id DESC"

        cur.execute(sql, params)
        return [
            {
                "id": r[0],
                "sku": r[1],
                "name": r[2],
                "category": r[3],
                "price": float(r[4]),
                "stock": r[5],
                "created_at": str(r[6]),
            }
            for r in cur.fetchall()
        ]
    finally:
        conn.close()


@app.post("/products")
def create_product(payload: ProductIn, authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        clean_sku = payload.sku.strip()
        if not clean_sku:
            clean_sku = _generate_next_sku(conn)
        else:
            cur.execute("SELECT id FROM dbo.products WHERE sku = ?", (clean_sku,))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail="SKU already exists")

        cur.execute(
            """
            INSERT INTO dbo.products (sku, name, category, price, stock)
            OUTPUT INSERTED.id
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                clean_sku,
                payload.name.strip(),
                payload.category.strip() or "General",
                Decimal(str(payload.price)),
                payload.stock,
            ),
        )
        new_id = cur.fetchone()[0]
        conn.commit()
        return {"id": new_id, "sku": clean_sku, "message": f"Product created ({clean_sku})"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/products/{product_id}")
def update_product(
    product_id: int,
    payload: ProductIn,
    authorization: Optional[str] = Header(default=None),
):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, sku FROM dbo.products WHERE id = ?", (product_id,))
        existing = cur.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Product not found")

        clean_sku = payload.sku.strip() or existing[1]
        cur.execute(
            "SELECT id FROM dbo.products WHERE sku = ? AND id <> ?",
            (clean_sku, product_id),
        )
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="SKU already in use by another product")

        cur.execute(
            """
            UPDATE dbo.products
            SET sku = ?, name = ?, category = ?, price = ?, stock = ?
            WHERE id = ?
            """,
            (
                clean_sku,
                payload.name.strip(),
                payload.category.strip() or "General",
                Decimal(str(payload.price)),
                payload.stock,
                product_id,
            ),
        )
        conn.commit()
        return {"id": product_id, "sku": clean_sku, "message": "Product updated"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.delete("/products/{product_id}")
def delete_product(product_id: int, authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM dbo.sale_items WHERE product_id = ?", (product_id,))
        if cur.fetchone()[0] > 0:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete product because it exists in sales history",
            )

        cur.execute("DELETE FROM dbo.products WHERE id = ?", (product_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Product not found")
        conn.commit()
        return {"message": "Product deleted"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/sales")
def create_sale(payload: SaleCreate, authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    conn = get_conn()
    try:
        cur = conn.cursor()
        subtotal = Decimal("0.00")
        prepared_items = []

        for item in payload.items:
            cur.execute(
                "SELECT id, name, price, stock FROM dbo.products WHERE id = ?",
                (item.product_id,),
            )
            prod = cur.fetchone()
            if not prod:
                raise HTTPException(status_code=404, detail=f"Product #{item.product_id} not found")
            if prod[3] < item.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock for '{prod[1]}' (available: {prod[3]})",
                )

            unit_price = Decimal(str(prod[2]))
            line_total = unit_price * item.quantity
            subtotal += line_total
            prepared_items.append(
                {
                    "product_id": prod[0],
                    "product_name": prod[1],
                    "quantity": item.quantity,
                    "unit_price": unit_price,
                    "line_total": line_total,
                }
            )

        tax_amount = (subtotal * TAX_RATE).quantize(Decimal("0.01"))
        total_amount = subtotal + tax_amount
        invoice_no = f"INV-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2).upper()}"

        cur.execute(
            """
            INSERT INTO dbo.sales (
                invoice_no, customer_name, cashier_name, payment_method, status,
                subtotal, tax_amount, total_amount, created_by
            )
            OUTPUT INSERTED.id, INSERTED.invoice_no
            VALUES (?, ?, ?, ?, 'Completed', ?, ?, ?, ?)
            """,
            (
                invoice_no,
                payload.customer_name.strip() or "Walk-in Customer",
                user["full_name"],
                payload.payment_method,
                subtotal,
                tax_amount,
                total_amount,
                user["id"],
            ),
        )
        sale_id, inv_no = cur.fetchone()

        for p_item in prepared_items:
            cur.execute(
                """
                INSERT INTO dbo.sale_items (sale_id, product_id, product_name, quantity, unit_price, line_total)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_id,
                    p_item["product_id"],
                    p_item["product_name"],
                    p_item["quantity"],
                    p_item["unit_price"],
                    p_item["line_total"],
                ),
            )
            cur.execute(
                "UPDATE dbo.products SET stock = stock - ? WHERE id = ?",
                (p_item["quantity"], p_item["product_id"]),
            )

        conn.commit()
        return {
            "id": sale_id,
            "invoice_no": inv_no,
            "total_amount": float(total_amount),
            "message": f"Sale {inv_no} completed",
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/sales")
def list_sales(authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    conn = get_conn()
    try:
        cur = conn.cursor()
        if user["role"] == "admin":
            cur.execute(
                """
                SELECT id, invoice_no, customer_name, cashier_name, payment_method, status,
                       subtotal, tax_amount, total_amount, created_at
                FROM dbo.sales
                ORDER BY id DESC
                """
            )
        else:
            cur.execute(
                """
                SELECT id, invoice_no, customer_name, cashier_name, payment_method, status,
                       subtotal, tax_amount, total_amount, created_at
                FROM dbo.sales
                WHERE created_by = ?
                ORDER BY id DESC
                """,
                (user["id"],),
            )

        sales_rows = cur.fetchall()
        results = []
        for s in sales_rows:
            cur.execute(
                """
                SELECT product_id, product_name, quantity, unit_price, line_total
                FROM dbo.sale_items
                WHERE sale_id = ?
                """,
                (s[0],),
            )
            items = [
                {
                    "product_id": i[0],
                    "product_name": i[1],
                    "quantity": i[2],
                    "unit_price": float(i[3]),
                    "line_total": float(i[4]),
                }
                for i in cur.fetchall()
            ]
            results.append(
                {
                    "id": s[0],
                    "invoice_no": s[1],
                    "customer_name": s[2],
                    "cashier_name": s[3],
                    "payment_method": s[4],
                    "status": s[5],
                    "subtotal": float(s[6]),
                    "tax_amount": float(s[7]),
                    "total_amount": float(s[8]),
                    "created_at": str(s[9]),
                    "items": items,
                }
            )
        return results
    finally:
        conn.close()


@app.patch("/sales/{sale_id}/status")
def update_sale_status(
    sale_id: int,
    payload: SaleStatusUpdate,
    authorization: Optional[str] = Header(default=None),
):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT status FROM dbo.sales WHERE id = ?", (sale_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Sale not found")

        old_status = row[0]
        new_status = payload.status
        if old_status == new_status:
            return {"message": f"Sale already {new_status}"}

        if old_status == "Completed" and new_status in ("Refunded", "Cancelled"):
            cur.execute("SELECT product_id, quantity FROM dbo.sale_items WHERE sale_id = ?", (sale_id,))
            for prod_id, qty in cur.fetchall():
                cur.execute("UPDATE dbo.products SET stock = stock + ? WHERE id = ?", (qty, prod_id))

        if old_status in ("Refunded", "Cancelled") and new_status == "Completed":
            cur.execute("SELECT product_id, quantity FROM dbo.sale_items WHERE sale_id = ?", (sale_id,))
            for prod_id, qty in cur.fetchall():
                cur.execute("SELECT name, stock FROM dbo.products WHERE id = ?", (prod_id,))
                p = cur.fetchone()
                if not p or p[1] < qty:
                    raise HTTPException(status_code=400, detail="Insufficient stock to re-complete order")
                cur.execute("UPDATE dbo.products SET stock = stock - ? WHERE id = ?", (qty, prod_id))

        cur.execute("UPDATE dbo.sales SET status = ? WHERE id = ?", (new_status, sale_id))
        conn.commit()
        return {"message": f"Sale status updated to {new_status}"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.delete("/sales/{sale_id}")
def delete_sale(sale_id: int, authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    require_admin(user)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT status FROM dbo.sales WHERE id = ?", (sale_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Sale not found")

        if row[0] == "Completed":
            cur.execute("SELECT product_id, quantity FROM dbo.sale_items WHERE sale_id = ?", (sale_id,))
            for prod_id, qty in cur.fetchall():
                cur.execute("UPDATE dbo.products SET stock = stock + ? WHERE id = ?", (qty, prod_id))

        cur.execute("DELETE FROM dbo.sales WHERE id = ?", (sale_id,))
        conn.commit()
        return {"message": "Sale deleted"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/ai/history")
def copilot_history(authorization: Optional[str] = Header(default=None)):
    user = require_user(authorization)
    return {"messages": get_user_chat_history(user)}


@app.post("/ai/chat")
def copilot_chat(
    payload: CopilotChatIn,
    authorization: Optional[str] = Header(default=None),
):
    user = require_user(authorization)
    try:
        return run_copilot_chat(get_conn, user=user, message=payload.message.strip())
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))