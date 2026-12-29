export interface CsvColumn<T> {
  header: string;
  value: (row: T) => unknown;
}

function escapeCsvCell(raw: unknown): string {
  if (raw === null || raw === undefined) return "";
  const str =
    typeof raw === "object" ? JSON.stringify(raw) : String(raw);
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`;
  }
  return str;
}

export function serializeToCsv<T>(rows: T[], columns: CsvColumn<T>[]): string {
  const headerLine = columns.map((col) => escapeCsvCell(col.header)).join(",");
  const dataLines = rows.map((row) =>
    columns.map((col) => escapeCsvCell(col.value(row))).join(","),
  );
  return `\uFEFF${[headerLine, ...dataLines].join("\r\n")}`;
}

export function serializeToJson(data: unknown): string {
  return JSON.stringify(data, null, 2);
}

export function downloadTextFile(
  content: string,
  filename: string,
  mimeType: string,
): void {
  if (typeof document === "undefined" || typeof Blob === "undefined") {
    return;
  }
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
}

export function exportRowsAsCsv<T>(
  rows: T[],
  columns: CsvColumn<T>[],
  filename: string,
): void {
  const csv = serializeToCsv(rows, columns);
  downloadTextFile(
    csv,
    filename.endsWith(".csv") ? filename : `${filename}.csv`,
    "text/csv;charset=utf-8;",
  );
}

export function exportRowsAsJson(data: unknown, filename: string): void {
  const json = serializeToJson(data);
  downloadTextFile(
    json,
    filename.endsWith(".json") ? filename : `${filename}.json`,
    "application/json;charset=utf-8;",
  );
}
