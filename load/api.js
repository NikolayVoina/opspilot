// Load test of the OpsPilot API with k6: k6 run load/api.js
// The model is replaced by a fixed answer (load/litellm.yaml): /ask calls it twice, 0.5 seconds
// each. So this measures our own code: FastAPI, the API key check and its limit in Redis, the
// embedding of the question, Weaviate, the database.
//
// Requests arrive at a fixed rate whether or not earlier ones have finished ("open model").
// That is how real users behave, and it shows a queue building up instead of hiding it.
import http from 'k6/http';
import { check } from 'k6';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const ASK_RATE = Number(__ENV.ASK_RATE || 5);       // questions per second at the peak
const READ_RATE = Number(__ENV.READ_RATE || 20);    // reads per second
const MODEL_SECONDS = 1;                            // two calls of mock_delay in load/litellm.yaml
// The client's key, as a real client sends it. Empty when the api runs with OPSPILOT_AUTH=off.
const AUTH = __ENV.API_KEY ? { Authorization: `Bearer ${__ENV.API_KEY}` } : {};

const QUESTIONS = [
  'Pod is in CrashLoopBackOff, what do I check first?',
  'A pod was OOMKilled, what now?',
  'The node disk is full, how do I free space?',
  'ImagePullBackOff on a new deployment, what do I check?',
  'The certificate expires tomorrow, what is the procedure?',
  'Requests to the service time out, where do I start?',
  'How do I roll back a bad deployment?',
  'The database has too many connections, what do I do?',
];

export const options = {
  scenarios: {
    // 1 minute at a normal rate, then 30 seconds twice as fast, then back.
    ask: {
      executor: 'ramping-arrival-rate',
      exec: 'ask',
      startRate: Math.ceil(ASK_RATE / 2),
      timeUnit: '1s',
      // The peak rate times a 2-second answer, twice over: no VU is started in the middle of a run.
      preAllocatedVUs: ASK_RATE * 4,
      maxVUs: ASK_RATE * 12,
      stages: [
        { duration: '1m', target: Math.ceil(ASK_RATE / 2) },
        { duration: '10s', target: ASK_RATE },
        { duration: '30s', target: ASK_RATE },
        { duration: '10s', target: Math.ceil(ASK_RATE / 2) },
      ],
    },
    reads: {
      executor: 'constant-arrival-rate',
      exec: 'reads',
      rate: READ_RATE,
      timeUnit: '1s',
      duration: '1m50s',
      // Enough VUs ready for a 2-second pause of the runner. k6 starts a missing VU only after an
      // iteration was due, and drops that iteration; a shared runner pauses now and then.
      preAllocatedVUs: READ_RATE * 2,
      maxVUs: READ_RATE * 4,
    },
  },
  // The run fails, and CI goes red, when any of these does not hold.
  thresholds: {
    http_req_failed: ['rate<0.01'],
    checks: ['rate>0.99'],
    // Our own share of an answer: everything above the model's 1 second.
    'http_req_duration{endpoint:ask}': [`p(95)<${MODEL_SECONDS * 1000 + 1000}`],
    'http_req_duration{endpoint:incidents}': ['p(95)<300'],
    'http_req_duration{endpoint:incident}': ['p(95)<300'],
    'http_req_duration{endpoint:health}': ['p(95)<100'],
    'http_req_duration{endpoint:agent_card}': ['p(95)<100'],
    dropped_iterations: ['count<10'],
  },
  summaryTrendStats: ['med', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  const page = http.get(`${BASE}/v1/incidents?limit=20`, { headers: AUTH }).json();
  return { ids: page.incidents.map((i) => i.incident_id) };
}

export function ask() {
  const question = QUESTIONS[Math.floor(Math.random() * QUESTIONS.length)];
  const response = http.post(`${BASE}/v1/ask`, JSON.stringify({ question }), {
    headers: { 'Content-Type': 'application/json', ...AUTH },
    tags: { endpoint: 'ask' },
    timeout: '30s',
  });
  check(response, {
    'ask: status 200': (r) => r.status === 200,
    'ask: has an answer': (r) => r.status === 200 && r.json('answer').length > 0,
  });
}

export function reads(data) {
  const health = http.get(`${BASE}/livez`, { tags: { endpoint: 'health' } });
  check(health, { 'livez: status 200': (r) => r.status === 200 });

  // Discovery by other agents (A2A): public, and asked for before every piece of work.
  const card = http.get(`${BASE}/.well-known/agent-card.json`, { tags: { endpoint: 'agent_card' } });
  check(card, { 'agent card: status 200': (r) => r.status === 200 });

  const page = http.get(`${BASE}/v1/incidents?limit=20`, { headers: AUTH, tags: { endpoint: 'incidents' } });
  check(page, { 'incidents: status 200': (r) => r.status === 200 });

  if (data.ids.length > 0) {
    const id = data.ids[Math.floor(Math.random() * data.ids.length)];
    const one = http.get(`${BASE}/v1/incident/${id}`, { headers: AUTH, tags: { endpoint: 'incident' } });
    check(one, { 'incident: status 200': (r) => r.status === 200 });
  }
}

const ms = (value) => (value === undefined ? '-' : `${Math.round(value)} ms`);

// A short table for the run page on GitHub, and the full numbers as a file.
export function handleSummary(data) {
  const metric = (name) => (data.metrics[name] || { values: {}, thresholds: {} });
  const lines = ['## Load test', '', '| Endpoint | median | p95 | p99 | max |', '| --- | --- | --- | --- | --- |'];
  for (const endpoint of ['ask', 'incidents', 'incident', 'health', 'agent_card']) {
    const v = metric(`http_req_duration{endpoint:${endpoint}}`).values;
    lines.push(`| ${endpoint} | ${ms(v.med)} | ${ms(v['p(95)'])} | ${ms(v['p(99)'])} | ${ms(v.max)} |`);
  }
  const requests = metric('http_reqs').values;
  const failed = metric('http_req_failed').values;
  const dropped = metric('dropped_iterations').values;
  lines.push('', `Requests: ${requests.count}, ${(requests.rate || 0).toFixed(1)} per second. ` +
    `Failed: ${((failed.rate || 0) * 100).toFixed(2)}%. Not started in time: ${dropped.count || 0}.`, '');
  lines.push('| Limit | Kept |', '| --- | --- |');
  let ok = true;
  for (const [name, m] of Object.entries(data.metrics)) {
    for (const [rule, result] of Object.entries(m.thresholds || {})) {
      ok = ok && result.ok;
      lines.push(`| \`${name}\`: ${rule} | ${result.ok ? 'yes' : '**no**'} |`);
    }
  }
  lines.push('', ok ? 'All limits kept.' : '**A limit was broken.**', '');
  const text = lines.join('\n');
  return { stdout: `${text}\n`, 'load-summary.md': text, 'load-summary.json': JSON.stringify(data, null, 2) };
}
