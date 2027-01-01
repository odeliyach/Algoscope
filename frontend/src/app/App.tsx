import { useState, useCallback, useEffect, useMemo } from "react";
// AlgoScope dashboard — v2 (custom charts, no Recharts)
import { motion, AnimatePresence } from "motion/react";
import { Header } from "./components/Header";
import { Sidebar } from "./components/Sidebar";
import { OverviewTab } from "./components/OverviewTab";
import { CoOccurrenceGraph } from "./components/CoOccurrenceGraph";
import { TermComparisonTab } from "./components/TermComparisonTab";
import { ExportTab } from "./components/ExportTab";
import { SplashScreen } from "./components/SplashScreen";
import {
  apiFetchPosts,
  apiFetchAndAnalyze,
  apiFetchTotal,
  generateMockPosts,
  ALGOSPEAK_TERMS,
  Post,
} from "./components/mockData";

// WHY empty initial state instead of mock data:
// We fetch real posts from the backend in the useEffect below. Starting with
// an empty array avoids a flash of mock data before real data arrives.
const EMPTY_POSTS: Post[] = [];

// Matches the largest limit GET /posts accepts, so the Overview, Term
// Comparison and Export tabs all work on everything that is stored.
const MAX_POSTS = 10000;

// On a cold start the server is still loading the model and its first posts.
const SEED_POLL_MS = 5000;
const SEED_POLL_ATTEMPTS = 24; // two minutes

const AUTO_REFRESH_MS = 60_000;

const TABS = [
  { id: "overview",   label: "Overview" },
  { id: "graph",      label: "Co-occurrence Graph" },
  { id: "compare",    label: "Term Comparison" },
  { id: "export",     label: "Export" },
];

export default function App() {
  const [showSplash, setShowSplash] = useState(true);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [activeTab, setActiveTab] = useState("overview");

  // Sidebar state
  const [selectedTerms, setSelectedTerms] = useState(ALGOSPEAK_TERMS.slice(0, 4));
  const [threshold, setThreshold] = useState(0.70);
  const [sampling, setSampling] = useState(25);
  const [autoRefresh, setAutoRefresh] = useState(false);

  // Data
  const [allPosts, setAllPosts] = useState<Post[]>(EMPTY_POSTS);
  const [batchPosts, setBatchPosts] = useState<Post[]>(EMPTY_POSTS);
  const [fetching, setFetching] = useState(false);
  const [justFetched, setJustFetched] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  // WHY separate counter instead of allPosts.length:
  // allPosts is capped at MAX_POSTS. totalAnalyzed is the row count reported by
  // the database, so it stays correct past that cap.
  const [totalAnalyzed, setTotalAnalyzed] = useState(0);

  // Graph controls
  const [minCooccurrence, setMinCooccurrence] = useState(3);
  const [toxicOnly, setToxicOnly] = useState(false);

  // ── Load initial posts from backend on mount ────────────────────────────────
  // WHY useEffect + apiFetchPosts:
  // On mount we call GET /posts to populate the dashboard with whatever the
  // server already has (either seeded posts from cold start, or posts from
  // previous sessions). This replaces the old `generateMockPosts()` call.
  //
  // WHY poll while empty: after a restart the server needs a minute to load the
  // model and its first posts. Generated posts used to fill that gap, which
  // made invented numbers look like live data.
  //
  // WHY sample data only in development: it keeps the UI usable without FastAPI
  // running. `import.meta.env.DEV` is false in the production build.
  useEffect(() => {
    let cancelled = false;
    async function loadInitial() {
      for (let attempt = 0; attempt < SEED_POLL_ATTEMPTS && !cancelled; attempt++) {
        try {
          const { posts, total } = await apiFetchPosts(MAX_POSTS);
          if (cancelled) return;
          if (posts.length > 0) {
            // Keep what is there if the user already fetched while we waited.
            setAllPosts(prev => (prev.length ? prev : posts));
            setBatchPosts(prev => (prev.length ? prev : posts.slice(0, 25)));
            setTotalAnalyzed(total);
            return;
          }
        } catch {
          if (cancelled) return;
          if (import.meta.env.DEV) {
            const mock = generateMockPosts(ALGOSPEAK_TERMS.slice(0, 4), 30);
            setAllPosts(mock);
            setBatchPosts(mock.slice(0, 25));
            setTotalAnalyzed(mock.length);
            setFetchError("Backend not reachable, showing sample data");
          } else {
            setFetchError("Could not reach the server");
          }
          return;
        }
        await new Promise(resolve => setTimeout(resolve, SEED_POLL_MS));
      }
    }
    loadInitial();
    return () => { cancelled = true; };
  }, []);

  // ── Fetch & Analyze handler ─────────────────────────────────────────────────
  // WHY apiFetchAndAnalyze instead of generateMockPosts:
  // This calls POST /fetch-and-analyze which fetches real Bluesky posts,
  // runs batch DistilBERT inference, saves them to SQLite, and returns results.
  const handleFetch = useCallback(async () => {
    setFetching(true);
    setJustFetched(false);
    setFetchError(null);
    try {
      const { posts: newBatch, message } = await apiFetchAndAnalyze(
        selectedTerms.length ? selectedTerms : ALGOSPEAK_TERMS,
        sampling,
        threshold,
      );

      if (newBatch.length === 0) {
        setFetchError(message ?? "No posts fetched from Bluesky. Check credentials and try again.");
        setJustFetched(true);
        return;
      }

      setBatchPosts(newBatch);
      setAllPosts(prev => {
        // Real database ids, so a post fetched twice replaces its older copy.
        const idSet = new Set(newBatch.map(p => String(p.id)));
        const filtered = prev.filter(
          p => !idSet.has(String(p.id)) && !String(p.id).startsWith("mock-")
        );
        return [...newBatch, ...filtered].slice(0, MAX_POSTS);
      });
      // WHY fetch total from DB instead of computing locally:
      // Any local computation (trulyNew, c => c + n) suffers from stale
      // closures inside useCallback — allPosts captured at creation time is
      // never the latest value, so the counter stops accumulating after the
      // first fetch. The DB is the only source of truth for how many posts
      // have ever been analyzed. One extra GET /posts?limit=1 call (tiny)
      // gives us the exact real count with zero closure risk.
      const dbTotal = await apiFetchTotal();
      if (dbTotal >= 0) setTotalAnalyzed(dbTotal);
      setJustFetched(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Fetch failed";
      // WHY keep the current data: this used to mix generated posts into the
      // real ones, so invented scores ended up in the charts and the export.
      setFetchError(msg);
      setJustFetched(true);
    } finally {
      setFetching(false);
    }
  }, [selectedTerms, sampling, threshold]);

  // ── Auto-refresh ────────────────────────────────────────────────────────────
  // WHY setTimeout and not setInterval: the countdown restarts only after a
  // fetch finishes, so a slow fetch can never overlap with the next one.
  useEffect(() => {
    if (!autoRefresh || fetching) return;
    const timer = setTimeout(handleFetch, AUTO_REFRESH_MS);
    return () => clearTimeout(timer);
  }, [autoRefresh, fetching, handleFetch]);

  // ── Apply the threshold ─────────────────────────────────────────────────────
  // WHY derive labels here: the model only produces a score. Turning it into
  // toxic / non-toxic is a policy choice, so moving the slider relabels every
  // post at once without running the model again. Stored labels would mix
  // whatever thresholds were active when each post was fetched.
  const applyThreshold = useCallback(
    (list: Post[]): Post[] =>
      list.map(p => ({ ...p, label: p.score >= threshold ? "toxic" : "non-toxic" })),
    [threshold],
  );
  const labeledPosts = useMemo(() => applyThreshold(allPosts), [allPosts, applyThreshold]);
  const labeledBatch = useMemo(() => applyThreshold(batchPosts), [batchPosts, applyThreshold]);

  const comparisonTerms = useMemo(
    () => [...new Set([...ALGOSPEAK_TERMS, ...selectedTerms])],
    [selectedTerms],
  );

  // WHY useCallback: SplashScreen restarts its timers when onDone changes, and
  // an inline function is a new one on every render. Each data update while the
  // splash was showing started the animation again from the beginning.
  const hideSplash = useCallback(() => setShowSplash(false), []);

  return (
    <>
      {showSplash && <SplashScreen onDone={hideSplash} />}
      <div
        style={{
          width: "100vw",
          minHeight: "100vh",
          background: "#0a0d14",
          display: "flex",
          flexDirection: "column",
          overflowY: "auto",
          overflowX: "hidden",
          fontFamily: "system-ui, -apple-system, sans-serif",
          color: "#e8eaf0",
        }}
      >
        {/* Header */}
        <Header onToggleSidebar={() => setSidebarOpen(v => !v)} sidebarOpen={sidebarOpen} />

        {/* Body */}
        <div style={{ flex: 1, display: "flex", overflow: "visible", minHeight: 0 }}>
          {/* Sidebar */}
          <Sidebar
            open={sidebarOpen}
            selectedTerms={selectedTerms}
            setSelectedTerms={setSelectedTerms}
            threshold={threshold}
            setThreshold={setThreshold}
            sampling={sampling}
            setSampling={setSampling}
            autoRefresh={autoRefresh}
            setAutoRefresh={setAutoRefresh}
            onFetch={handleFetch}
            posts={labeledPosts}
            fetching={fetching}
          />

          {/* Main content */}
          <div style={{ flex: 1, display: "flex", flexDirection: "column", overflow: "visible", minHeight: 0 }}>
            {/* Tabs nav */}
            <div
              style={{
                display: "flex",
                borderBottom: "1px solid #1e2540",
                background: "#0a0d14",
                paddingInline: "1.4rem",
                gap: "0.25rem",
                flexShrink: 0,
              }}
            >
              {TABS.map(tab => {
                const active = tab.id === activeTab;
                return (
                  <button
                    key={tab.id}
                    onClick={() => setActiveTab(tab.id)}
                    style={{
                      background: "transparent",
                      border: "none",
                      borderBottom: active ? "2px solid #ff6b3d" : "2px solid transparent",
                      color: active ? "#ff6b3d" : "#5a6080",
                      fontSize: "0.82rem",
                      padding: "0.65rem 0.9rem",
                      cursor: "pointer",
                      fontWeight: active ? 600 : 400,
                      transition: "color 0.2s, border-color 0.2s",
                      whiteSpace: "nowrap",
                    }}
                    onMouseEnter={e => {
                      if (!active) (e.currentTarget as HTMLButtonElement).style.color = "#9aa0c0";
                    }}
                    onMouseLeave={e => {
                      if (!active) (e.currentTarget as HTMLButtonElement).style.color = "#5a6080";
                    }}
                  >
                    {tab.label}
                  </button>
                );
              })}

              {/* Status toast — shows fetch success or error */}
              <AnimatePresence>
                {justFetched && !fetchError && (
                  <motion.div
                    initial={{ opacity: 0, x: 20 }}
                    animate={{ opacity: 1, x: 0 }}
                    exit={{ opacity: 0, x: 20 }}
                    transition={{ duration: 0.3 }}
                    style={{
                      marginLeft: "auto",
                      alignSelf: "center",
                      fontSize: "0.72rem",
                      padding: "4px 10px",
                      borderRadius: 999,
                      background: "rgba(46,204,113,0.1)",
                      border: "1px solid rgba(46,204,113,0.25)",
                      color: "#2ecc71",
                    }}
                  >
                    ✓ Done! Analyzed {batchPosts.length} posts
                  </motion.div>
                )}
                {fetchError && (
                  <motion.div
                    initial={{ opacity: 0, x: 20 }}
                    animate={{ opacity: 1, x: 0 }}
                    exit={{ opacity: 0, x: 20 }}
                    transition={{ duration: 0.3 }}
                    style={{
                      marginLeft: "auto",
                      alignSelf: "center",
                      fontSize: "0.72rem",
                      padding: "4px 10px",
                      borderRadius: 999,
                      background: "rgba(255,75,75,0.1)",
                      border: "1px solid rgba(255,75,75,0.25)",
                      color: "#ff6b3d",
                    }}
                  >
                    ⚠ {fetchError}
                  </motion.div>
                )}
              </AnimatePresence>
            </div>

            {/* Tab content */}
            <div style={{ flex: 1, overflow: "visible", minHeight: 0 }}>
              <AnimatePresence mode="wait">
                <motion.div
                  key={activeTab}
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -8 }}
                  transition={{ duration: 0.25 }}
                  style={{ minHeight: "100%" }}
                >
                  {activeTab === "overview" && (
                    <OverviewTab
                      posts={labeledPosts}
                      batchPosts={labeledBatch}
                      selectedTerms={selectedTerms}
                      justFetched={justFetched}
                      totalAnalyzed={totalAnalyzed}
                    />
                  )}
                  {activeTab === "graph" && (
                    <CoOccurrenceGraph
                      minCooccurrence={minCooccurrence}
                      setMinCooccurrence={setMinCooccurrence}
                      toxicOnly={toxicOnly}
                      setToxicOnly={setToxicOnly}
                      threshold={threshold}
                    />
                  )}
                  {activeTab === "compare" && (
                    <TermComparisonTab posts={labeledPosts} terms={comparisonTerms} />
                  )}
                  {activeTab === "export" && (
                    <ExportTab posts={labeledPosts} />
                  )}
                </motion.div>
              </AnimatePresence>
            </div>
          </div>
        </div>

        <style>{`
          * { box-sizing: border-box; }
          ::-webkit-scrollbar { width: 5px; height: 5px; }
          ::-webkit-scrollbar-track { background: #0d1120; }
          ::-webkit-scrollbar-thumb { background: #1e2540; border-radius: 3px; }
          ::-webkit-scrollbar-thumb:hover { background: #2e3560; }
          input[type=range] { appearance: none; height: 4px; border-radius: 2px; background: #1e2540; outline: none; }
          input[type=range]::-webkit-slider-thumb {
            appearance: none; width: 14px; height: 14px; border-radius: 50%;
            background: #ff4b4b; cursor: pointer; border: 2px solid #0a0d14;
          }
          select option { background: #141826; color: #e8eaf0; }
        `}</style>
      </div>
    </>
  );
}
