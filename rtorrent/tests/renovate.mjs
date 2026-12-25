import assert from 'node:assert/strict'
import { readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

// Use the same JSONata engine as the pinned Renovate pre-commit hook.
const validator = pathToFileURL(realpathSync(process.argv[2]))
const jsonata = createRequire(validator)('jsonata')
const { packageRules } = JSON.parse(readFileSync('renovate.json', 'utf8'))
const rules = packageRules.filter(rule => rule.matchPackageNames?.includes('crazymax/rtorrent-rutorrent'))
const version = new RegExp(rules.find(rule => rule.versioning).versioning.slice('regex:'.length))
const guard = rules.find(rule => rule.enabled === false)
const [expression] = guard.matchJsonata
const downgrade = jsonata(expression)
const currentValue = '5.3.25-0.16.28'

assert.equal(await downgrade.evaluate({ currentValue }), false) // Before lookup
assert.equal(version.test('5.3.26-1.0.0'), false)
for (const [newValue, blocked] of [
  ['5.3.26-0.16.27', true],
  ['5.3.26-0.16.9', true],
  ['6.0.0-0.15.99', true],
  ['5.3.26-0.16.28', false],
  ['5.3.25-0.16.29', false],
  ['5.3.26-0.17.1', false],
]) {
  assert.ok(version.test(newValue), newValue)
  assert.equal(await downgrade.evaluate({ currentValue, newValue }), blocked, newValue)
}

// Use the pinned hook's grouping and version ordering, without a Docker Hub lookup.
// The downgrade rule runs on the chosen update, not on the list of candidates.
const { RegExpVersioningApi } = await import(new URL('./modules/versioning/regex/index.js', validator))
const { groupReleasesIntoBuckets } = await import(new URL('./workers/repository/process/lookup/bucket.js', validator))
const api = new RegExpVersioningApi(version.source)
const tags = ['5.3.25-0.16.29', '5.3.26-0.16.27']
const buckets = groupReleasesIntoBuckets(
  { separateMajorMinor: true }, currentValue, tags.map(version => ({ version })), api,
)
assert.deepEqual(Object.keys(buckets), ['non-major'])
const mixed = buckets['non-major'].sort((a, b) => api.sortVersions(a.version, b.version))
const blocked = await Promise.all(mixed.map(({ version: newValue }) => downgrade.evaluate({ currentValue, newValue })))
assert.deepEqual(blocked, [false, true])
