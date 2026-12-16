'use strict'
// Preload for unmodified mineflayer applications (Mindcraft, minecraft-agent-harness):
//   set NODE_OPTIONS=--require=<path>\preload.cjs  and  ARENA_MODCOMPAT=fml3
// Every minecraft-protocol client created in the process (and in child node
// processes, NODE_OPTIONS is inherited) gets:
//   - the Forge FML3 login handshake (1.18 - 1.20.1),
//   - a tolerant play parser (unreadable modded packets are dropped, not fatal),
//   - the Immersive Portals wire adapter (inert unless the server has the mod),
//   - a registry pack (ARENA_REGISTRY_FILE): real names, shapes and tools of modded blocks,
//   - total registry lookups: ids still unknown resolve to placeholders,
//   - a firewall: a packet listener that throws is logged, the session lives.
const Module = require('module')
const mode = process.env.ARENA_MODCOMPAT || ''
const verbose = process.env.ARENA_MODCOMPAT_LOG === '1'
const log = (...a) => { if (verbose) console.log('[modcompat]', ...a) }

if (mode === 'fml3') {
  let appRequire = null
  const resolve = Module._resolveFilename
  Module._resolveFilename = function (request, parent, ...rest) {
    try { return resolve.call(this, request, parent, ...rest) } catch (err) {
      // our own files live outside the application: borrow its node_modules
      if (appRequire && parent && parent.filename && parent.filename.startsWith(__dirname)) return appRequire.resolve(request)
      throw err
    }
  }
  // A listener that throws on modded data (missing item metadata, unknown
  // entity fields) must not take the whole process down: node-minecraft-protocol
  // rethrows it from the framing stream as an uncaught exception.
  function firewall (client) {
    const seen = new Map()
    const emit = client.emit
    client.emit = function guardedEmit (name, ...args) {
      try { return emit.call(this, name, ...args) } catch (err) {
        if (name === 'error') throw err
        const key = name + '|' + (err && err.message)
        const n = (seen.get(key) || 0) + 1; seen.set(key, n)
        if (n === 1 || n % 100 === 0) console.error(`[modcompat] listener for '${String(name)}' threw (${n}x): ` + String(err && err.stack).split('\n').slice(0, 4).join(' | '))
        return true
      }
    }
  }
  const patched = new WeakSet()
  const dataModules = new Set()
  let lastClient = null
  const names = (registry, id) => {
    const reg = lastClient && lastClient.forgeRegistries && lastClient.forgeRegistries[registry]
    return (reg && reg.get(id)) || null
  }
  // registry pack: block states, shapes, tools, items and entities dumped from the game
  let pack = null
  if (process.env.ARENA_REGISTRY_FILE) {
    try { pack = JSON.parse(require('fs').readFileSync(process.env.ARENA_REGISTRY_FILE, 'utf8')) } catch (err) { console.error('[modcompat] cannot read registry pack:', err.message) }
  }
  function applyPack (md, version) {
    if (!pack) return
    try {
      if (version !== pack.minecraftVersion) return
      const r = require('./registry-pack')(md(version), pack)
      if (r.applied) console.log(`[modcompat] registry pack: +${r.blocks} blocks (${r.states} states), +${r.items} items, +${r.entities} entity types, ${r.recipes} crafting recipes (+${r.otherRecipes} of other types); vanilla blocks with shifted states ${r.vanillaBlocksMoved} (changed by mods ${r.vanillaBlocksReshaped}), ids moved: blocks ${r.vanillaBlockIdsMoved}, items ${r.vanillaItemsMoved}, entities ${r.vanillaEntitiesMoved}`)
      else if (r.skipped) console.error('[modcompat] registry pack skipped:', r.skipped)
    } catch (err) { console.error('[modcompat] registry pack failed:', err && err.stack) }
  }
  function patchVersion (version) {
    if (typeof version !== 'string') return
    for (const md of dataModules) {
      applyPack(md, version)
      try { if (require('./registry-fallback')(md(version), names)) log('registry fallback installed for', version) } catch (err) { console.error('[modcompat] registry fallback failed:', err && err.message) }
    }
  }
  // vanilla ids must not move on a Forge server; count the ones that did
  function checkVanillaIds (client) {
    try {
      const md = [...dataModules][0]; const data = md && md(client.version)
      if (!data || !client.forgeRegistries) return
      for (const [reg, table] of [['item', data.itemsByName], ['entity_type', data.entitiesByName]]) {
        const map = client.forgeRegistries[reg]; if (!map) continue
        let vanilla = 0; let moved = 0; let modded = 0
        for (const [id, name] of map) {
          if (!name.startsWith('minecraft:')) { modded++; continue }
          const known = table[name.slice(10)]; if (!known) continue
          vanilla++; if (known.id !== id) moved++
        }
        console.log(`[modcompat] registry ${reg}: ${vanilla} vanilla ids checked, ${moved} moved, ${modded} modded names known`)
      }
    } catch (err) { console.error('[modcompat] id check failed:', err && err.message) }
  }
  const load = Module._load
  Module._load = function (request, parent, isMain) {
    const exp = load.apply(this, arguments)
    if (typeof exp === 'function' && exp.versionsByMinecraftVersion && /(^|[\\/])minecraft-data([\\/]index\.js)?$/.test(request)) { dataModules.add(exp); if (pack) applyPack(exp, pack.minecraftVersion) }
    if (request === 'minecraft-protocol' && exp && typeof exp.createClient === 'function' && !patched.has(exp)) {
      patched.add(exp)
      if (parent && parent.filename) appRequire = Module.createRequire(parent.filename)
      const create = exp.createClient
      exp.createClient = function (options) {
        const client = create.apply(this, arguments)
        lastClient = client
        patchVersion((options && options.version) || client.version)
        client.once('login', () => { patchVersion(client.version); checkVanillaIds(client) })
        // what the bot holds, read off the wire: lets the registry pack offer recipe variants made of held items first
        const slots = new Map()
        const put = (slot, item) => { if (item && item.present !== false && item.itemId !== undefined && item.itemCount > 0) slots.set(slot, item.itemId); else slots.delete(slot) }
        client.on('window_items', (p) => { if (p && p.windowId === 0 && Array.isArray(p.items)) { slots.clear(); p.items.forEach((item, slot) => put(slot, item)) } })
        client.on('set_slot', (p) => { if (p && (p.windowId === 0 || p.windowId === -2)) put(p.slot, p.item) })
        try { require('./registry-pack').setHeldItems(() => new Set(slots.values())) } catch (err) {}
        try {
          const mods = process.env.ARENA_MODS_DIR
          require('./vendor/forgeHandshake3')(client, mods ? { owoModsPaths: [mods] } : {})
          require('./vendor/tolerantPlayParser')(client)
          require('./immptl-compat')(client, { log })
          firewall(client)
          client.on('forgeChannelMismatch', (m) => console.error('[modcompat] server rejected channels:', JSON.stringify(m).slice(0, 800)))
          console.log('[modcompat] fml3 handshake, tolerant parser and immptl adapter installed')
        } catch (err) {
          console.error('[modcompat] install failed:', err && err.stack)
        }
        return client
      }
    }
    return exp
  }
}
