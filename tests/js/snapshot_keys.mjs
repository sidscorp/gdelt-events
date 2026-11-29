// Evaluate the SHIPPED snapshot-key builders from dashboard.js (not a copy), so
// the feed and briefing identities cannot silently drift back together.
//
//   node tests/js/snapshot_keys.mjs '<json state>'
// prints {"feed": "...", "feed24": "...", "now": "..."}.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, '..', '..', 'dashboard', 'static', 'js', 'dashboard.js'), 'utf8');

const start = src.indexOf("const SNAP_PREFIX = 'snap2:';");
const end = src.indexOf('// Now is view-scoped and product-scoped');
if (start < 0 || end < 0) {
  console.error('could not locate the snapshot key block in dashboard.js');
  process.exit(1);
}
const feedCode = src.slice(start, end);

const nowStart = src.indexOf('function _nowSnapKey(view)');
const nowEnd = src.indexOf('let _lastBeacon');
if (nowStart < 0 || nowEnd < 0) {
  console.error('could not locate _nowSnapKey in dashboard.js');
  process.exit(1);
}
const nowCode = src.slice(nowStart, nowEnd);

const input = process.argv[2] ? JSON.parse(process.argv[2]) : {};
const state = Object.assign(
  { view: 'europe', hours: '3', en_only: true, order: 'importance', sort: 'newest', page: 1 },
  input,
);
const factory = new Function(
  'state',
  feedCode + '\n' + nowCode + '\nreturn { feed: _feedSnapKey, now: _nowSnapKey };',
);
const { feed, now } = factory(state);

const out = {
  feed: feed(),
  feed24: feed({ hours: '24' }),
  now: now(),
};
console.log(JSON.stringify(out));
