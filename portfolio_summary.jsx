import { useState, useMemo } from "react";

const PORTFOLIO = [
  { cat: "Public Equities", name: "Equinox Gold Corp.", type: "public_equity", ctx: "DRAFT", kp: 4, st: 5, kpOk: true, note: "Mid-tier gold producer, Greenstone + Valentine ramp-up" },
  { cat: "Public Equities", name: "IAMGOLD Corp.", type: "public_equity", ctx: "DRAFT", kp: 3, st: 4, kpOk: true, note: "Côté Gold ramp-up catalyst" },
  { cat: "Public Equities", name: "VanEck Gold Miners ETF", type: "fund", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "Broad gold miner exposure (GDX)" },
  { cat: "Public Equities", name: "Celcuity Inc.", type: "public_equity", ctx: "READY", kp: 4, st: 8, kpOk: true, note: "PDUFA July 17, 2026 — binary FDA event" },
  { cat: "Public Equities", name: "JPMorgan Equity Premium Income ETF", type: "fund", ctx: "DRAFT", kp: 2, st: 4, kpOk: true, note: "Covered call income ETF (JEPI)" },
  { cat: "Public Equities", name: "KraneShares CSI China Internet ETF", type: "fund", ctx: "DRAFT", kp: 1, st: 5, kpOk: true, note: "China tech re-rating thesis (KWEB)" },
  { cat: "Public Equities", name: "Take-Two Interactive Software", type: "public_equity", ctx: "DRAFT", kp: 3, st: 6, kpOk: true, note: "GTA VI launch catalyst" },
  { cat: "Public Equities", name: "Toyota Motor Corp.", type: "public_equity", ctx: "DRAFT", kp: 4, st: 7, kpOk: true, note: "CEO transition Apr 1, 2026; hybrid strategy" },
  { cat: "Public Equities", name: "Voyager Technologies, Inc.", type: "public_equity", ctx: "DRAFT", kp: 5, st: 7, kpOk: true, note: "Defense/space; dilution monitoring" },
  { cat: "Evergreen Funds", name: "Contrarian Emerging Markets LP", type: "fund", ctx: "DRAFT", kp: 3, st: 4, kpOk: true, note: "EM distressed credit (Contrarian Capital)" },
  { cat: "Evergreen Funds", name: "Fourthstone QP Opportunity Fund LP", type: "fund", ctx: "DRAFT", kp: 3, st: 5, kpOk: true, note: "L/S bank equities specialist" },
  { cat: "Evergreen Funds", name: "Janus Henderson Biotech Innovation Fund", type: "fund", ctx: "DRAFT", kp: 4, st: 4, kpOk: true, note: "Biotech L/S; Acker/Lyons/Mohedas team" },
  { cat: "Evergreen Funds", name: "Marcho Partners Feeder Fund", type: "fund", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "Ex-US/China tech (Carl Anderson)" },
  { cat: "Evergreen Funds", name: "NT Asian Discovery (US) Fund", type: "fund", ctx: "DRAFT", kp: 2, st: 4, kpOk: true, note: "Asian small-cap discovery (Ng/Thompson)" },
  { cat: "Evergreen Funds", name: "Quantedge Global Fund (US)", type: "fund", ctx: "DRAFT", kp: 4, st: 4, kpOk: true, note: "Systematic quant macro; ~25% vol target" },
  { cat: "Evergreen Funds", name: "Verdad Deephaven Fund, L.P.", type: "fund", ctx: "DRAFT", kp: 4, st: 5, kpOk: true, note: "Multi-strat L/S (Dan Rasmussen)" },
  { cat: "Direct Investments", name: "Brisas Holdings LLC", type: "private_equity", ctx: "DRAFT", kp: 2, st: 5, kpOk: true, note: "Padel lifestyle brand (Hamptons + NYC)" },
  { cat: "Direct Investments", name: "Coniglio Palm Beach", type: "private_equity", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "Luxury resort fashion (Christina Coniglio)" },
  { cat: "Direct Investments", name: "Fleur du Mal", type: "private_equity", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "Luxury lingerie/RTW" },
  { cat: "Direct Investments", name: "PureXtracts", type: "private_equity", ctx: "DRAFT", kp: 1, st: 6, kpOk: true, note: "CA cannabis extraction (Adam Yader)" },
  { cat: "Direct Investments", name: "Clear Street", type: "private_equity", ctx: "DRAFT", kp: 1, st: 5, kpOk: true, note: "Capital markets clearing fintech" },
  { cat: "Direct Investments", name: "Commonwealth Fusion Systems", type: "private_equity", ctx: "DRAFT", kp: 1, st: 6, kpOk: true, note: "Fusion energy (MIT spinout, SPARC)" },
  { cat: "Direct Investments", name: "Connected / Alien Labs", type: "private_equity", ctx: "DRAFT", kp: 2, st: 5, kpOk: true, note: "Premium CA cannabis brands" },
  { cat: "Direct Investments", name: "Cylinder Health, Inc.", type: "private_equity", ctx: "DRAFT", kp: 1, st: 4, kpOk: false, note: "B2B2C digital MSK health" },
  { cat: "Direct Investments", name: "Electramet", type: "private_equity", ctx: "DRAFT", kp: 1, st: 4, kpOk: false, note: "Electrochemical metals recovery" },
  { cat: "Direct Investments", name: "FullStory", type: "private_equity", ctx: "DRAFT", kp: 1, st: 5, kpOk: true, note: "Digital experience analytics (DXI)" },
  { cat: "Direct Investments", name: "Halloween Video Game (Gun Media)", type: "other", ctx: "DRAFT", kp: 4, st: 6, kpOk: true, note: "Revenue royalty — launches Sep 8, 2026" },
  { cat: "Direct Investments", name: "Magic Spoon", type: "private_equity", ctx: "DRAFT", kp: 2, st: 5, kpOk: true, note: "High-protein cereal DTC/retail brand" },
  { cat: "Direct Investments", name: "Spotter", type: "private_equity", ctx: "DRAFT", kp: 2, st: 6, kpOk: true, note: "YouTube creator economy platform ($1.7B)" },
  { cat: "Direct Investments", name: "Kalderos", type: "private_equity", ctx: "DRAFT", kp: 3, st: 5, kpOk: true, note: "Drug discount management SaaS (340B)" },
  { cat: "Direct Investments", name: "Lila Sciences", type: "private_equity", ctx: "DRAFT", kp: 1, st: 3, kpOk: false, note: "Series A — details needed" },
  { cat: "Direct Investments", name: "Parasight System, Inc.", type: "private_equity", ctx: "DRAFT", kp: 1, st: 3, kpOk: false, note: "Convertible notes past maturity" },
  { cat: "Direct Investments", name: "Proven Software", type: "private_equity", ctx: "NEEDS INPUT", kp: 1, st: 1, kpOk: false, note: "⚠ Unidentified — needs full details" },
  { cat: "Direct Investments", name: "Raydiant", type: "private_equity", ctx: "DRAFT", kp: 2, st: 5, kpOk: true, note: "In-location Experience OS / digital signage" },
  { cat: "Direct Investments", name: "SpaceX", type: "private_equity", ctx: "DRAFT", kp: 2, st: 6, kpOk: true, note: "Launch + Starlink + Starship" },
  { cat: "Direct Investments", name: "Thought Machine", type: "private_equity", ctx: "DRAFT", kp: 2, st: 6, kpOk: true, note: "Cloud-native core banking ($2.7B)" },
  { cat: "Direct Investments", name: "VulcanForms", type: "private_equity", ctx: "DRAFT", kp: 2, st: 5, kpOk: true, note: "Additive manufacturing (MIT spinout)" },
  { cat: "Drawdown Funds", name: "Backed Encore 1 LP", type: "fund", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "European seed VC (Backed VC)" },
  { cat: "Drawdown Funds", name: "Backed 2 LP", type: "fund", ctx: "DRAFT", kp: 1, st: 3, kpOk: true, note: "European seed VC Fund II" },
  { cat: "Drawdown Funds", name: "BC Wood Real Estate Fund III", type: "fund", ctx: "DRAFT", kp: 1, st: 4, kpOk: true, note: "Lexington KY value-add retail RE" },
  { cat: "Drawdown Funds", name: "Big League Advance Fund IV LP", type: "fund", ctx: "DRAFT", kp: 1, st: 6, kpOk: true, note: "Athlete career investment fund" },
  { cat: "Drawdown Funds", name: "Braemont Partners I LP", type: "fund", ctx: "NEEDS INPUT", kp: 1, st: 1, kpOk: false, note: "⚠ Unidentified GP — needs details" },
  { cat: "Drawdown Funds", name: "HighPost Capital Fund I", type: "fund", ctx: "DRAFT", kp: 2, st: 4, kpOk: true, note: "Consumer PE (Moross + Mark Bezos)" },
  { cat: "Drawdown Funds", name: "Incline Energy Partners III LP", type: "fund", ctx: "DRAFT", kp: 1, st: 3, kpOk: false, note: "Energy PE — listed 2x, confirm" },
  { cat: "Drawdown Funds", name: "Presidio View Capital", type: "fund", ctx: "DRAFT", kp: 1, st: 1, kpOk: false, note: "⚠ Needs GP confirmation" },
  { cat: "Drawdown Funds", name: "Presidio View Capital Fund II", type: "fund", ctx: "DRAFT", kp: 1, st: 1, kpOk: false, note: "⚠ Needs GP confirmation" },
  { cat: "Drawdown Funds", name: "Red Dot Capital Partners Fund III", type: "fund", ctx: "DRAFT", kp: 1, st: 3, kpOk: false, note: "Likely Israel-linked VC — confirm" },
  { cat: "Drawdown Funds", name: "Silverhawk Incline Energy", type: "fund", ctx: "DRAFT", kp: 1, st: 2, kpOk: false, note: "Energy — possibly Incline co-invest" },
  { cat: "Drawdown Funds", name: "Silverhawk Incline Energy II", type: "fund", ctx: "DRAFT", kp: 1, st: 1, kpOk: false, note: "Energy Fund II vintage" },
  { cat: "Drawdown Funds", name: "Waverley", type: "fund", ctx: "NEEDS INPUT", kp: 1, st: 1, kpOk: false, note: "⚠ Unidentified — needs full details" },
  { cat: "Drawdown Funds", name: "Joule Ventures Fund V", type: "fund", ctx: "DRAFT", kp: 1, st: 2, kpOk: false, note: "VC Fund V — needs GP details" },
  { cat: "Special Situations", name: "Cogito / Verint / Thoma Bravo", type: "other", ctx: "READY", kp: 3, st: 6, kpOk: true, note: "Sr. liq pref — contingent consideration Oct 2026" },
  { cat: "Special Situations", name: "Bourbon Barrels (Wilderness Trail)", type: "real_asset", ctx: "DRAFT", kp: 3, st: 8, kpOk: true, note: "Physical barrels; Campari/Wild Turkey acquirer" },
  { cat: "Special Situations", name: "Mercato Partners (Co-Investor)", type: "other", ctx: "READY", kp: 1, st: 4, kpOk: true, note: "Co-investor in Kalderos + Cylinder Health" },
  { cat: "Special Situations", name: "Dauntless Ventures (Lila SPV)", type: "other", ctx: "READY", kp: 1, st: 2, kpOk: false, note: "SPV sponsor for Lila Sciences" },
  { cat: "Special Situations", name: "Partners Capital (Mandate)", type: "other", ctx: "READY", kp: 1, st: 4, kpOk: true, note: "OCIO — firm news only, not holdings" },
  { cat: "Special Situations", name: "Kentucky Truffle Farm", type: "real_asset", ctx: "READY", kp: 0, st: 8, kpOk: true, note: "Black summer truffles — ag macro monitoring" },
];

const CATEGORIES = [...new Set(PORTFOLIO.map(h => h.cat))];

const TYPE_LABELS = {
  public_equity: "Public Equity",
  fund: "Fund",
  private_equity: "Private Equity",
  other: "Other/Special",
  real_asset: "Real Asset"
};

const STATUS_CONFIG = {
  READY: { label: "Ready", color: "#16a34a", bg: "#dcfce7" },
  DRAFT: { label: "Draft", color: "#ca8a04", bg: "#fef9c3" },
  "NEEDS INPUT": { label: "Needs Input", color: "#dc2626", bg: "#fee2e2" }
};

export default function PortfolioSummary() {
  const [filter, setFilter] = useState("ALL");
  const [statusFilter, setStatusFilter] = useState("ALL");
  const [search, setSearch] = useState("");

  const filtered = useMemo(() => {
    return PORTFOLIO.filter(h => {
      if (filter !== "ALL" && h.cat !== filter) return false;
      if (statusFilter !== "ALL" && h.ctx !== statusFilter) return false;
      if (search && !h.name.toLowerCase().includes(search.toLowerCase()) && !h.note.toLowerCase().includes(search.toLowerCase())) return false;
      return true;
    });
  }, [filter, statusFilter, search]);

  const stats = useMemo(() => {
    const total = PORTFOLIO.length;
    const ready = PORTFOLIO.filter(h => h.ctx === "READY").length;
    const draft = PORTFOLIO.filter(h => h.ctx === "DRAFT").length;
    const needsInput = PORTFOLIO.filter(h => h.ctx === "NEEDS INPUT").length;
    const kpMissing = PORTFOLIO.filter(h => !h.kpOk).length;
    const totalKP = PORTFOLIO.reduce((s, h) => s + h.kp, 0);
    const totalST = PORTFOLIO.reduce((s, h) => s + h.st, 0);
    return { total, ready, draft, needsInput, kpMissing, totalKP, totalST };
  }, []);

  return (
    <div style={{ fontFamily: "'IBM Plex Sans', 'Segoe UI', sans-serif", background: "transparent", minHeight: "100vh", padding: "24px 16px", color: "#1a1a2e" }}>
      <div style={{ maxWidth: 960, margin: "0 auto" }}>
        <div style={{ marginBottom: 32 }}>
          <h1 style={{ fontSize: 22, fontWeight: 700, margin: 0, letterSpacing: "-0.5px" }}>
            Muir Station Capital — Weekly Memo System
          </h1>
          <p style={{ fontSize: 13, color: "#666", margin: "4px 0 0" }}>
            Portfolio Holdings Schema Status · {stats.total} Holdings · {stats.totalKP} Key Persons · {stats.totalST} Search Terms
          </p>
        </div>

        {/* Stats Row */}
        <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 12, marginBottom: 24 }}>
          {[
            { label: "Ready to Build", value: stats.ready, color: "#16a34a", bg: "#f0fdf4" },
            { label: "Draft Context", value: stats.draft, color: "#ca8a04", bg: "#fefce8" },
            { label: "Needs Your Input", value: stats.needsInput, color: "#dc2626", bg: "#fef2f2" },
            { label: "Missing Key Persons", value: stats.kpMissing, color: "#7c3aed", bg: "#f5f3ff" },
          ].map((s, i) => (
            <div key={i} style={{ background: s.bg, borderRadius: 8, padding: "14px 16px", border: `1px solid ${s.color}22` }}>
              <div style={{ fontSize: 28, fontWeight: 700, color: s.color }}>{s.value}</div>
              <div style={{ fontSize: 11, color: s.color, fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.5px" }}>{s.label}</div>
            </div>
          ))}
        </div>

        {/* Filters */}
        <div style={{ display: "flex", gap: 8, marginBottom: 16, flexWrap: "wrap", alignItems: "center" }}>
          <input
            type="text"
            placeholder="Search holdings..."
            value={search}
            onChange={e => setSearch(e.target.value)}
            style={{ padding: "7px 12px", borderRadius: 6, border: "1px solid #ddd", fontSize: 13, width: 200, outline: "none" }}
          />
          <select value={filter} onChange={e => setFilter(e.target.value)} style={{ padding: "7px 10px", borderRadius: 6, border: "1px solid #ddd", fontSize: 13, background: "#fff" }}>
            <option value="ALL">All Categories</option>
            {CATEGORIES.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
          <select value={statusFilter} onChange={e => setStatusFilter(e.target.value)} style={{ padding: "7px 10px", borderRadius: 6, border: "1px solid #ddd", fontSize: 13, background: "#fff" }}>
            <option value="ALL">All Statuses</option>
            <option value="READY">Ready</option>
            <option value="DRAFT">Draft</option>
            <option value="NEEDS INPUT">Needs Input</option>
          </select>
          <span style={{ fontSize: 12, color: "#999", marginLeft: 8 }}>{filtered.length} shown</span>
        </div>

        {/* Table */}
        <div style={{ borderRadius: 8, border: "1px solid #e5e7eb", overflow: "hidden" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
            <thead>
              <tr style={{ background: "#1a1a2e", color: "#fff" }}>
                <th style={{ padding: "10px 12px", textAlign: "left", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>Holding</th>
                <th style={{ padding: "10px 12px", textAlign: "left", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>Category</th>
                <th style={{ padding: "10px 8px", textAlign: "center", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>Context</th>
                <th style={{ padding: "10px 8px", textAlign: "center", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>KP</th>
                <th style={{ padding: "10px 8px", textAlign: "center", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>ST</th>
                <th style={{ padding: "10px 12px", textAlign: "left", fontWeight: 600, fontSize: 11, textTransform: "uppercase", letterSpacing: "0.5px" }}>Notes</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((h, i) => {
                const sc = STATUS_CONFIG[h.ctx];
                return (
                  <tr key={i} style={{ background: i % 2 === 0 ? "#fff" : "#f9fafb", borderBottom: "1px solid #f0f0f0" }}>
                    <td style={{ padding: "8px 12px", fontWeight: 600 }}>
                      {h.name}
                      {!h.kpOk && <span style={{ color: "#7c3aed", fontSize: 10, marginLeft: 6 }}>● KP</span>}
                    </td>
                    <td style={{ padding: "8px 12px", color: "#666", fontSize: 12 }}>{h.cat}</td>
                    <td style={{ padding: "8px 8px", textAlign: "center" }}>
                      <span style={{ background: sc.bg, color: sc.color, padding: "2px 8px", borderRadius: 4, fontSize: 11, fontWeight: 600 }}>{sc.label}</span>
                    </td>
                    <td style={{ padding: "8px 8px", textAlign: "center", color: "#666" }}>{h.kp}</td>
                    <td style={{ padding: "8px 8px", textAlign: "center", color: "#666" }}>{h.st}</td>
                    <td style={{ padding: "8px 12px", color: "#888", fontSize: 12 }}>{h.note}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <div style={{ marginTop: 20, padding: 16, background: "#f8fafc", borderRadius: 8, border: "1px solid #e2e8f0" }}>
          <div style={{ fontSize: 12, fontWeight: 700, marginBottom: 8, color: "#1a1a2e", textTransform: "uppercase", letterSpacing: "0.5px" }}>Legend</div>
          <div style={{ display: "flex", gap: 24, fontSize: 12, color: "#555", flexWrap: "wrap" }}>
            <span><strong>KP</strong> = Key Persons monitored</span>
            <span><strong>ST</strong> = Search Terms configured</span>
            <span style={{ color: "#16a34a" }}>● Ready</span>
            <span style={{ color: "#ca8a04" }}>● Draft — context written, needs your refinement</span>
            <span style={{ color: "#dc2626" }}>● Needs Input — can't proceed without your data</span>
            <span style={{ color: "#7c3aed" }}>● KP — key persons need to be identified</span>
          </div>
        </div>
      </div>
    </div>
  );
}
