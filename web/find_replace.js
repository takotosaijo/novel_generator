(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.NovelFindReplace = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  function escapeLiteral(text) {
    return String(text).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function findMatches(text, query, caseSensitive) {
    const source = String(text || "");
    const search = String(query || "");
    if (!search) return [];
    const pattern = new RegExp(
      escapeLiteral(search),
      caseSensitive ? "g" : "gi"
    );
    const matches = [];
    let match;
    while ((match = pattern.exec(source)) !== null) {
      matches.push({
        start: match.index,
        end: match.index + match[0].length,
        text: match[0],
      });
      if (!match[0].length) pattern.lastIndex += 1;
    }
    return matches;
  }

  function replaceMatches(text, matches, replacement) {
    let result = String(text || "");
    const value = String(replacement || "");
    const ordered = (matches || [])
      .slice()
      .sort((left, right) => right.start - left.start);
    for (const match of ordered) {
      result =
        result.slice(0, match.start) + value + result.slice(match.end);
    }
    return result;
  }

  function lineNumberAt(text, index) {
    const start = Math.max(0, Math.min(Number(index) || 0, String(text || "").length));
    return String(text || "").slice(0, start).split("\n").length;
  }

  function matchContext(text, start, end, radius) {
    const source = String(text || "");
    const left = Math.max(0, Number(start) || 0);
    const right = Math.max(left, Number(end) || left);
    const contextSize = Number.isFinite(Number(radius)) ? Number(radius) : 22;
    const lineStart = source.lastIndexOf("\n", Math.max(0, left - 1)) + 1;
    let lineEnd = source.indexOf("\n", right);
    if (lineEnd === -1) lineEnd = source.length;
    const prefixStart = Math.max(lineStart, left - contextSize);
    const suffixEnd = Math.min(lineEnd, right + contextSize);
    return {
      line: lineNumberAt(source, left),
      prefix: source.slice(prefixStart, left),
      value: source.slice(left, right),
      suffix: source.slice(right, suffixEnd),
      truncatedLeft: prefixStart > lineStart,
      truncatedRight: suffixEnd < lineEnd,
    };
  }

  return {
    findMatches,
    replaceMatches,
    lineNumberAt,
    matchContext,
  };
});
