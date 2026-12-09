document.addEventListener("DOMContentLoaded", function () {
  var SQL_KEYWORDS = new Set([
    "SELECT", "FROM", "WHERE", "WITH", "AS", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
    "FULL", "CROSS", "ON", "GROUP", "BY", "HAVING", "ORDER", "LIMIT", "OFFSET", "OVER",
    "PARTITION", "CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "NOT", "IS", "NULL",
    "IN", "BETWEEN", "DISTINCT", "DELETE", "UPDATE", "SET", "INSERT", "INTO", "VALUES",
    "CREATE", "TABLE", "PRIMARY", "KEY", "REFERENCES", "INTERVAL", "DESC", "ASC", "FILTER",
    "DEFAULT", "UNIQUE", "RANGE", "ROWS", "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "EXISTS",
    "UNION", "ALL", "TOP", "FETCH", "NEXT", "ONLY", "DECIMAL", "VARCHAR", "INT", "TIMESTAMP", "DATE",
    "QUALIFY"
  ]);

  var SQL_FUNCTIONS = new Set([
    "COUNT", "SUM", "AVG", "MIN", "MAX", "ROUND", "CAST", "NULLIF", "COALESCE",
    "DENSE_RANK", "ROW_NUMBER", "RANK", "LAG", "LEAD", "DATE_TRUNC", "NOW",
    "CURRENT_DATE", "CURRENT_TIMESTAMP"
  ]);

  function tokenizeSqlLine(lineText) {
    var frag = document.createDocumentFragment();
    var tokenRe = /(--[^\n]*)|('(?:''|[^'])*')|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][A-Za-z0-9_]*)\b/g;
    var lastIndex = 0;
    var match;

    while ((match = tokenRe.exec(lineText)) !== null) {
      if (match.index > lastIndex) {
        frag.appendChild(document.createTextNode(lineText.slice(lastIndex, match.index)));
      }
      var text = match[0];
      var cls = null;
      if (match[1]) {
        cls = "tok-cmt";
      } else if (match[2]) {
        cls = "tok-str";
      } else if (match[3]) {
        cls = "tok-num";
      } else if (match[4]) {
        var upper = match[4].toUpperCase();
        if (SQL_FUNCTIONS.has(upper)) {
          cls = "tok-fn";
        } else if (SQL_KEYWORDS.has(upper)) {
          cls = "tok-kw";
        }
      }

      if (cls) {
        var span = document.createElement("span");
        span.className = cls;
        span.textContent = text;
        frag.appendChild(span);
      } else {
        frag.appendChild(document.createTextNode(text));
      }
      lastIndex = tokenRe.lastIndex;
    }

    if (lastIndex < lineText.length) {
      frag.appendChild(document.createTextNode(lineText.slice(lastIndex)));
    }
    return frag;
  }

  function highlightSQL(preEl) {
    if (!preEl) return;
    var raw = preEl.dataset.rawSql || preEl.textContent || "";
    preEl.dataset.rawSql = raw;
    if (!raw.trim()) return;

    var lines = raw.replace(/\r\n/g, "\n").split("\n");
    var outer = document.createDocumentFragment();

    lines.forEach(function (line, idx) {
      var row = document.createElement("span");
      row.className = "sql-line";

      var ln = document.createElement("span");
      ln.className = "sql-ln";
      ln.setAttribute("aria-hidden", "true");
      ln.textContent = String(idx + 1);

      var code = document.createElement("span");
      code.className = "sql-code";
      code.appendChild(tokenizeSqlLine(line));

      row.appendChild(ln);
      row.appendChild(code);
      outer.appendChild(row);
      if (idx < lines.length - 1) {
        outer.appendChild(document.createTextNode("\n"));
      }
    });

    preEl.textContent = "";
    preEl.appendChild(outer);
  }

  highlightSQL(document.getElementById("sqlOut"));
  var landingPreview = document.getElementById("landingPreviewCode");
  highlightSQL(landingPreview);

  // Landing Page Multi-Dialect Interactive Preview Switcher
  var PREVIEW_SAMPLES = {
    postgresql: [
      "WITH ranked AS (",
      "  SELECT",
      "    e.id,",
      "    e.name,",
      "    e.department,",
      "    e.salary,",
      "    DENSE_RANK() OVER (",
      "      PARTITION BY e.department",
      "      ORDER BY e.salary DESC",
      "    ) AS rnk",
      "  FROM employees AS e",
      ")",
      "SELECT id, name, department, salary, rnk",
      "FROM ranked",
      "WHERE rnk <= 3",
      "ORDER BY department, rnk;"
    ].join("\n"),
    tsql: [
      "WITH ranked AS (",
      "  SELECT",
      "    e.id,",
      "    e.name,",
      "    e.department,",
      "    e.salary,",
      "    DENSE_RANK() OVER (",
      "      PARTITION BY e.department",
      "      ORDER BY e.salary DESC",
      "    ) AS rnk",
      "  FROM employees AS e",
      ")",
      "SELECT id, name, department, salary, rnk",
      "FROM ranked",
      "WHERE rnk <= 3",
      "ORDER BY department, rnk;"
    ].join("\n"),
    bigquery: [
      "WITH ranked AS (",
      "  SELECT",
      "    e.id,",
      "    e.name,",
      "    e.department,",
      "    e.salary,",
      "    DENSE_RANK() OVER (",
      "      PARTITION BY e.department",
      "      ORDER BY e.salary DESC",
      "    ) AS rnk",
      "  FROM employees AS e",
      ")",
      "SELECT id, name, department, salary, rnk",
      "FROM ranked",
      "WHERE rnk <= 3",
      "ORDER BY department, rnk;"
    ].join("\n"),
    oracle: [
      "WITH ranked AS (",
      "  SELECT",
      "    e.id,",
      "    e.name,",
      "    e.department,",
      "    e.salary,",
      "    DENSE_RANK() OVER (",
      "      PARTITION BY e.department",
      "      ORDER BY e.salary DESC",
      "    ) AS rnk",
      "  FROM employees e",
      ")",
      "SELECT id, name, department, salary, rnk",
      "FROM ranked",
      "WHERE rnk <= 3",
      "ORDER BY department, rnk;"
    ].join("\n")
  };

  // Show distinct dialect idioms in BigQuery (QUALIFY) and T-SQL (ORDER BY ... OFFSET/FETCH style or TOP)
  PREVIEW_SAMPLES.tsql = [
    "SELECT TOP 100 PERCENT",
    "  id, name, department, salary, rnk",
    "FROM (",
    "  SELECT",
    "    e.id, e.name, e.department, e.salary,",
    "    DENSE_RANK() OVER (",
    "      PARTITION BY e.department",
    "      ORDER BY e.salary DESC",
    "    ) AS rnk",
    "  FROM employees AS e",
    ") AS ranked",
    "WHERE rnk <= 3",
    "ORDER BY department, rnk;"
  ].join("\n");

  PREVIEW_SAMPLES.bigquery = [
    "SELECT",
    "  e.id,",
    "  e.name,",
    "  e.department,",
    "  e.salary,",
    "  DENSE_RANK() OVER (",
    "    PARTITION BY e.department",
    "    ORDER BY e.salary DESC",
    "  ) AS rnk",
    "FROM employees AS e",
    "QUALIFY rnk <= 3",
    "ORDER BY department, rnk;"
  ].join("\n");

  var previewTabs = document.querySelectorAll(".preview-tab[data-preview-dialect]");
  previewTabs.forEach(function (tab) {
    tab.addEventListener("click", function () {
      var key = tab.getAttribute("data-preview-dialect");
      if (!landingPreview || !PREVIEW_SAMPLES[key]) return;
      previewTabs.forEach(function (btn) {
        var active = btn === tab;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });
      landingPreview.dataset.rawSql = PREVIEW_SAMPLES[key];
      highlightSQL(landingPreview);
    });
  });

  // Accessible Toast Notifications
  var toastEl = document.getElementById("toastRegion");
  var toastTimer = null;
  function showToast(message) {
    if (!toastEl || !message) return;
    toastEl.textContent = message;
    toastEl.classList.add("is-visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.classList.remove("is-visible");
    }, 2200);
  }

  var qInput = document.getElementById("q");
  var charCount = document.getElementById("charCount");
  var composerBox = document.getElementById("composerBox");
  var clearPromptBtn = document.getElementById("clearPromptBtn");
  var dialectSelect = document.getElementById("dialect");
  var dialectPills = document.querySelectorAll(".dialect-pill[data-dialect]");
  var navDialectLabel = document.getElementById("navDialectLabel");
  var sqlForm = document.getElementById("sqlForm");
  var genBtn = document.getElementById("genBtn");
  var loadingSkeleton = document.getElementById("loadingSkeleton");

  function syncDialectPills(val) {
    dialectPills.forEach(function (pill) {
      var isActive = pill.getAttribute("data-dialect") === val;
      pill.classList.toggle("active", isActive);
      pill.setAttribute("aria-pressed", isActive ? "true" : "false");
      if (isActive && navDialectLabel) {
        var lbl = pill.getAttribute("data-dialect-label");
        if (lbl) navDialectLabel.textContent = lbl;
      }
    });
  }

  function updateComposerMeta() {
    if (!qInput) return;
    if (charCount) {
      charCount.textContent = qInput.value.length + " / 2000";
    }
    qInput.style.height = "auto";
    qInput.style.height = Math.min(Math.max(qInput.scrollHeight, 78), 220) + "px";
  }

  function pulseComposer() {
    if (!composerBox) return;
    composerBox.classList.remove("pulse");
    void composerBox.offsetWidth;
    composerBox.classList.add("pulse");
    setTimeout(function () {
      composerBox.classList.remove("pulse");
    }, 600);
  }

  if (dialectSelect) {
    syncDialectPills(dialectSelect.value);
    dialectSelect.addEventListener("change", function () {
      syncDialectPills(dialectSelect.value);
    });
  }

  dialectPills.forEach(function (pill) {
    pill.addEventListener("click", function () {
      var val = pill.getAttribute("data-dialect");
      if (dialectSelect && val) {
        dialectSelect.value = val;
        syncDialectPills(val);
      }
    });
  });

  if (qInput) {
    updateComposerMeta();
    qInput.addEventListener("input", updateComposerMeta);
    qInput.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter" && sqlForm) {
        ev.preventDefault();
        if (qInput.value.trim()) {
          if (typeof sqlForm.requestSubmit === "function") {
            sqlForm.requestSubmit();
          } else {
            sqlForm.submit();
          }
        }
      }
    });
  }

  if (clearPromptBtn && qInput) {
    clearPromptBtn.addEventListener("click", function () {
      qInput.value = "";
      updateComposerMeta();
      qInput.focus();
    });
  }

  if (sqlForm && genBtn) {
    sqlForm.addEventListener("submit", function () {
      genBtn.classList.add("is-loading");
      genBtn.disabled = true;
      var lbl = genBtn.querySelector(".btn-label");
      if (lbl) lbl.textContent = "Generating SQL…";
      if (loadingSkeleton) loadingSkeleton.classList.add("is-active");
    });
  }

  document.querySelectorAll(".chip[data-prompt]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (!qInput) return;
      qInput.value = btn.getAttribute("data-prompt") || "";
      updateComposerMeta();
      pulseComposer();
      qInput.focus();
    });
  });

  function copyWithFeedback(btn, text, idleLabel, activeLabel, toastMsg) {
    if (!text || !navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () {
      btn.textContent = activeLabel;
      showToast(toastMsg || "Copied to clipboard");
      setTimeout(function () {
        btn.textContent = idleLabel;
      }, 1800);
    });
  }

  var copyBtn = document.getElementById("copyBtn");
  if (copyBtn) {
    copyBtn.addEventListener("click", function () {
      var el = document.getElementById("sqlOut");
      if (!el) return;
      var sql = el.dataset.rawSql || el.textContent || "";
      copyWithFeedback(copyBtn, sql, "Copy SQL", "Copied!", "SQL copied to clipboard");
    });
  }

  var wrapToggleBtn = document.getElementById("wrapToggleBtn");
  if (wrapToggleBtn) {
    wrapToggleBtn.addEventListener("click", function () {
      var el = document.getElementById("sqlOut");
      if (!el) return;
      var wrapped = el.classList.toggle("is-wrapped");
      wrapToggleBtn.setAttribute("aria-pressed", wrapped ? "true" : "false");
      wrapToggleBtn.textContent = wrapped ? "Unwrap" : "Wrap lines";
    });
  }

  document.querySelectorAll(".vault-reuse[data-reuse-q]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (!qInput) return;
      qInput.value = btn.getAttribute("data-reuse-q") || "";
      var dk = btn.getAttribute("data-reuse-dialect");
      if (dialectSelect && dk) {
        dialectSelect.value = dk;
        syncDialectPills(dk);
      }
      updateComposerMeta();
      pulseComposer();
      showToast("Prompt loaded into workbench");
      if (composerBox && typeof composerBox.scrollIntoView === "function") {
        composerBox.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      qInput.focus();
    });
  });

  document.querySelectorAll(".vault-copy[data-copy-sql]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      copyWithFeedback(btn, btn.getAttribute("data-copy-sql") || "", "Copy", "Copied", "Vault SQL copied to clipboard");
    });
  });

  var vaultSearch = document.getElementById("vaultSearch");
  var vaultList = document.getElementById("vaultList");
  var vaultEmptyFilter = document.getElementById("vaultEmptyFilter");
  var vaultCount = document.getElementById("vaultCount");
  if (vaultSearch && vaultList) {
    var allItems = Array.from(vaultList.querySelectorAll(".vault-item"));
    vaultSearch.addEventListener("input", function () {
      var needle = (vaultSearch.value || "").trim().toLowerCase();
      var visibleCount = 0;
      allItems.forEach(function (item) {
        var hay = item.getAttribute("data-vault-search") || "";
        var match = !needle || hay.indexOf(needle) !== -1;
        item.classList.toggle("is-hidden", !match);
        if (match) visibleCount += 1;
      });
      if (vaultEmptyFilter) {
        vaultEmptyFilter.classList.toggle("is-visible", visibleCount === 0);
      }
      if (vaultCount) {
        vaultCount.textContent = needle ? visibleCount + "/" + allItems.length : String(allItems.length);
      }
    });
  }

  document.querySelectorAll(".pw-toggle[data-toggle-pw]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var targetId = btn.getAttribute("data-toggle-pw");
      var inp = targetId ? document.getElementById(targetId) : null;
      if (!inp) return;
      var show = inp.type === "password";
      inp.type = show ? "text" : "password";
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.textContent = show ? "Hide" : "Show";
    });
  });

  var pwRules = document.getElementById("pwRules");
  var pwInput = document.getElementById("password");
  if (pwRules && pwInput) {
    var lenRule = pwRules.querySelector('[data-rule="len"]');
    var mixRule = pwRules.querySelector('[data-rule="mix"]');
    pwInput.addEventListener("input", function () {
      var val = pwInput.value || "";
      if (lenRule) lenRule.classList.toggle("met", val.length >= 8);
      if (mixRule) mixRule.classList.toggle("met", /[A-Za-z]/.test(val) && /[^A-Za-z]/.test(val));
    });
  }
});
