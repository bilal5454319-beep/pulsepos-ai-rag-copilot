# PulsePOS — AI POS & RAG Copilot

Role-based Point of Sale (POS) web application built with **FastAPI**, **SQL Server**, and **MongoDB**, featuring an **AI Store Copilot** with live SQL queries, Admin inventory actions, local RAG document retrieval, and printable receipts.

## Key Features
- **Role-Based Access Control (RBAC):** Separate `Admin` and `Cashier` workflows for catalog management, checkout, sales history, and staff visibility.
- **Automatic Sequential SKUs:** Auto-generates `POS-###` SKUs when adding new products.
- **Printable Receipts:** Browser-based thermal/PDF receipt printing from checkout and sales records.
- **AI Store Copilot:** OpenAI-compatible LLM tool-calling (Groq default) backed by MongoDB session memory, SQL Server read/write tools, and local RAG search over `store_docs/`.

## Project Structure
- `main.py` — FastAPI backend, authentication/RBAC, products, SKU sequence, and sales endpoints.
- `ai_copilot.py` — AI Store Copilot, SQL/Admin tools, MongoDB chat memory, and RAG retrieval over `store_docs/`.
- `index.html`, `app.js`, `styles.css` — Frontend POS interface, cart, receipt view, and Copilot drawer.
- `store_docs/` — Store SOPs, policies, and reference documents used by RAG.

## Run Locally
 Install dependencies:
   ```bash
   pip install fastapi uvicorn pyodbc pymongo pydantic pypdf

   Set your environment variables (SQL_SERVER, SQL_DB, ODBC_DRIVER, MONGO_URI, GROQ_API_KEY).

Start the server:

Bash
uvicorn main:app --reload --port 8001
Open http://127.0.0.1:8001 in your browser.
