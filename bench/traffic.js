// Steady production-like traffic against the patients service while a migration runs.
// 70% reads, 20% updates (the writes a migration lock blocks), 10% inserts. Open model: requests
// keep arriving on schedule whether or not the database is stalled, as real users would.
//
//   k6 run -e RATE=300 -e DURATION=90s -e PATIENTS=1000000 bench/traffic.js
import http from "k6/http";
import { check } from "k6";

const BASE = __ENV.BASE_URL || "http://localhost:8091";
const PATIENTS = parseInt(__ENV.PATIENTS || "1000000");
const OUT = __ENV.OUT || "experiments/results/raw/k6-summary.json";

export const options = {
  scenarios: {
    traffic: {
      executor: "constant-arrival-rate",
      rate: parseInt(__ENV.RATE || "300"),
      timeUnit: "1s",
      duration: __ENV.DURATION || "90s",
      // Pre-allocated: k6 drops requests while it spins up VUs mid-test, which would blur results.
      preAllocatedVUs: 600,
      maxVUs: 600,
    },
  },
  // A request slower than this counts as failed: to a user, a 10 s page load is an outage.
  httpTimeout: "10s",
  summaryTrendStats: ["avg", "med", "p(95)", "p(99)", "max"],
};

const json = { headers: { "Content-Type": "application/json" }, timeout: "10s" };
const randomId = () => 1 + Math.floor(Math.random() * PATIENTS);
const phone = () => `98${String(Math.floor(Math.random() * 1e8)).padStart(8, "0")}`;

export default function () {
  const r = Math.random();
  let res;
  if (r < 0.7) {
    res = http.get(`${BASE}/patients/${randomId()}`, { tags: { name: "read" }, timeout: "10s" });
  } else if (r < 0.9) {
    res = http.patch(`${BASE}/patients/${randomId()}`, JSON.stringify({ phone: phone() }), { ...json, tags: { name: "update" } });
  } else {
    const n = `${__VU}-${__ITER}-${Date.now()}`;
    res = http.post(`${BASE}/patients`, JSON.stringify({ mrn: `K${n}`, full_name: "Load Test", phone: phone(), email: `k${n}@example.com` }), { ...json, tags: { name: "insert" } });
  }
  check(res, { ok: (x) => x.status >= 200 && x.status < 300 });
}

export function handleSummary(data) {
  return { [OUT]: JSON.stringify(data) };
}
