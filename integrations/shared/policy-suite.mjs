// The policy suite. Each package runs it from test/policy.test.js against its own lib/policy.js, a byte-identical copy
// of integrations/shared/policy.js, so the rejoin policy is tested in every package that ships it (#250).
import test from "node:test"
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"

const contract = readFileSync(new URL("../../agent_chat/contract.py", import.meta.url), "utf8")
const constant = name => Number(contract.match(new RegExp(`^${name} = ([0-9.]+)$`, "m"))?.[1])
const codes = name => [...contract.match(new RegExp(`^${name} = frozenset\\(\\{(.+)\\}\\)$`, "m"))[1].matchAll(/"([A-Z_]+)"/g)].map(match => match[1])

export function runPolicySuite(label, module) {
  const {
    JOIN_REJOIN_CODES, REJOIN_BACKOFF_BASE_MS, REJOIN_BACKOFF_CAP_MS, REJOIN_BUDGET_WINDOW_MS, REJOIN_CODES, REJOIN_EPISODE_MS,
    REJOIN_JITTER_MIN, REJOIN_PER_HOUR, createRejoinPolicy,
  } = module
  if (typeof label !== "string" || !label || typeof createRejoinPolicy !== "function") {
    throw new TypeError("runPolicySuite needs a label and the package's lib/policy.js module")
  }
  const it = (name, fn) => test(`${label}: ${name}`, fn)

  it("the rejoin constants match the product core", () => {
    assert.equal(REJOIN_BACKOFF_BASE_MS, constant("REJOIN_BACKOFF_BASE_S") * 1000)
    assert.equal(REJOIN_BACKOFF_CAP_MS, constant("REJOIN_BACKOFF_CAP_S") * 1000)
    assert.equal(REJOIN_JITTER_MIN, constant("REJOIN_JITTER_MIN"))
    assert.equal(REJOIN_EPISODE_MS, constant("REJOIN_EPISODE_S") * 1000)
    assert.equal(REJOIN_PER_HOUR, constant("REJOIN_PER_HOUR"))
    assert.equal(REJOIN_BUDGET_WINDOW_MS, constant("REJOIN_BUDGET_WINDOW_S") * 1000)
    assert.deepEqual([...REJOIN_CODES].sort(), codes("REJOIN_CODES").sort())
    assert.deepEqual([...JOIN_REJOIN_CODES].sort(), codes("JOIN_REJOIN_CODES").sort())
  })

  for (const code of ["BINDING_CONFLICT", "INSTANCE_LIMIT"]) {
    it(`a join that keeps meeting ${code} is tried again until the last back-off before the end of the window`, () => {
      let now = 0
      const policy = createRejoinPolicy({ now: () => now, random: () => 1 })
      const waits = []
      assert.throws(() => { for (;;) { waits.push(policy.next(code)); now += waits.at(-1) } }, { code: "REJOIN_WINDOW" })
      assert.deepEqual(waits.slice(0, 7), [5_000, 10_000, 20_000, 40_000, 80_000, 120_000, 120_000])
      assert.ok(now >= REJOIN_EPISODE_MS - REJOIN_BACKOFF_CAP_MS, `the last try was after ${now} ms`)
    })
  }

  it("the wait starts at the base, doubles and stays inside the jitter band", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    assert.equal(policy.next("TRANSPORT_UNAVAILABLE"), REJOIN_BACKOFF_BASE_MS * REJOIN_JITTER_MIN)
    assert.equal(policy.next("TRANSPORT_UNAVAILABLE"), REJOIN_BACKOFF_BASE_MS * 2 * REJOIN_JITTER_MIN)
    const full = createRejoinPolicy({ now: () => 0, random: () => 1 })
    assert.equal(full.next("SERVICE_UNAVAILABLE"), REJOIN_BACKOFF_BASE_MS)
  })

  it("the cap bounds a long episode", () => {
    const policy = createRejoinPolicy({ now: () => 0, random: () => 1 })
    let last = 0
    for (let i = 0; i < 12; i += 1) last = policy.next("REQUEST_UNCERTAIN")
    assert.equal(last, REJOIN_BACKOFF_CAP_MS)
  })

  it("four completed rejoins inside the window fail the budget", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    for (let i = 0; i < REJOIN_PER_HOUR; i += 1) { policy.next("STALE_INSTANCE"); policy.succeeded() }
    assert.throws(() => policy.next("STALE_INSTANCE"), { code: "REJOIN_BUDGET" })
  })

  it("an episode that outlives its window fails, including a wait that would cross it", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    policy.next("TRANSPORT_UNAVAILABLE")
    now = REJOIN_EPISODE_MS - 1000
    assert.throws(() => policy.next("TRANSPORT_UNAVAILABLE"), { code: "REJOIN_WINDOW" })
    now = 0
    const late = createRejoinPolicy({ now: () => now, random: () => 0 })
    late.next("TRANSPORT_UNAVAILABLE")
    now = REJOIN_EPISODE_MS
    assert.throws(() => late.next("TRANSPORT_UNAVAILABLE"), { code: "REJOIN_WINDOW" })
  })

  it("check refuses a retry entered after the episode expired", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    policy.next("TRANSPORT_UNAVAILABLE")
    now = REJOIN_EPISODE_MS
    assert.throws(() => policy.check(), { code: "REJOIN_WINDOW" })
  })

  it("the initial join is not a rejoin", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    policy.succeeded()
    for (let i = 0; i < 3; i += 1) { policy.next("STALE_INSTANCE"); policy.succeeded() }
    assert.throws(() => policy.next("STALE_INSTANCE"), { code: "REJOIN_BUDGET" })
  })

  it("a completed rejoin leaves the budget once the window has passed", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    for (let i = 0; i < REJOIN_PER_HOUR; i += 1) { policy.next("STALE_INSTANCE"); policy.succeeded() }
    now = REJOIN_BUDGET_WINDOW_MS
    assert.throws(() => policy.next("STALE_INSTANCE"), { code: "REJOIN_BUDGET" }, "still inside the window")
    now = REJOIN_BUDGET_WINDOW_MS + 1
    assert.equal(policy.next("STALE_INSTANCE"), REJOIN_BACKOFF_BASE_MS * REJOIN_JITTER_MIN)
  })

  it("a success ends the episode: the next wait starts at the base and the window starts again", () => {
    let now = 0
    const policy = createRejoinPolicy({ now: () => now, random: () => 0 })
    policy.next("TRANSPORT_UNAVAILABLE")
    policy.next("TRANSPORT_UNAVAILABLE")
    now = REJOIN_EPISODE_MS - REJOIN_BACKOFF_BASE_MS
    policy.succeeded()
    assert.equal(policy.next("TRANSPORT_UNAVAILABLE"), REJOIN_BACKOFF_BASE_MS * REJOIN_JITTER_MIN)
    now += REJOIN_EPISODE_MS - REJOIN_BACKOFF_BASE_MS
    assert.doesNotThrow(() => policy.check())
  })

  it("a non-rejoin refusal fails closed", () => {
    const policy = createRejoinPolicy()
    assert.throws(() => policy.next("DELIVERY_BLOCKED"), { code: "CHAT_LIFECYCLE_FAILED" })
    assert.throws(() => policy.next("REGISTRATION_LIMIT"), { code: "CHAT_LIFECYCLE_FAILED" })
  })
}
