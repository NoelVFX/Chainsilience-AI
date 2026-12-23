/**
 * Quick client-side check of a supply-chain CSV before it is sent, so an
 * obviously wrong file is caught before the account is created or the twin
 * is replaced. The server repeats these checks (and more) on upload.
 */
const TEMPLATE_HINT = "Download the template to see the expected format.";

export async function checkSupplyChainCsv(file: File): Promise<string | null> {
  if (!file.name.toLowerCase().endsWith(".csv")) {
    return `“${file.name}” isn't a CSV file. Export your sheet as .csv and try again.`;
  }
  const text = (await file.text()).replace(/^\uFEFF/, "");
  const lines = text.split(/\r?\n/).filter((l) => l.trim() !== "");
  if (lines.length === 0) return `The file is empty. ${TEMPLATE_HINT}`;

  const header = lines[0].split(",").map((h) => h.trim().replace(/^"|"$/g, "").toLowerCase());
  const missing = ["type", "name"].filter((c) => !header.includes(c));
  if (missing.length) {
    return `The CSV is missing the column(s): ${missing.join(", ")}. ${TEMPLATE_HINT}`;
  }
  if (lines.length < 2) return `The CSV has a header but no rows. ${TEMPLATE_HINT}`;
  return null;
}
