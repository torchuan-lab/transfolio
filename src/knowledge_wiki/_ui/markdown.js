/**
 * Lightweight, XSS-safe Markdown & Diff renderer for TransFolio Companion UI.
 * Supports Obsidian callouts, clickable [S1] citations, and internal Vault links.
 */

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function stripFrontmatter(md) {
  const text = String(md ?? "").replace(/\r\n/g, "\n");
  if (!text.startsWith("---\n")) return text;
  const end = text.indexOf("\n---\n", 4);
  if (end === -1) return text;
  return text.slice(end + 5);
}

function safeHref(raw) {
  const trimmed = String(raw || "").trim();
  if (/^(https?:|mailto:)/i.test(trimmed)) return trimmed;
  return null;
}

function renderInline(raw, opts = {}) {
  let out = escapeHtml(raw);

  // Extract inline code first so formatting inside backticks isn't touched.
  const codeSlots = [];
  out = out.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  // Ask answers can link to evidence only through verified citation chips.
  const linkLabels = [];
  const holdLabel = (label) => {
    const idx = linkLabels.length;
    linkLabels.push(label);
    return `\u0000LINK${idx}\u0000`;
  };

  // Markdown links: [label](target)
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)/g, (_, label, target) => {
    if (opts.citationIds) return holdLabel(/^[SC]\d+$/.test(label) ? `[${label}]` : label);
    const decodedTarget = target.replace(/&amp;/g, "&");
    const ext = safeHref(decodedTarget);
    if (ext) {
      return `<a href="${escapeHtml(ext)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    if (!decodedTarget.startsWith("javascript:") && !decodedTarget.startsWith("data:")) {
      return `<a href="#" class="vault-link" data-vault-link="${escapeHtml(decodedTarget)}">${label}</a>`;
    }
    return label;
  });

  // Obsidian wikilinks: [[target|alias]] or [[target]]
  out = out.replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, target, alias) => {
    const label = alias || target;
    if (opts.citationIds) return holdLabel(label);
    return `<a href="#" class="vault-link" data-vault-link="${escapeHtml(target.trim())}">${label}</a>`;
  });

  // Bold & Italic
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");

  // Clickable [S1], [S2], [C1] citation tags when enabled
  if (opts.citations !== false) {
    const pattern = opts.citationIds ? /(?<![\\\[])\[(S[1-9][0-9]*)\](?![\](])/g : /\[([SC]\d+)\]/g;
    out = out.replace(pattern, (marker, cid) => {
      if (opts.citationIds && !opts.citationIds.has(cid)) return marker;
      return `<button type="button" class="cite-chip" data-cite="${escapeHtml(cid)}" title="点击查看原文证据 ${escapeHtml(cid)}">[${escapeHtml(cid)}]</button>`;
    });
  }

  if (opts.citationIds) out = out.replace(/\u0000LINK(\d+)\u0000/g, (_, i) => linkLabels[Number(i)] || "");
  // Restore inline code
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSlots[Number(i)] || "");
  return out;
}

function renderCodeBlock(lang, lines) {
  if (lang === "diff") {
    const colored = lines
      .map((line) => {
        const esc = escapeHtml(line);
        if (line.startsWith("+") && !line.startsWith("+++")) {
          return `<span class="diff-add">${esc || " "}</span>`;
        }
        if (line.startsWith("-") && !line.startsWith("---")) {
          return `<span class="diff-del">${esc || " "}</span>`;
        }
        if (line.startsWith("@@")) {
          return `<span class="diff-hunk">${esc}</span>`;
        }
        return `<span>${esc}\n</span>`;
      })
      .join("");
    return `<pre class="diff-block"><code>${colored}</code></pre>`;
  }
  return `<pre><code class="lang-${escapeHtml(lang || "text")}">${escapeHtml(lines.join("\n"))}</code></pre>`;
}

export function renderMarkdown(rawMd, opts = {}) {
  const clean = stripFrontmatter(rawMd)
    .replace(/<!--[\s\S]*?-->/g, "")
    .trim();
  if (!clean) return "";

  const lines = clean.split("\n");
  const html = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Blank line
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block
    const fence = line.match(/^(`{3,})([a-zA-Z0-9_-]*)\s*$/);
    if (fence) {
      const marker = fence[1];
      const lang = fence[2].toLowerCase();
      const buf = [];
      i++;
      while (i < lines.length && !lines[i].startsWith(marker)) {
        buf.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      html.push(renderCodeBlock(lang, buf));
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})\s*$/.test(line.trim())) {
      html.push("<hr />");
      i++;
      continue;
    }

    // Headings
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const lvl = heading[1].length;
      html.push(`<h${lvl}>${renderInline(heading[2].trim(), opts)}</h${lvl}>`);
      i++;
      continue;
    }

    // Table
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])
    ) {
      const splitRow = (row) =>
        row
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      const headers = splitRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        bodyRows.push(splitRow(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers.map((h) => `<th>${renderInline(h, opts)}</th>`).join("")}</tr></thead>`;
      const tbody = `<tbody>${bodyRows
        .map((r) => `<tr>${headers.map((_, idx) => `<td>${renderInline(r[idx] || "", opts)}</td>`).join("")}</tr>`)
        .join("")}</tbody>`;
      html.push(`<table>${thead}${tbody}</table>`);
      continue;
    }

    // Blockquote & Obsidian callouts (> [!quote] Title)
    if (line.trimStart().startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trimStart().startsWith(">")) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      const callout = qLines[0]?.match(/^\[!([a-zA-Z0-9_-]+)\][+-]?\s*(.*)$/);
      if (callout) {
        const title = callout[2].trim() || callout[1].toUpperCase();
        const body = qLines
          .slice(1)
          .filter((l) => l.trim())
          .map((l) => `<p>${renderInline(l, opts)}</p>`)
          .join("");
        html.push(`<div class="callout"><div class="callout-title">${escapeHtml(title)}</div>${body}</div>`);
      } else {
        const body = qLines
          .map((l) => (l.trim() ? `<p>${renderInline(l, opts)}</p>` : ""))
          .join("");
        html.push(`<blockquote>${body}</blockquote>`);
      }
      continue;
    }

    // Unordered list
    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*[-*+]\s+/, ""), opts)}</li>`);
        i++;
      }
      html.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""), opts)}</li>`);
        i++;
      }
      html.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    // Paragraph (consume consecutive plain lines)
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s|`{3,}|\s*[-*+]\s+|\s*\d+\.\s+|\s*>|(-{3,}|\*{3,})\s*$)/.test(lines[i])
    ) {
      para.push(lines[i].trim());
      i++;
    }
    if (para.length) {
      html.push(`<p>${renderInline(para.join(" "), opts)}</p>`);
    } else {
      i++;
    }
  }

  return html.join("\n");
}
