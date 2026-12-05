document.addEventListener("DOMContentLoaded", function () {
  var SQL_KEYWORDS = new Set([
    "SELECT", "FROM", "WHERE", "WITH", "AS", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
    "FULL", "CROSS", "ON", "GROUP", "BY", "HAVING", "ORDER", "LIMIT", "OFFSET", "OVER",
    "PARTITION", "CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "NOT", "IS", "NULL",
    "IN", "BETWEEN", "DISTINCT", "DELETE", "UPDATE", "SET", "INSERT", "INTO", "VALUES",
    "CREATE", "TABLE", "PRIMARY", "KEY", "REFERENCES", "INTERVAL", "DESC", "ASC", "FILTER",
    "DEFAULT", "UNIQUE", "RANGE", "ROWS", "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "EXISTS",
    "UNION", "ALL", "TOP", "FETCH", "NEXT", "ONLY", "DECIMAL", "VARCHAR", "INT", "TIMESTAMP", "DATE"
  ]);

  var SQL_FUNCTIONS = new Set([
    "COUNT", "SUM", "AVG", "MIN", "MAX", "ROUND", "CAST", "NULLIF", "COALESCE",
    "DENSE_RANK", "ROW_NUMBER", "RANK", "LAG", "LEAD", "DATE_TRUNC", "NOW",
    "CURRENT_DATE", "CURRENT_TIMESTAMP"
  ]);

  function highlightSQL(preEl) {
    if (!preEl) return;
    var raw = preEl.textContent || "";
    preEl.dataset.rawSql = raw;
    if (!raw.trim()) return;

    var tokenRe = /(--[^\n]*)|('(?:''|[^'])*')|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][A-Za-z0-9_]*)\b/g;
    var frag = document.createDocumentFragment();
    var lastIndex = 0;
    var match;

    while ((match = tokenRe.exec(raw)) !== null) {
      if (match.index > lastIndex) {
        frag.appendChild(document.createTextNode(raw.slice(lastIndex, match.index)));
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

    if (lastIndex < raw.length) {
      frag.appendChild(document.createTextNode(raw.slice(lastIndex)));
    }
    preEl.textContent = "";
    preEl.appendChild(frag);
  }

  highlightSQL(document.getElementById("sqlOut"));
  document.querySelectorAll(".code-preview").forEach(highlightSQL);

  var qInput = document.getElementById("q");
  var charCount = document.getElementById("charCount");
  var composerBox = document.getElementById("composerBox");
  var dialectSelect = document.getElementById("dialect");
  var dialectPills = document.querySelectorAll(".dialect-pill[data-dialect]");
  var sqlForm = document.getElementById("sqlForm");
  var genBtn = document.getElementById("genBtn");

  function syncDialectPills(val) {
    dialectPills.forEach(function (pill) {
      pill.classList.toggle("active", pill.getAttribute("data-dialect") === val);
    });
  }

  function updateComposerMeta() {
    if (!qInput) return;
    if (charCount) {
      charCount.textContent = qInput.value.length + " / 2000";
    }
    qInput.style.height = "auto";
    qInput.style.height = Math.min(qInput.scrollHeight, 220) + "px";
  }

  function pulseComposer() {
    if (!composerBox) return;
    composerBox.classList.remove("pulse");
    void composerBox.offsetWidth;
    composerBox.classList.add("pulse");
    setTimeout(function () {
      composerBox.classList.remove("pulse");
    }, 650);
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

  if (sqlForm && genBtn) {
    sqlForm.addEventListener("submit", function () {
      genBtn.classList.add("is-loading");
      genBtn.disabled = true;
      var lbl = genBtn.querySelector(".btn-label");
      if (lbl) lbl.textContent = "Generating SQL…";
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

  function copyWithFeedback(btn, text, idleLabel, activeLabel) {
    if (!text || !navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () {
      btn.textContent = activeLabel;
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
      copyWithFeedback(copyBtn, sql, "Copy SQL", "Copied!");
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
      if (composerBox && typeof composerBox.scrollIntoView === "function") {
        composerBox.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      qInput.focus();
    });
  });

  document.querySelectorAll(".vault-copy[data-copy-sql]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      copyWithFeedback(btn, btn.getAttribute("data-copy-sql") || "", "Copy", "Copied");
    });
  });

  document.querySelectorAll(".pw-toggle[data-toggle-pw]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var targetId = btn.getAttribute("data-toggle-pw");
      var inp = targetId ? document.getElementById(targetId) : null;
      if (!inp) return;
      var show = inp.type === "password";
      inp.type = show ? "text" : "password";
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
