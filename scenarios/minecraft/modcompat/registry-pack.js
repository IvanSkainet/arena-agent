'use strict'
// Applies a registry pack (arena_registry.json, written inside the game by
// dump/arena_registry_dump.js) to a minecraft-data dataset, in place.
//
// The pack carries what a 1.20.1 server never sends: which block owns each
// block state id, its properties, collision shapes, hardness and tool tags,
// plus item stack sizes / tool tiers and entity sizes / categories. Vanilla
// blocks keep their static extras (drops, harvest tools) but take state
// ranges, properties and shapes from the pack; modded entries are added under
// their full 'modid:name'. Moved vanilla ids are counted in the report.
const SHAPE_BASE = 1000000

function title (name) {
  return name.slice(name.indexOf(':') + 1).split(/[_/]/).filter(Boolean).map(w => w[0].toUpperCase() + w.slice(1)).join(' ')
}
function propType (values) {
  if (values.length === 2 && values.includes('true') && values.includes('false')) return 'bool'
  return values.every(v => /^\d+$/.test(v)) ? 'int' : 'enum'
}
const ENTITY_TYPES = { monster: ['hostile', 'Hostile mobs'], creature: ['animal', 'Passive mobs'], ambient: ['ambient', 'Passive mobs'], axolotls: ['water_creature', 'Passive mobs'], water_creature: ['water_creature', 'Passive mobs'], water_ambient: ['water_creature', 'Passive mobs'], underground_water_creature: ['water_creature', 'Passive mobs'] }

// An ingredient is a list of acceptable items (a tag expands to hundreds:
// this pack has 150+ kinds of planks). The static table wants one concrete
// item per slot, so a recipe is expanded into variants on every read:
//   1. combinations of the acceptable items the bot is holding right now
//      (so "2 oak + 2 birch planks" still makes a crafting table);
//   2. the n-th choice of every slot together ("all oak", "all birch"), which
//      is what planning code that has no inventory yet wants to see.
const MAX_HELD_VARIANTS = 64
const MAX_PLAN_VARIANTS = 256
let heldItems = () => null
function variants (lists, held) {
  const out = []; const seen = new Set()
  const add = (pick) => { const key = pick.join(','); if (!seen.has(key)) { seen.add(key); out.push(pick) } }
  if (held && held.size) {
    const mine = lists.map(l => { const have = l.filter(id => held.has(id)); return have.length ? have : [l[0]] })
    const total = mine.reduce((n, l) => n * l.length, 1)
    if (total <= MAX_HELD_VARIANTS) {
      for (let n = 0; n < total; n++) { let k = n; add(mine.map(l => { const v = l[k % l.length]; k = Math.floor(k / l.length); return v })) }
    } else {
      const longest = Math.max(...mine.map(l => l.length))
      for (let n = 0; n < longest; n++) add(mine.map(l => l[Math.min(n, l.length - 1)]))
    }
  }
  const longest = Math.min(MAX_PLAN_VARIANTS, Math.max(...lists.map(l => l.length)))
  for (let n = 0; n < longest; n++) add(lists.map(l => l[Math.min(n, l.length - 1)]))
  return out
}
function expand (r, sets, held) {
  const lists = r.in.map(i => i < 0 ? [null] : sets[i])
  return variants(lists, held).map(pick => {
    const result = { count: r.n, id: r.out }
    if (!r.w) return { ingredients: pick.filter(id => id !== null), result }
    const inShape = []
    for (let y = 0; y < r.h; y++) inShape.push(pick.slice(y * r.w, (y + 1) * r.w))
    return { inShape, result }
  })
}

module.exports = applyPack
// fn() -> Set of item ids the bot holds, or null; used to order recipe variants
applyPack.setHeldItems = (fn) => { heldItems = fn }
function applyPack (data, pack) {
  const report = { applied: false, blocks: 0, states: 0, items: 0, entities: 0, recipes: 0, otherRecipes: 0, vanillaBlocksMoved: 0, vanillaBlocksReshaped: 0, vanillaItemsMoved: 0, vanillaEntitiesMoved: 0 }
  if (!data || data.type !== 'pc' || !pack || data._arenaPack) return report
  if (pack.format !== 1 || pack.minecraftVersion !== data.version.minecraftVersion) { report.skipped = `pack is for ${pack.minecraftVersion}, data is ${data.version.minecraftVersion}`; return report }
  Object.defineProperty(data, '_arenaPack', { value: true })
  const vanilla = (n) => n.startsWith('minecraft:')
  const short = (n) => vanilla(n) ? n.slice(10) : n

  // items first: blocks refer to them for stack sizes and harvest tools
  const packItems = new Map()
  const tools = {} // kind -> [{id, tier, speed}]
  for (const it of pack.items) {
    packItems.set(it.id, it)
    if (it.tool) (tools[it.tool] = tools[it.tool] || []).push(it)
    if (vanilla(it.n)) {
      const known = data.itemsByName[short(it.n)]
      if (known && known.id !== it.id) report.vanillaItemsMoved++
      continue
    }
    if (data.itemsByName[it.n]) continue
    const item = { id: it.id, name: it.n, displayName: title(it.n), stackSize: it.stack }
    if (it.dur > 0) item.maxDurability = it.dur
    data.items[it.id] = item; data.itemsByName[it.n] = item; data.itemsArray.push(item)
    report.items++
    if (it.food !== undefined && data.foods && !data.foodsByName[it.n]) {
      const food = { id: it.id, name: it.n, displayName: item.displayName, stackSize: it.stack, foodPoints: it.food, saturation: it.food * 0.6, effectiveQuality: it.food * 1.6, saturationRatio: 0.6 }
      data.foods[it.id] = food; data.foodsByName[it.n] = food; if (data.foodsArray) data.foodsArray.push(food)
    }
    if (it.tool && it.speed && data.materials) {
      const key = 'mineable/' + it.tool
      if (data.materials[key]) data.materials[key][it.id] = it.speed
    }
  }

  const shapes = data.blockCollisionShapes
  pack.shapes.forEach((boxes, i) => { if (shapes) shapes.shapes[SHAPE_BASE + i] = boxes })
  const tagNames = pack.blockTags || []
  // The pack is authoritative for EVERY block, vanilla included: mods add
  // properties to vanilla blocks (seen live: note_block 1150 -> 1300 states,
  // nether_wart_block, bone_block, weeping/twisting vines), which shifts the
  // state ids of every block registered after them.
  const byState = data.blocksByStateId
  for (const key of Object.keys(byState)) delete byState[key]
  const renumbered = []
  for (const b of pack.blocks) {
    const name = short(b.n)
    const list = Array.isArray(b.shape) ? b.shape : null
    const first = pack.shapes[list ? list[0] : b.shape] || []
    const states = b.props.map(([pn, values]) => { const type = propType(values); const st = { name: pn, type, num_values: values.length }; if (type !== 'bool') st.values = values; return st })
    let block = data.blocksByName[name]
    if (block) {
      const count = block.maxStateId - block.minStateId + 1
      if (block.minStateId !== b.min || count !== b.cnt) report.vanillaBlocksMoved++
      if (count !== b.cnt) { report.vanillaBlocksReshaped++; block.states = states }
      if (block.id !== b.id) renumbered.push([block, b.id])
      block.minStateId = b.min; block.maxStateId = b.min + b.cnt - 1; block.defaultState = b.def
      block.hardness = b.hard; block.resistance = b.res
    } else {
      const stack = packItems.get(b.item)
      block = {
        id: b.id, name, displayName: title(b.n), hardness: b.hard, resistance: b.res, stackSize: stack ? stack.stack : 64,
        diggable: b.hard >= 0 && !b.air && !b.liquid, material: b.tool ? 'mineable/' + b.tool : 'default', transparent: !b.occl,
        emitLight: b.light, filterLight: b.filter, defaultState: b.def, minStateId: b.min, maxStateId: b.min + b.cnt - 1,
        states, drops: b.item > 0 ? [b.item] : [], boundingBox: first.length ? 'block' : 'empty', replaceable: !!b.repl
      }
      if (b.need && b.tool && tools[b.tool]) {
        block.harvestTools = {}
        for (const t of tools[b.tool]) if ((t.tier || 0) >= b.tier) block.harvestTools[t.id] = true
      }
      data.blocks[b.id] = block; data.blocksByName[name] = block; data.blocksArray.push(block)
      report.blocks++; report.states += b.cnt
    }
    block.tags = (b.tags || []).map(t => tagNames[t])
    block.shapes = first
    if (list) block.stateShapes = list.map(i => pack.shapes[i] || []); else delete block.stateShapes
    if (shapes) shapes.blocks[name] = list ? list.map(i => SHAPE_BASE + i) : SHAPE_BASE + b.shape
    for (let sid = b.min; sid < b.min + b.cnt; sid++) byState[sid] = block
  }
  for (const [block] of renumbered) delete data.blocks[block.id]
  for (const [block, id] of renumbered) { block.id = id; data.blocks[id] = block }
  report.vanillaBlockIdsMoved = renumbered.length

  for (const e of pack.entities) {
    if (vanilla(e.n)) {
      const known = data.entitiesByName[short(e.n)]
      if (known && known.id !== e.id) report.vanillaEntitiesMoved++
      continue
    }
    if (data.entitiesByName[e.n]) continue
    const [type, category] = ENTITY_TYPES[e.cat] || ['other', 'UNKNOWN']
    const ent = { id: e.id, internalId: e.id, name: e.n, displayName: title(e.n), width: e.w, height: e.h, type, category }
    data.entities[e.id] = ent; data.entitiesByName[e.n] = ent; data.entitiesArray.push(ent)
    report.entities++
  }
  // Crafting recipes replace the static table wholesale: packs remove and
  // rewrite vanilla recipes too. Other recipe types (smelting, stonecutting,
  // modded machines) are kept as data.recipesByType for callers that ask.
  if (Array.isArray(pack.recipes) && pack.recipes.length && data.recipes) {
    const sets = pack.ingredients
    for (const key of Object.keys(data.recipes)) delete data.recipes[key]
    const byResult = new Map(); const byType = {}
    for (const r of pack.recipes) {
      if (r.t !== 'minecraft:crafting') {
        (byType[r.t] = byType[r.t] || []).push({ id: r.id, ingredients: r.in.map(i => i < 0 ? [] : sets[i]), result: { id: r.out, count: r.n } })
        report.otherRecipes++
      } else {
        if (!byResult.has(r.out)) byResult.set(r.out, [])
        byResult.get(r.out).push(r)
        report.recipes++
      }
    }
    for (const [id, list] of byResult) {
      Object.defineProperty(data.recipes, id, { enumerable: true, configurable: true, get: () => { const held = heldItems(); return list.flatMap(r => expand(r, sets, held)) } })
    }
    Object.defineProperty(data, 'recipesByType', { value: byType, configurable: true })
  }
  report.applied = true
  return report
}
