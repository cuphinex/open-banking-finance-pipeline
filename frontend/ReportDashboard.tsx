// Minimal React view of pipeline/build_report.py output (report.json).
// Framework-agnostic: pass the parsed JSON as the "report" prop. No data is bundled.
import React from "react";

type Report = {
  accounts: { uid: string; bank: string; name: string; balance_cents: number }[];
  months: Record<string, { income: number; spending: number; by_category: Record<string, number> }>;
  recurring: { merchant: string; category: string; monthly_cents: number; months: number }[];
  anomalies: { date: string; description: string; amount_cents: number; category_median_cents: number }[];
  checks: { check: string; ok: boolean; detail: string }[];
};

const eur = (c: number) =>
  (c / 100).toLocaleString("en-IE", { style: "currency", currency: "EUR" });

export function ReportDashboard({ report }: { report: Report }) {
  const months = Object.entries(report.months);
  const max = Math.max(1, ...months.map(([, m]) => Math.max(m.income, m.spending)));
  const failed = report.checks.filter((c) => !c.ok);
  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 880, margin: "0 auto", padding: 24 }}>
      <h1>Finance overview</h1>
      <p style={{ color: failed.length ? "crimson" : "seagreen" }}>
        {failed.length ? failed.length + " validation check(s) failed" : "All " + report.checks.length + " validation checks passed"}
      </p>
      <section style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
        {report.accounts.map((a) => (
          <div key={a.uid} style={{ border: "1px solid #ddd", borderRadius: 8, padding: 12, minWidth: 180 }}>
            <small>{a.bank}</small>
            <div>{a.name}</div>
            <strong>{eur(a.balance_cents)}</strong>
          </div>
        ))}
      </section>
      <h2>Income vs spending</h2>
      {months.map(([m, v]) => (
        <div key={m} style={{ marginBottom: 8 }}>
          <div>{m}</div>
          <div style={{ background: "seagreen", height: 8, width: (100 * v.income) / max + "%" }} title={eur(v.income)} />
          <div style={{ background: "indianred", height: 8, width: (100 * v.spending) / max + "%" }} title={eur(v.spending)} />
        </div>
      ))}
      <h2>Recurring charges</h2>
      <ul>
        {report.recurring.map((r) => (
          <li key={r.merchant}>{r.merchant} ({r.category}): {eur(r.monthly_cents)}/month</li>
        ))}
      </ul>
      <h2>Anomalies</h2>
      <ul>
        {report.anomalies.map((a) => (
          <li key={a.date + a.description}>
            {a.date} {a.description}: {eur(a.amount_cents)} (median {eur(a.category_median_cents)})
          </li>
        ))}
      </ul>
    </main>
  );
}
