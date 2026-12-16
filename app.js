const API = "http://127.0.0.1:8001";
const TAX_RATE = 0.05;

let products = [];
let allCatalogProducts = [];
let sales = [];
let users = [];
let cart = [];
let gateMode = "login";
let token = sessionStorage.getItem("pos_sql_token") || "";
let currentUser = JSON.parse(sessionStorage.getItem("pos_sql_user") || "null");

function escJs(val) {
  return String(val ?? "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

function isAdmin() {
  return currentUser && currentUser.role === "admin";
}

function showBanner(msg, isErr = false) {
  const el = document.getElementById("banner");
  el.textContent = msg;
  el.className = "banner " + (isErr ? "err" : "ok");
  el.classList.remove("hidden");
}

function showGateBanner(msg, isErr = true) {
  const el = document.getElementById("gateBanner");
  el.textContent = msg;
  el.className = "banner " + (isErr ? "err" : "ok");
  el.classList.remove("hidden");
}

function authHeaders() {
  const h = { "Content-Type": "application/json" };
  if (token) h["Authorization"] = `Bearer ${token}`;
  return h;
}

function setGateMode(mode) {
  gateMode = mode;
  const isSignup = mode === "signup";
  document.getElementById("gateSubmitBtn").textContent = isSignup ? "Create Account" : "Sign In";
  const roleLabel = document.getElementById("gateRoleLabel");
  if (roleLabel) {
    roleLabel.textContent = isSignup ? "Account Role" : "Login As (Role)";
  }
  document.getElementById("gateSignupFields").classList.toggle("hidden", !isSignup);
  document.getElementById("gateLoginBtn").classList.toggle("active", !isSignup);
  document.getElementById("gateSignupBtn").classList.toggle("active", isSignup);
  document.getElementById("gateBanner").classList.add("hidden");
}

async function handleGateSubmit(e) {
  e.preventDefault();
  const email = document.getElementById("gateEmail").value.trim();
  const password = document.getElementById("gatePassword").value;
  const role = document.getElementById("gateRole").value;
  const endpoint = gateMode === "signup" ? "/auth/signup" : "/auth/login";
  const body =
    gateMode === "signup"
      ? {
          full_name: document.getElementById("gateName").value.trim(),
          role,
          email,
          password,
        }
      : { email, password, role };

  try {
    const res = await fetch(`${API}${endpoint}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Authentication failed");

    token = data.token;
    currentUser = data.user;
    sessionStorage.setItem("pos_sql_token", token);
    sessionStorage.setItem("pos_sql_user", JSON.stringify(currentUser));
    document.getElementById("gateForm").reset();
    await enterWorkspace(data.message);
  } catch (err) {
    showGateBanner(err.message, true);
  }
}

function resetCopilotChatUI() {
  const box = document.getElementById("copilotMessages");
  if (!box) return;
  const name = currentUser?.full_name || "User";
  const role = (currentUser?.role || "staff").toUpperCase();
  box.innerHTML = "";
  const welcome = document.createElement("div");
  welcome.className = "chat-msg bot";
  welcome.textContent = `Salam ${name} (${role})! Main aap ka Store Copilot hoon. Stock, products, policies, ya sales ke baray mein poochein.`;
  box.appendChild(welcome);
}

async function loadCopilotHistory() {
  resetCopilotChatUI();
  try {
    const res = await fetch(`${API}/ai/history`, { headers: authHeaders() });
    if (!res.ok) return;
    const data = await res.json();
    (data.messages || []).forEach((m) => {
      appendCopilotMsg(m.role === "user" ? "user" : "bot", m.content);
    });
  } catch {
    // Ignore if MongoDB history is unavailable
  }
}

function logout() {
  token = "";
  currentUser = null;
  cart = [];
  sessionStorage.removeItem("pos_sql_token");
  sessionStorage.removeItem("pos_sql_user");
  toggleCopilotDrawer(false);
  const box = document.getElementById("copilotMessages");
  if (box) box.innerHTML = "";
  document.getElementById("posWorkspace").classList.add("hidden");
  document.getElementById("authGate").classList.remove("hidden");
}

function applyRolePermissions() {
  const admin = isAdmin();
  document.querySelectorAll(".admin-only").forEach((el) => {
    el.classList.toggle("hidden", !admin);
  });

  document.getElementById("userBadge").textContent = `${currentUser.full_name} · ${currentUser.role.toUpperCase()}`;
  document.getElementById("roleHint").textContent = admin
    ? "Admin Access: Manage products, view all sales history, update/delete invoices, and view staff."
    : "Cashier Access: Process POS sales, check live stock, and view your own sales history.";

  document.getElementById("kpiSalesLabel").textContent = admin ? "Completed Sales" : "My Sales";
  document.getElementById("historyTitle").textContent = admin ? "All Sales History (Admin)" : "My Sales History";
}

function updateKPIs() {
  document.getElementById("kpiProducts").textContent = products.length;
  const totalStock = products.reduce((sum, p) => sum + Number(p.stock || 0), 0);
  document.getElementById("kpiStock").textContent = totalStock;

  const completed = sales.filter((s) => s.status === "Completed");
  document.getElementById("kpiSalesCount").textContent = completed.length;
  const rev = completed.reduce((sum, s) => sum + Number(s.total_amount || 0), 0);
  document.getElementById("kpiRevenue").textContent = rev.toFixed(2);
}

function refreshCategories() {
  const select = document.getElementById("categoryFilter");
  const current = select.value;
  const cats = [...new Set(allCatalogProducts.map((p) => p.category).filter(Boolean))].sort();
  select.innerHTML =
    `<option value="all">All Categories</option>` +
    cats.map((c) => `<option value="${c}">${c}</option>`).join("");
  if (cats.includes(current)) select.value = current;
}

function refreshCopilotProducts() {
  const select = document.getElementById("copilotProductSelect");
  if (!select) return;
  const prev = select.value;
  const sorted = [...allCatalogProducts].sort((a, b) =>
    String(a.sku || "").localeCompare(String(b.sku || ""), undefined, { numeric: true })
  );
  select.innerHTML =
    `<option value="">Select Product...</option>` +
    sorted
      .map(
        (p) =>
          `<option value="${escapeHtml(p.sku)}">${escapeHtml(p.sku)} · ${escapeHtml(p.name)}</option>`
      )
      .join("");
  if (prev && sorted.some((p) => p.sku === prev)) {
    select.value = prev;
  }
}

function renderProducts() {
  const tbody = document.getElementById("productsBody");
  const admin = isAdmin();
  if (!products.length) {
    tbody.innerHTML = `<tr><td colspan="6">No products found.</td></tr>`;
    return;
  }

  tbody.innerHTML = products
    .map((p) => {
      const safeName = escJs(p.name);
      const adminButtons = admin
        ? `
          <button type="button" class="btn-xs btn-edit" onclick="editProduct(${p.id})">Edit</button>
          <button type="button" class="btn-xs btn-del" onclick="deleteProduct(${p.id}, '${safeName}')">Del</button>
        `
        : "";
      return `
        <tr>
          <td><code>${p.sku}</code></td>
          <td><strong>${p.name}</strong></td>
          <td>${p.category}</td>
          <td>${Number(p.price).toFixed(2)}</td>
          <td>${p.stock}</td>
          <td>
            <button type="button" class="btn-xs btn-add-cart" onclick="addToCart(${p.id})" ${p.stock <= 0 ? "disabled" : ""}>+ Cart</button>
            ${adminButtons}
          </td>
        </tr>
      `;
    })
    .join("");
}

async function loadProducts() {
  const q = document.getElementById("searchInput").value.trim();
  const category = document.getElementById("categoryFilter").value;
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (category && category !== "all") params.set("category", category);

  const res = await fetch(`${API}/products?${params.toString()}`, { headers: authHeaders() });
  if (res.status === 401) return logout();
  if (!res.ok) throw new Error("Failed to load products");
  products = await res.json();

  if (!q && (!category || category === "all")) {
    allCatalogProducts = [...products];
  } else {
    const allRes = await fetch(`${API}/products`, { headers: authHeaders() });
    if (allRes.ok) {
      allCatalogProducts = await allRes.json();
    }
  }

  refreshCategories();
  refreshCopilotProducts();
  renderProducts();
  updateKPIs();
}

function resetProductForm() {
  document.getElementById("editingProductId").value = "";
  document.getElementById("prodFormTitle").textContent = "Add Product (Admin)";
  document.getElementById("prodSubmitBtn").textContent = "Save Product";
  document.getElementById("cancelProdBtn").classList.add("hidden");
  document.getElementById("productForm").reset();
  document.getElementById("sku").value = "";
  document.getElementById("category").value = "General";
  document.getElementById("price").value = "1500";
  document.getElementById("stock").value = "10";
}

function editProduct(id) {
  if (!isAdmin()) return showBanner("Only Admin can edit products", true);
  const p = products.find((item) => item.id === id);
  if (!p) return;
  document.getElementById("editingProductId").value = p.id;
  document.getElementById("prodFormTitle").textContent = `Edit Product #${p.id}`;
  document.getElementById("prodSubmitBtn").textContent = "Update Product";
  document.getElementById("cancelProdBtn").classList.remove("hidden");
  document.getElementById("sku").value = p.sku;
  document.getElementById("prodName").value = p.name;
  document.getElementById("category").value = p.category;
  document.getElementById("price").value = p.price;
  document.getElementById("stock").value = p.stock;
}

async function handleProductSave(e) {
  e.preventDefault();
  if (!isAdmin()) return showBanner("Only Admin can save products", true);

  const editId = document.getElementById("editingProductId").value;
  const payload = {
    sku: document.getElementById("sku").value.trim(),
    name: document.getElementById("prodName").value.trim(),
    category: document.getElementById("category").value.trim() || "General",
    price: Number(document.getElementById("price").value),
    stock: Number(document.getElementById("stock").value),
  };

  const url = editId ? `${API}/products/${editId}` : `${API}/products`;
  const method = editId ? "PUT" : "POST";

  try {
    const res = await fetch(url, {
      method,
      headers: authHeaders(),
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Save failed");

    resetProductForm();
    showBanner(data.message);
    await loadProducts();
  } catch (err) {
    showBanner(err.message, true);
  }
}

async function deleteProduct(id, name) {
  if (!isAdmin()) return showBanner("Only Admin can delete products", true);
  if (!confirm(`Delete product "${name}"?`)) return;
  try {
    const res = await fetch(`${API}/products/${id}`, {
      method: "DELETE",
      headers: authHeaders(),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Delete failed");
    showBanner(data.message);
    await loadProducts();
  } catch (err) {
    showBanner(err.message, true);
  }
}

function addToCart(productId) {
  const prod = products.find((p) => p.id === productId);
  if (!prod || prod.stock <= 0) return;

  const existing = cart.find((c) => c.product_id === productId);
  if (existing) {
    if (existing.quantity >= prod.stock) {
      return showBanner(`Max stock (${prod.stock}) reached for ${prod.name}`, true);
    }
    existing.quantity += 1;
  } else {
    cart.push({
      product_id: prod.id,
      name: prod.name,
      price: Number(prod.price),
      stock: Number(prod.stock),
      quantity: 1,
    });
  }
  renderCart();
}

function updateCartQty(productId, qty) {
  const item = cart.find((c) => c.product_id === productId);
  if (!item) return;
  const num = Number(qty);
  if (num <= 0) {
    cart = cart.filter((c) => c.product_id !== productId);
  } else if (num > item.stock) {
    item.quantity = item.stock;
    showBanner(`Only ${item.stock} in stock for ${item.name}`, true);
  } else {
    item.quantity = num;
  }
  renderCart();
}

function renderCart() {
  const container = document.getElementById("cartItems");
  if (!cart.length) {
    container.innerHTML = `<p class="muted">Cart is empty. Click "+ Cart" on a product.</p>`;
  } else {
    container.innerHTML = cart
      .map(
        (item) => `
        <div class="cart-row">
          <div>
            <strong>${item.name}</strong><br />
            <span class="muted">${item.price.toFixed(2)} each</span>
          </div>
          <div class="qty-box">
            <input type="number" min="1" max="${item.stock}" value="${item.quantity}" onchange="updateCartQty(${item.product_id}, this.value)" />
            <button type="button" class="btn-xs btn-del" onclick="updateCartQty(${item.product_id}, 0)">✕</button>
          </div>
        </div>
      `
      )
      .join("");
  }

  const subtotal = cart.reduce((sum, i) => sum + i.price * i.quantity, 0);
  const tax = subtotal * TAX_RATE;
  const total = subtotal + tax;

  document.getElementById("cartSubtotal").textContent = subtotal.toFixed(2);
  document.getElementById("cartTax").textContent = tax.toFixed(2);
  document.getElementById("cartTotal").textContent = total.toFixed(2);
}

/* --- Printable Thermal / PDF Receipt Generator --- */
function printReceiptBySaleId(saleId) {
  const sale = sales.find((s) => Number(s.id) === Number(saleId));
  if (!sale) return showBanner("Receipt record not found", true);
  openReceiptPrintWindow(sale);
}

function openReceiptPrintWindow(sale) {
  const itemsRows = (sale.items || [])
    .map(
      (i) => `
      <tr>
        <td>${escapeHtml(i.product_name)}</td>
        <td style="text-align:center;">${i.quantity}</td>
        <td style="text-align:right;">${Number(i.unit_price).toFixed(2)}</td>
        <td style="text-align:right;">${Number(i.line_total).toFixed(2)}</td>
      </tr>
    `
    )
    .join("");

  const receiptHtml = `<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <title>Receipt - ${escapeHtml(sale.invoice_no)}</title>
  <style>
    body { font-family: "Courier New", monospace; width: 320px; margin: 16px auto; color: #111; font-size: 12px; }
    h2 { margin: 0 0 4px; text-align: center; font-size: 16px; }
    .sub { text-align: center; color: #555; margin-bottom: 10px; font-size: 11px; }
    .line { border-top: 1px dashed #444; margin: 8px 0; }
    .meta div { display: flex; justify-content: space-between; margin: 2px 0; }
    table { width: 100%; border-collapse: collapse; margin-top: 6px; }
    th, td { padding: 4px 2px; border-bottom: 1px dotted #ccc; font-size: 11px; }
    th { text-align: left; }
    .totals div { display: flex; justify-content: space-between; margin: 3px 0; }
    .grand { font-weight: bold; font-size: 14px; border-top: 1px dashed #444; padding-top: 5px; margin-top: 5px; }
    .foot { text-align: center; margin-top: 12px; font-size: 11px; color: #444; }
    @media print { body { margin: 0; width: 100%; } }
  </style>
</head>
<body>
  <h2>PulsePOS Store</h2>
  <div class="sub">Official Sales Receipt · Islamabad</div>
  <div class="line"></div>
  <div class="meta">
    <div><span>Invoice:</span><strong>${escapeHtml(sale.invoice_no)}</strong></div>
    <div><span>Date:</span><span>${escapeHtml(sale.created_at || new Date().toLocaleString())}</span></div>
    <div><span>Customer:</span><span>${escapeHtml(sale.customer_name)}</span></div>
    <div><span>Cashier:</span><span>${escapeHtml(sale.cashier_name || "-")}</span></div>
    <div><span>Payment:</span><span>${escapeHtml(sale.payment_method)} (${escapeHtml(sale.status)})</span></div>
  </div>
  <div class="line"></div>
  <table>
    <thead>
      <tr>
        <th>Item</th>
        <th style="text-align:center;">Qty</th>
        <th style="text-align:right;">Rate</th>
        <th style="text-align:right;">Total</th>
      </tr>
    </thead>
    <tbody>${itemsRows}</tbody>
  </table>
  <div class="line"></div>
  <div class="totals">
    <div><span>Subtotal:</span><span>PKR ${Number(sale.subtotal).toFixed(2)}</span></div>
    <div><span>Tax (5%):</span><span>PKR ${Number(sale.tax_amount).toFixed(2)}</span></div>
    <div class="grand"><span>GRAND TOTAL:</span><span>PKR ${Number(sale.total_amount).toFixed(2)}</span></div>
  </div>
  <div class="line"></div>
  <div class="foot">
    Unopened items returnable within 7 days with invoice.<br/>
    Thank you for shopping with PulsePOS!
  </div>
  <script>window.onload = function() { window.print(); };</script>
</body>
</html>`;

  const win = window.open("", "_blank", "width=400,height=620");
  if (!win) {
    showBanner("Popup blocked — use the 'Receipt' button in Sales History to print.", true);
    return;
  }
  win.document.open();
  win.document.write(receiptHtml);
  win.document.close();
}

async function checkout() {
  if (!cart.length) return showBanner("Add at least one item to cart first", true);

  const payload = {
    customer_name: document.getElementById("customerName").value.trim() || "Walk-in Customer",
    payment_method: document.getElementById("paymentMethod").value,
    items: cart.map((i) => ({ product_id: i.product_id, quantity: i.quantity })),
  };

  try {
    const res = await fetch(`${API}/sales`, {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Checkout failed");

    cart = [];
    renderCart();
    showBanner(`${data.message} — Total: ${Number(data.total_amount).toFixed(2)}`);
    await Promise.all([loadProducts(), loadSales()]);

    const createdSale = sales.find((s) => Number(s.id) === Number(data.id));
    if (createdSale) {
      openReceiptPrintWindow(createdSale);
    }
  } catch (err) {
    showBanner(err.message, true);
  }
}

async function loadSales() {
  const res = await fetch(`${API}/sales`, { headers: authHeaders() });
  if (res.status === 401) return logout();
  if (!res.ok) throw new Error("Failed to load sales");
  sales = await res.json();
  renderSales();
  updateKPIs();
}

function renderSales() {
  const tbody = document.getElementById("salesBody");
  const admin = isAdmin();
  if (!sales.length) {
    tbody.innerHTML = `<tr><td colspan="${admin ? 8 : 7}">No sales records found.</td></tr>`;
    return;
  }

  tbody.innerHTML = sales
    .map((s) => {
      const safeInv = escJs(s.invoice_no);
      const itemsText = (s.items || []).map((i) => `${i.product_name} ×${i.quantity}`).join(", ");
      const adminCell = admin
        ? `
          <td>
            <button type="button" class="btn-xs btn-receipt" onclick="printReceiptBySaleId(${s.id})">Receipt</button>
            <select class="btn-xs" onchange="changeSaleStatus(${s.id}, this.value)">
              <option value="Completed" ${s.status === "Completed" ? "selected" : ""}>Completed</option>
              <option value="Refunded" ${s.status === "Refunded" ? "selected" : ""}>Refunded</option>
              <option value="Cancelled" ${s.status === "Cancelled" ? "selected" : ""}>Cancelled</option>
            </select>
            <button type="button" class="btn-xs btn-del" onclick="deleteSale(${s.id}, '${safeInv}')">Delete</button>
          </td>
        `
        : "";

      return `
        <tr>
          <td>
            <strong>${s.invoice_no}</strong>
            ${!admin ? `<br/><button type="button" class="btn-xs btn-receipt" onclick="printReceiptBySaleId(${s.id})">Receipt</button>` : ""}
          </td>
          <td>${s.cashier_name || "-"}</td>
          <td>${s.customer_name}</td>
          <td>${itemsText || "-"}</td>
          <td>${s.payment_method}</td>
          <td><strong>${Number(s.total_amount).toFixed(2)}</strong></td>
          <td><span class="status-pill status-${s.status}">${s.status}</span></td>
          ${adminCell}
        </tr>
      `;
    })
    .join("");
}

async function changeSaleStatus(saleId, status) {
  if (!isAdmin()) return showBanner("Only Admin can change sale status", true);
  try {
    const res = await fetch(`${API}/sales/${saleId}/status`, {
      method: "PATCH",
      headers: authHeaders(),
      body: JSON.stringify({ status }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Status update failed");
    showBanner(data.message);
    await Promise.all([loadProducts(), loadSales()]);
  } catch (err) {
    showBanner(err.message, true);
  }
}

async function deleteSale(saleId, invoiceNo) {
  if (!isAdmin()) return showBanner("Only Admin can delete sales", true);
  if (!confirm(`Delete sale ${invoiceNo}?`)) return;
  try {
    const res = await fetch(`${API}/sales/${saleId}`, {
      method: "DELETE",
      headers: authHeaders(),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Delete failed");
    showBanner(data.message);
    await Promise.all([loadProducts(), loadSales()]);
  } catch (err) {
    showBanner(err.message, true);
  }
}

async function loadUsers() {
  if (!isAdmin()) return;
  const res = await fetch(`${API}/users`, { headers: authHeaders() });
  if (!res.ok) return;
  users = await res.json();
  const tbody = document.getElementById("usersBody");
  tbody.innerHTML = users
    .map(
      (u) => `
      <tr>
        <td>${u.id}</td>
        <td><strong>${u.full_name}</strong></td>
        <td>${u.email}</td>
        <td><span class="badge">${u.role.toUpperCase()}</span></td>
        <td>${u.created_at}</td>
      </tr>
    `
    )
    .join("");
}

async function enterWorkspace(welcomeMsg = "") {
  document.getElementById("authGate").classList.add("hidden");
  document.getElementById("posWorkspace").classList.remove("hidden");
  applyRolePermissions();
  renderCart();
  if (welcomeMsg) showBanner(welcomeMsg);
  await Promise.all([loadProducts(), loadSales(), loadUsers(), loadCopilotHistory()]);
}

/* --- AI Store Copilot Logic --- */
function toggleCopilotDrawer(forceOpen = null) {
  const drawer = document.getElementById("copilotDrawer");
  if (!drawer) return;
  const shouldOpen = forceOpen !== null ? forceOpen : drawer.classList.contains("hidden");
  drawer.classList.toggle("hidden", !shouldOpen);
  if (shouldOpen) {
    document.getElementById("copilotInput")?.focus();
  }
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatInlineMd(text) {
  return escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
}

function renderBotMarkdownToHtml(rawText) {
  const lines = String(rawText ?? "").split("\n");
  let html = "";
  let inList = false;
  let tableRows = [];

  const flushList = () => {
    if (inList) {
      html += "</ul>";
      inList = false;
    }
  };

  const flushTable = () => {
    if (!tableRows.length) return;
    const parsed = tableRows
      .map((r) =>
        r
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((cell) => cell.trim())
      )
      .filter((cells) => !cells.every((c) => /^:?-+:?$/.test(c)));

    if (parsed.length) {
      const [headers, ...body] = parsed;
      html += `<div class="chat-table-wrap"><table class="chat-table"><thead><tr>`;
      headers.forEach((h) => {
        html += `<th>${formatInlineMd(h)}</th>`;
      });
      html += `</tr></thead><tbody>`;
      body.forEach((row) => {
        html += `<tr>`;
        row.forEach((cell) => {
          html += `<td>${formatInlineMd(cell)}</td>`;
        });
        html += `</tr>`;
      });
      html += `</tbody></table></div>`;
    }
    tableRows = [];
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      flushList();
      tableRows.push(trimmed);
      continue;
    }
    flushTable();

    if (/^[-*]\s+/.test(trimmed)) {
      if (!inList) {
        html += "<ul>";
        inList = true;
      }
      html += `<li>${formatInlineMd(trimmed.replace(/^[-*]\s+/, ""))}</li>`;
    } else if (!trimmed) {
      flushList();
    } else {
      flushList();
      html += `<p>${formatInlineMd(trimmed)}</p>`;
    }
  }

  flushTable();
  flushList();
  return html || `<p>${formatInlineMd(rawText)}</p>`;
}

function appendCopilotMsg(role, text, toolsUsed = []) {
  const box = document.getElementById("copilotMessages");
  if (!box) return;
  const div = document.createElement("div");
  div.className = `chat-msg ${role}`;

  if (role === "bot") {
    div.innerHTML = renderBotMarkdownToHtml(text);
    if (Array.isArray(toolsUsed) && toolsUsed.length) {
      const meta = document.createElement("span");
      meta.className = "chat-tools";
      meta.textContent = `Tools: ${toolsUsed.join(", ")}`;
      div.appendChild(meta);
    }
  } else {
    div.textContent = text;
  }

  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

async function handleCopilotSubmit(e) {
  e.preventDefault();
  const input = document.getElementById("copilotInput");
  const sendBtn = document.getElementById("copilotSendBtn");
  const msg = (input?.value || "").trim();
  if (!msg) return;

  appendCopilotMsg("user", msg);
  input.value = "";
  sendBtn.disabled = true;

  try {
    const res = await fetch(`${API}/ai/chat`, {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({ message: msg }),
    });
    const data = await res.json();
    if (res.status === 401) {
      toggleCopilotDrawer(false);
      return logout();
    }
    if (!res.ok) throw new Error(data.detail || "Copilot request failed");

    appendCopilotMsg("bot", data.reply || "No response", data.tools_used || []);
    if (data.catalog_changed) {
      await loadProducts();
    }
  } catch (err) {
    appendCopilotMsg("bot", `Error: ${err.message}`);
  } finally {
    sendBtn.disabled = false;
    input.focus();
  }
}

document.getElementById("gateLoginBtn").addEventListener("click", () => setGateMode("login"));
document.getElementById("gateSignupBtn").addEventListener("click", () => setGateMode("signup"));
document.getElementById("gateForm").addEventListener("submit", handleGateSubmit);
document.getElementById("logoutBtn").addEventListener("click", logout);

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(btn.dataset.tab).classList.add("active");
  });
});

document.getElementById("productForm").addEventListener("submit", handleProductSave);
document.getElementById("cancelProdBtn").addEventListener("click", resetProductForm);
document.getElementById("searchInput").addEventListener("input", loadProducts);
document.getElementById("categoryFilter").addEventListener("change", loadProducts);

document.getElementById("checkoutBtn").addEventListener("click", checkout);
document.getElementById("clearCartBtn").addEventListener("click", () => {
  cart = [];
  renderCart();
});

document.getElementById("copilotToggleBtn")?.addEventListener("click", () => toggleCopilotDrawer());
document.getElementById("copilotCloseBtn")?.addEventListener("click", () => toggleCopilotDrawer(false));
document.getElementById("copilotForm")?.addEventListener("submit", handleCopilotSubmit);

document.getElementById("copilotProductSelect")?.addEventListener("change", (e) => {
  const sku = (e.target.value || "").trim();
  if (!sku) return;
  const input = document.getElementById("copilotInput");
  if (!input) return;
  toggleCopilotDrawer(true);
  input.value = `${sku} ka price aur stock batao`;
  document.getElementById("copilotForm")?.requestSubmit();
  e.target.value = "";
});

document.querySelectorAll(".quick-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    const prompt = chip.getAttribute("data-prompt") || "";
    const input = document.getElementById("copilotInput");
    if (!input || !prompt) return;
    toggleCopilotDrawer(true);
    input.value = prompt;
    document.getElementById("copilotForm")?.requestSubmit();
  });
});

(async function init() {
  if (token && currentUser) {
    try {
      await enterWorkspace();
    } catch {
      logout();
    }
  }
})();