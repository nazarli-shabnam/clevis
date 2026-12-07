// Minimal RFC-4180 CSV serialiser with spreadsheet formula-injection defense.

/**
 * Serialise one field. Formula-like values (leading =, +, -, @, tab, CR; plain numbers excepted)
 * get a leading single quote so an export can't smuggle a formula into a spreadsheet; then RFC-4180 quoting.
 * A ";" is the list separator of spreadsheets in some locales (az, tr, de, ...), where a quoted field is not
 * enough: in a row `alice,"fix;=1+1"` the opening quote is not at the start of the cell, so such a program reads
 * the quote as text and splits the field at the ";". So the text after every ";" is neutralised as well, and the
 * field is quoted for RFC 4180.
 */
const FORMULA_START = /^[=+\-@\t\r]/
const PLAIN_NUMBER = /^-?\d+(\.\d+)?$/
const neutralise = (part: string): string => (FORMULA_START.test(part) && !PLAIN_NUMBER.test(part) ? `'${part}` : part)

function escapeField(value: unknown): string {
  let s = value === null || value === undefined ? "" : String(value)
  s = s.split(";").map(neutralise).join(";")
  return /[",;\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

export interface CsvColumn<T> {
  header: string
  value: (row: T) => unknown
}

/** Render `rows` as a CSV string with a header line. Uses CRLF line endings per RFC 4180. */
export function toCsv<T>(rows: readonly T[], columns: readonly CsvColumn<T>[]): string {
  const lines = [columns.map((c) => escapeField(c.header)).join(",")]
  for (const row of rows) {
    lines.push(columns.map((c) => escapeField(c.value(row))).join(","))
  }
  return lines.join("\r\n")
}
