/**
 * Lightweight, zero-dependency, XSS-safe Markdown-to-HTML renderer for assistant replies.
 */

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function formatInline(raw: string): string {
  const escaped = escapeHtml(raw)
  const codeTokens: string[] = []

  // Protect inline code spans before formatting emphasis markers.
  let out = escaped.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.length
    codeTokens.push(`<code class="md-inline-code">${code}</code>`)
    return `\u0000CODE${idx}\u0000`
  })

  // Render safe http(s) links.
  out = out.replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a class="md-link" href="$2" target="_blank" rel="noopener noreferrer">$1</a>',
  )

  // Bold + italic, bold, italic, strikethrough.
  out = out.replace(/\*\*\*([^*\n]+?)\*\*\*/g, (_, inner) => `<strong><em>${inner.trim()}</em></strong>`)
  out = out.replace(/\*\*([^*\n]+?)\*\*/g, (_, inner) => `<strong>${inner.trim()}</strong>`)
  out = out.replace(/(?<!\*)\*([^\s*][^*\n]*?[^\s*]|[^\s*])\*(?!\*)/g, '<em>$1</em>')
  out = out.replace(/~~([^\n~]+?)~~/g, '<del>$1</del>')

  // Restore inline code spans.
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeTokens[Number(idx)] ?? '')
  return out
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '')
  return trimmed.split('|').map(cell => cell.trim())
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim()
  if (!trimmed.includes('|')) return false
  return /^\|?(?:\s*:?-{2,}:?\s*\|)+\s*(?:\s*:?-{2,}:?\s*)?\|?$/.test(trimmed)
}

export function renderMarkdown(markdown: string): string {
  if (!markdown) return ''
  const normalized = markdown.replace(/\r\n?/g, '\n')
  const fencedBlocks: string[] = []

  // Extract fenced code blocks so inner lines are never parsed as headings/lists.
  const withoutFences = normalized.replace(
    /```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g,
    (_, lang, code) => {
      const idx = fencedBlocks.length
      const langClass = lang ? ` class="language-${escapeHtml(lang)}"` : ''
      fencedBlocks.push(
        `<pre class="md-pre"><code${langClass}>${escapeHtml(code.replace(/\n$/, ''))}</code></pre>`,
      )
      return `\n\u0000FENCE${idx}\u0000\n`
    },
  )

  const lines = withoutFences.split('\n')
  const html: string[] = []
  let i = 0

  const isBlockStart = (line: string, nextLine?: string): boolean => {
    const trimmed = line.trim()
    if (!trimmed) return true
    if (/^\u0000FENCE\d+\u0000$/.test(trimmed)) return true
    if (/^(?:[-*_]\s*){3,}$/.test(trimmed)) return true
    if (/^(#{1,6})(?:\s+|(?![0-9\s#]))/.test(trimmed)) return true
    if (/^>/.test(trimmed)) return true
    if (/^\s*[-*•+]\s+/.test(line)) return true
    if (/^\s*\d+[.、)]\s+/.test(line)) return true
    if (trimmed.includes('|') && nextLine !== undefined && isTableSeparator(nextLine)) return true
    return false
  }

  while (i < lines.length) {
    const line = lines[i]
    const trimmed = line.trim()

    if (!trimmed) {
      i++
      continue
    }

    const fenceMatch = /^\u0000FENCE(\d+)\u0000$/.exec(trimmed)
    if (fenceMatch) {
      html.push(fencedBlocks[Number(fenceMatch[1])] ?? '')
      i++
      continue
    }

    if (/^(?:[-*_]\s*){3,}$/.test(trimmed)) {
      html.push('<hr class="md-hr" />')
      i++
      continue
    }

    const headingMatch = /^(#{1,6})(?:\s+|(?![0-9\s#]))(.+?)\s*#*$/.exec(trimmed)
    if (headingMatch) {
      const level = Math.min(4, headingMatch[1].length + 1)
      html.push(`<h${level} class="md-h md-h${headingMatch[1].length}">${formatInline(headingMatch[2])}</h${level}>`)
      i++
      continue
    }

    // Markdown pipe table
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line)
      i += 2
      const bodyRows: string[][] = []
      while (i < lines.length && lines[i].trim().includes('|') && !isTableSeparator(lines[i])) {
        bodyRows.push(splitTableRow(lines[i]))
        i++
      }
      const thead = `<thead><tr>${headers.map(h => `<th>${formatInline(h)}</th>`).join('')}</tr></thead>`
      const tbody = bodyRows.length
        ? `<tbody>${bodyRows
            .map(
              row =>
                `<tr>${headers
                  .map((_, colIdx) => `<td>${formatInline(row[colIdx] ?? '')}</td>`)
                  .join('')}</tr>`,
            )
            .join('')}</tbody>`
        : ''
      html.push(`<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`)
      continue
    }

    // Blockquote
    if (/^>/.test(trimmed)) {
      const quoteLines: string[] = []
      while (i < lines.length && /^>/.test(lines[i].trim())) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''))
        i++
      }
      html.push(`<blockquote class="md-quote">${quoteLines.map(formatInline).join('<br />')}</blockquote>`)
      continue
    }

    // Ordered or unordered list (supports nested sub-bullets, blank-line continuity & start offset)
    const ulMatch = /^(\s*)[-*•+]\s+(.+)$/.exec(line)
    const olMatch = /^(\s*)(\d+)[.、)]\s+(.+)$/.exec(line)
    if (ulMatch || olMatch) {
      const isOrdered = Boolean(olMatch)
      const tag = isOrdered ? 'ol' : 'ul'
      const baseIndent = (isOrdered ? olMatch![1] : ulMatch![1]).length
      const startNum = isOrdered ? Number(olMatch![2]) : 1
      const items: string[] = []

      const cleanDuplicateOrdinal = (rawItem: string): string =>
        rawItem
          .replace(/^(\*{0,2})\d+(?:[.)]\s+|、\s*)/, '$1')
          .trim()

      while (i < lines.length) {
        const cur = lines[i]
        const curMatch = isOrdered
          ? /^(\s*)(\d+)[.、)]\s+(.+)$/.exec(cur)
          : /^(\s*)[-*•+]\s+(.+)$/.exec(cur)
        if (!curMatch) break
        if (curMatch[1].length !== baseIndent) break

        const itemLead = isOrdered
          ? cleanDuplicateOrdinal(curMatch[3].trim())
          : curMatch[2].trim()
        const bodyParts: string[] = [formatInline(itemLead)]
        i++

        // Collect nested sub-lists or indented continuation lines belonging to this list item.
        while (i < lines.length) {
          const subLine = lines[i]
          const subTrim = subLine.trim()
          if (!subTrim) {
            // Peek ahead across blank lines: stay in the same list if the next non-blank line
            // is either a sibling item at baseIndent or an indented sub-item/continuation.
            let look = i + 1
            while (look < lines.length && !lines[look].trim()) look++
            if (look >= lines.length) break
            const peek = lines[look]
            const peekIndent = /^(\s*)/.exec(peek)?.[1].length ?? 0
            const peekSibling = isOrdered
              ? /^(\s*)(\d+)[.、)]\s+(.+)$/.exec(peek)
              : /^(\s*)[-*•+]\s+(.+)$/.exec(peek)
            if (peekSibling && peekSibling[1].length === baseIndent) {
              i = look
              break
            }
            if (peekIndent > baseIndent && (/^\s*[-*•+]\s+/.test(peek) || /^\s*\d+[.、)]\s+/.test(peek))) {
              i = look
              continue
            }
            break
          }

          const subUl = /^(\s+)[-*•+]\s+(.+)$/.exec(subLine)
          const subOl = /^(\s+)(\d+)[.、)]\s+(.+)$/.exec(subLine)
          const curIndent = /^(\s*)/.exec(subLine)?.[1].length ?? 0

          if (subUl && subUl[1].length > baseIndent) {
            const subItems: string[] = []
            while (i < lines.length) {
              const m = /^(\s+)[-*•+]\s+(.+)$/.exec(lines[i])
              if (!m || m[1].length <= baseIndent) break
              subItems.push(`<li>${formatInline(m[2].trim())}</li>`)
              i++
            }
            bodyParts.push(`<ul class="md-sublist">${subItems.join('')}</ul>`)
            continue
          }

          if (subOl && subOl[1].length > baseIndent) {
            const subStart = Number(subOl[2])
            const subItems: string[] = []
            while (i < lines.length) {
              const m = /^(\s+)(\d+)[.、)]\s+(.+)$/.exec(lines[i])
              if (!m || m[1].length <= baseIndent) break
              subItems.push(`<li>${formatInline(cleanDuplicateOrdinal(m[3].trim()))}</li>`)
              i++
            }
            const subStartAttr = subStart > 1 ? ` start="${subStart}"` : ''
            bodyParts.push(`<ol class="md-sublist"${subStartAttr}>${subItems.join('')}</ol>`)
            continue
          }

          // Top-level unordered sub-bullets immediately under an ordered item (e.g. LLM omits leading spaces):
          // only absorb if we are in an ordered list AND the next item after the bullets continues the ordered list.
          if (isOrdered && /^[-*•+]\s+(.+)$/.test(subLine)) {
            let look = i
            while (look < lines.length && (/^\s*[-*•+]\s+/.test(lines[look]) || !lines[look].trim())) {
              look++
            }
            const resumesOrdered =
              look < lines.length &&
              /^(\s*)(\d+)[.、)]\s+(.+)$/.test(lines[look]) &&
              ((/^(\s*)/.exec(lines[look])?.[1].length ?? 0) === baseIndent)
            if (resumesOrdered) {
              const subItems: string[] = []
              while (i < lines.length) {
                const m = /^\s*[-*•+]\s+(.+)$/.exec(lines[i])
                if (!m) break
                subItems.push(`<li>${formatInline(m[1].trim())}</li>`)
                i++
              }
              bodyParts.push(`<ul class="md-sublist">${subItems.join('')}</ul>`)
              continue
            }
          }

          if (curIndent > baseIndent && !isBlockStart(subLine, lines[i + 1])) {
            bodyParts.push(`<br />${formatInline(subTrim)}`)
            i++
            continue
          }
          break
        }

        items.push(`<li>${bodyParts.join('')}</li>`)
      }

      const startAttr = isOrdered && startNum > 1 ? ` start="${startNum}"` : ''
      html.push(`<${tag} class="md-list"${startAttr}>${items.join('')}</${tag}>`)
      continue
    }

    // Paragraph (consecutive non-block lines)
    const paraLines: string[] = []
    while (i < lines.length && !isBlockStart(lines[i], lines[i + 1])) {
      paraLines.push(lines[i].trim())
      i++
    }
    if (paraLines.length) {
      html.push(`<p>${paraLines.map(formatInline).join('<br />')}</p>`)
    } else {
      // Fallback safeguard to always advance index
      i++
    }
  }

  return html.join('\n')
}
