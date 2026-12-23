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

/**
 * The countries and product names a supply-chain CSV describes, so the
 * profile can show them as soon as the file is picked. The server sets the
 * same fields from the file on upload.
 */
export async function profileFromSupplyChainCsv(
  file: File,
): Promise<{ countries: string; products: string }> {
  const text = (await file.text()).replace(/^\uFEFF/, "");
  const lines = text.split(/\r?\n/).filter((l) => l.trim() !== "");
  const cells = (line: string) => line.split(",").map((c) => c.trim().replace(/^"|"$/g, ""));
  const header = lines.length ? cells(lines[0]).map((h) => h.toLowerCase()) : [];
  const [iType, iName, iCountry] = ["type", "name", "country"].map((c) => header.indexOf(c));
  const countries: string[] = [];
  const products: string[] = [];
  for (const line of lines.slice(1)) {
    const row = cells(line);
    const country = iCountry >= 0 ? row[iCountry] ?? "" : "";
    if (country && country.toLowerCase() !== "global"
        && !countries.some((c) => c.toLowerCase() === country.toLowerCase())) {
      countries.push(country);
    }
    if (iType >= 0 && iName >= 0 && (row[iType] ?? "").toLowerCase() === "product" && row[iName]) {
      products.push(row[iName]);
    }
  }
  return { countries: countries.join(", "), products: products.join(", ") };
}
