"use client";

import { useEffect, useState } from "react";

import { EarthLoader } from "@/components/EarthLoader";
import { ApiError } from "@/lib/api";
import { useCompany, useRebuildCompany, useUploadTwinCsv } from "@/lib/hooks";
import { checkSupplyChainCsv, profileFromSupplyChainCsv } from "@/lib/supplyChainCsv";

interface UploadSummary {
  created: number;
  edges_created: number;
  problems: string[];
  countries: string;
  products: string;
}

interface Props {
  open: boolean;
  onClose: () => void;
}

const EMPTY = {
  company_name: "",
  industry: "Semiconductors",
  countries: "",
  risk_tolerance: "Balanced",
  primary_products: "",
};

/**
 * "Update company data" — edit the profile and, optionally, upload an updated
 * supply-chain CSV (no email/password, since the account is unchanged). Fields
 * are prefilled with the company's current values. A new CSV replaces the
 * whole Digital Twin; without one the current supply chain map is kept. Either
 * way risks are reset and rebuilt from recent news.
 */
export function UpdateCompanyModal({ open, onClose }: Props) {
  const { data: company, isLoading } = useCompany(open);
  const rebuild = useRebuildCompany();
  const upload = useUploadTwinCsv();
  const [form, setForm] = useState(EMPTY);
  const [file, setFile] = useState<File | null>(null);
  const [saving, setSaving] = useState(false);
  const [summary, setSummary] = useState<UploadSummary | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Start each opening fresh: no leftover file, result or error.
  useEffect(() => {
    if (open) {
      setFile(null);
      setSummary(null);
      setError(null);
    }
  }, [open]);

  // Seed the form with the company's current profile whenever it loads / reopens.
  useEffect(() => {
    if (company) {
      setForm({
        company_name: company.name,
        industry: company.industry,
        countries: company.countries,
        risk_tolerance: company.risk_tolerance,
        primary_products: company.primary_products,
      });
    }
  }, [company, open]);

  if (!open) return null;

  const set = (k: keyof typeof form, v: string) => setForm((f) => ({ ...f, [k]: v }));

  async function save() {
    setError(null);
    if (file) {
      const problem = await checkSupplyChainCsv(file);
      if (problem) {
        setError(problem);
        return;
      }
    }
    setSaving(true);
    try {
      if (!file) {
        await rebuild.mutateAsync(form);
        onClose();
        return;
      }
      // Save the profile only; the upload then replaces the twin. If the file
      // is rejected, the current supply chain map is left as it was.
      await rebuild.mutateAsync({ ...form, has_csv: true });
      const res = await upload.mutateAsync(file);
      setSummary({
        created: res.created,
        edges_created: res.edges_created,
        problems: res.problems ?? [],
        countries: res.countries ?? "",
        products: res.primary_products ?? "",
      });
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Could not update your company data.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-6"
      style={{ background: "rgba(4,7,15,0.66)", backdropFilter: "blur(3px)" }}
      onClick={onClose}
    >
      <div
        className="max-h-[90vh] w-[560px] max-w-full overflow-y-auto rounded-panel border border-line bg-surface p-8"
        style={{ boxShadow: "0 24px 70px rgba(0,0,0,0.5), 0 0 60px rgba(91, 141, 239,0.06)" }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between">
          <div>
            <h2 className="text-[18px] font-extrabold text-text">Update company data</h2>
            <p className="mt-1 text-[13px] text-muted">
              Edit your profile, or upload an updated supply chain CSV.
            </p>
          </div>
          <button onClick={onClose} className="text-muted hover:text-text" aria-label="Close">
            ✕
          </button>
        </div>

        {summary ? (
          <>
            <div
              className="mt-6 rounded-control border p-4 text-[13px]"
              style={{
                borderColor: "rgba(52,211,153,0.3)",
                background: "rgba(52,211,153,0.07)",
                color: "#e7ecf5",
              }}
            >
              <div className="font-semibold">Supply chain updated</div>
              <div className="mt-1 text-muted">
                {summary.created} entries and {summary.edges_created} links imported. Risks are
                being rebuilt from recent news and will appear on the dashboard shortly.
              </div>
              {(summary.countries || summary.products) && (
                <div className="mt-2 text-muted">
                  Your profile now follows the file.
                  {summary.countries && <> Countries of operation: {summary.countries}.</>}
                  {summary.products && <> Primary products: {summary.products}.</>}
                </div>
              )}
            </div>
            {summary.problems.length > 0 && (
              <div className="mt-4 text-[12.5px] text-muted">
                <div className="mb-1 font-semibold text-text">
                  Some links couldn&apos;t be made. Fix these in the CSV and upload it again:
                </div>
                <ul className="list-disc space-y-0.5 pl-5">
                  {summary.problems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              </div>
            )}
            <button onClick={onClose} className="btn-primary mt-6 w-full py-3">
              Done
            </button>
          </>
        ) : isLoading || !company ? (
          <div className="flex h-40 items-center justify-center">
            <EarthLoader px={34} />
          </div>
        ) : (
          <>
            <div className="mt-6 grid grid-cols-2 gap-4">
              <Field label="Company Name">
                <input
                  className="panel-input"
                  value={form.company_name}
                  onChange={(e) => set("company_name", e.target.value)}
                />
              </Field>
              <Field label="Industry">
                <select
                  className="panel-input"
                  value={form.industry}
                  onChange={(e) => set("industry", e.target.value)}
                >
                  <option>Semiconductors</option>
                  <option>Manufacturing</option>
                  <option>Logistics</option>
                  <option>Consumer Electronics</option>
                </select>
              </Field>
              <Field label="Countries of Operation">
                <input
                  className="panel-input"
                  value={form.countries}
                  onChange={(e) => set("countries", e.target.value)}
                />
              </Field>
              <Field label="Risk Tolerance">
                <select
                  className="panel-input"
                  value={form.risk_tolerance}
                  onChange={(e) => set("risk_tolerance", e.target.value)}
                >
                  <option>Conservative</option>
                  <option>Balanced</option>
                  <option>Aggressive</option>
                </select>
              </Field>
            </div>

            <div className="mb-1.5 mt-[18px] text-xs font-semibold text-muted">
              Primary Products
            </div>
            <input
              className="panel-input"
              value={form.primary_products}
              onChange={(e) => set("primary_products", e.target.value)}
              placeholder="e.g. Processor X200, Sensor Array M4"
            />

            <div className="mb-1.5 mt-[18px] text-xs font-semibold text-muted">
              Supply Chain Data
            </div>
            <label className="dropzone block cursor-pointer rounded-panel border-[1.5px] border-dashed border-line-strong bg-inset p-4 text-center">
              <div className="text-[13px] font-semibold text-text">
                {file ? `Selected: ${file.name}` : "Upload an updated supply chain CSV"}
              </div>
              <div className="mt-1 text-xs text-muted">
                Leave empty to keep your current supply chain map.{" "}
                <a
                  href="/templates/supply-chain-template.csv"
                  download
                  className="text-accent underline underline-offset-2"
                  onClick={(e) => e.stopPropagation()}
                >
                  Download the template
                </a>
              </div>
              <input
                type="file"
                accept=".csv"
                className="hidden"
                onClick={(e) => (e.currentTarget.value = "")}
                onChange={(e) => {
                  const picked = e.target.files?.[0] ?? null;
                  setFile(picked);
                  setError(null);
                  // Show the countries and products the file describes right
                  // away; the upload saves them to the profile.
                  if (picked) {
                    profileFromSupplyChainCsv(picked)
                      .then(({ countries, products }) =>
                        setForm((f) => ({
                          ...f,
                          countries: countries || f.countries,
                          primary_products: products || f.primary_products,
                        })),
                      )
                      .catch(() => {});
                  }
                }}
              />
            </label>

            <div
              className="mt-5 rounded-control border p-3.5 text-[12.5px]"
              style={{
                borderColor: "rgba(251,191,36,0.25)",
                background: "rgba(251,191,36,0.06)",
                color: "#e7ecf5",
              }}
            >
              {file
                ? "Saving replaces your whole supply chain map with this file. "
                : "Saving keeps your current supply chain map. "}
              Existing risks and pending actions are reset and rebuilt from recent news.
            </div>

            {error && (
              <div className="mt-4 text-[13px] font-medium" style={{ color: "#f87171" }}>
                {error}
              </div>
            )}

            <div className="mt-6 flex gap-3">
              <button
                onClick={save}
                disabled={saving}
                className="btn-primary flex min-h-[46px] flex-1 items-center justify-center py-3 disabled:opacity-60"
              >
                {saving ? <EarthLoader px={24} /> : file ? "Save & upload supply chain" : "Save changes"}
              </button>
              <button
                onClick={onClose}
                disabled={saving}
                className="flex-1 rounded-control border py-3 text-sm font-semibold text-text"
                style={{ borderColor: "rgba(148,163,184,0.25)", background: "rgba(148,163,184,0.06)" }}
              >
                Cancel
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="mb-1.5 text-xs font-semibold text-muted">{label}</div>
      {children}
    </div>
  );
}
