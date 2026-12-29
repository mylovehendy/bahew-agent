import assert from "node:assert/strict";
import test from "node:test";
import {
  BACKEND_CONTENT_MAX_CHARS,
  DEFAULT_MAX_UPLOAD_BYTES,
  DEFAULT_SPLIT_PART_MAX_CHARS,
  buildPartTitle,
  buildSplitPartMetadata,
  classifyFileForIngest,
  extractDocumentError,
  isPlainTextFile,
  parseMetadataJsonInput,
  splitLargeDocumentText,
} from "../src/lib/knowledgeIngestHelpers.ts";

test("splitLargeDocumentText returns single part for short text and empty array for blank", () => {
  assert.deepEqual(splitLargeDocumentText("   \n  ", { baseTitle: "Empty" }), []);

  const parts = splitLargeDocumentText("Hello world", { baseTitle: "  Quick Note  " });
  assert.equal(parts.length, 1);
  assert.equal(parts[0].index, 1);
  assert.equal(parts[0].total, 1);
  assert.equal(parts[0].title, "Quick Note");
  assert.equal(parts[0].content, "Hello world");
  assert.equal(parts[0].charCount, 11);
});

test("splitLargeDocumentText splits on Markdown headings and ignores headings inside code fences", () => {
  const doc = [
    "# Intro",
    "A".repeat(420),
    "```bash",
    "# comment inside code block should not split",
    "echo hi",
    "```",
    "B".repeat(200),
    "## Chapter 2",
    "C".repeat(550),
    "## Chapter 3",
    "D".repeat(400),
  ].join("\n");

  const parts = splitLargeDocumentText(doc, {
    baseTitle: "Manual",
    maxPartChars: 1000,
  });

  assert.ok(parts.length >= 2);
  // First split should happen right before "## Chapter 2", NOT inside the fenced bash block.
  assert.ok(parts[0].content.includes("# comment inside code block should not split"));
  assert.ok(parts[0].content.includes("```"));
  assert.ok(parts[1].content.startsWith("## Chapter 2"));
  assert.equal(parts[0].title, `Manual (Part 1/${parts.length})`);
  assert.equal(parts[parts.length - 1].title, `Manual (Part ${parts.length}/${parts.length})`);
});

test("splitLargeDocumentText falls back cleanly on headingless text and oversized >1M text", () => {
  // Headingless paragraph text
  const paragraphs = Array.from({ length: 12 }, (_, i) => `P${i} ` + "x".repeat(250)).join("\n\n");
  const paraParts = splitLargeDocumentText(paragraphs, {
    baseTitle: "NoHeading",
    maxPartChars: 1000,
  });
  assert.ok(paraParts.length >= 3);
  for (const part of paraParts) {
    assert.ok(part.charCount <= 1000);
    assert.ok(part.charCount > 0);
  }

  // >1,000,000 char continuous text with no headings or newlines
  const huge = "字".repeat(1_050_000);
  const hugeParts = splitLargeDocumentText(huge, {
    baseTitle: "Huge Book",
    maxPartChars: DEFAULT_SPLIT_PART_MAX_CHARS,
  });
  assert.equal(hugeParts.length, 6);
  let totalChars = 0;
  for (const part of hugeParts) {
    assert.ok(part.charCount <= DEFAULT_SPLIT_PART_MAX_CHARS);
    assert.ok(part.charCount < BACKEND_CONTENT_MAX_CHARS);
    totalChars += part.charCount;
  }
  assert.equal(totalChars, 1_050_000);
});

test("buildPartTitle caps oversized titles at 255 characters including part suffix", () => {
  const longTitle = "超".repeat(300);
  const single = buildPartTitle(longTitle, 1, 1);
  assert.equal(single.length, 255);

  const multi = buildPartTitle(longTitle, 12, 34);
  assert.equal(multi.length, 255);
  assert.ok(multi.endsWith(" (Part 12/34)"));
});

test("isPlainTextFile and classifyFileForIngest route files accurately", () => {
  assert.equal(isPlainTextFile({ name: "guide.MD" }), true);
  assert.equal(isPlainTextFile({ name: "data.json", type: "application/json" }), true);
  assert.equal(isPlainTextFile({ name: "notes", type: "text/plain; charset=utf-8" }), true);
  assert.equal(isPlainTextFile({ name: "scan.pdf", type: "application/pdf" }), false);

  // <= 10 MiB always uses /v1/files upload
  assert.equal(
    classifyFileForIngest({ name: "a.pdf", size: DEFAULT_MAX_UPLOAD_BYTES, type: "application/pdf" }),
    "file_upload",
  );
  assert.equal(
    classifyFileForIngest({ name: "a.md", size: 1024, type: "text/markdown" }),
    "file_upload",
  );

  // > 10 MiB text files split client-side
  assert.equal(
    classifyFileForIngest({ name: "book.md", size: DEFAULT_MAX_UPLOAD_BYTES + 1 }),
    "client_text_split",
  );
  assert.equal(
    classifyFileForIngest({ name: "dump.json", size: DEFAULT_MAX_UPLOAD_BYTES + 500 }),
    "client_text_split",
  );

  // > 10 MiB binary files rejected with guidance
  assert.equal(
    classifyFileForIngest({ name: "scan.pdf", size: DEFAULT_MAX_UPLOAD_BYTES + 1, type: "application/pdf" }),
    "too_large_binary",
  );
  assert.equal(
    classifyFileForIngest({ name: "doc.docx", size: DEFAULT_MAX_UPLOAD_BYTES + 10 }),
    "too_large_binary",
  );
  assert.equal(
    classifyFileForIngest({ name: "img.png", size: DEFAULT_MAX_UPLOAD_BYTES + 10, type: "image/png" }),
    "too_large_binary",
  );
});

test("parseMetadataJsonInput, buildSplitPartMetadata, and extractDocumentError behave properly", () => {
  assert.deepEqual(parseMetadataJsonInput(""), {});
  assert.deepEqual(parseMetadataJsonInput("   "), {});
  assert.deepEqual(parseMetadataJsonInput('{"category":"manual","ver":2}'), {
    category: "manual",
    ver: 2,
  });

  assert.throws(() => parseMetadataJsonInput("{bad json"), /JSON 对象/);
  assert.throws(() => parseMetadataJsonInput('["a","b"]'), /JSON 对象/);
  assert.throws(() => parseMetadataJsonInput("null"), /JSON 对象/);
  assert.throws(() => parseMetadataJsonInput('"str"'), /JSON 对象/);
  assert.throws(() => parseMetadataJsonInput("123"), /JSON 对象/);

  const merged = buildSplitPartMetadata(
    { category: "docs" },
    {
      splitGroupId: "grp-1",
      sourceTitle: "Book",
      partIndex: 2,
      partTotal: 5,
      sourceFilename: "book.md",
    },
  );
  assert.deepEqual(merged, {
    category: "docs",
    split_group_id: "grp-1",
    source_title: "Book",
    split_part_index: 2,
    split_part_total: 5,
    source_filename: "book.md",
  });

  assert.equal(extractDocumentError({ metadata: { error: "Parse failed" } }), "Parse failed");
  assert.equal(
    extractDocumentError({ metadata: { last_reindex_error: "  Embedding timeout  " } }),
    "Embedding timeout",
  );
  assert.equal(extractDocumentError({ metadata: {} }), null);
  assert.equal(extractDocumentError({}), null);
});
