'use strict'
// Makes minecraft-data lookups total for modded servers.
//
// A Forge server uses block state, item, entity and biome ids beyond the
// vanilla tables. Libraries index those tables without a guard
// (prismarine-chunk: blocksByStateId[id].id), so one modded block near the bot
// throws inside the physics tick. Missing numeric keys are answered through
// the prototype chain of the existing table objects, therefore every holder of
// a reference (registries created earlier, the application's own copy) sees
// the fallback; existing vanilla entries are untouched.
//
// Names: the FML3 handshake delivers id -> name for items and entity types
// (names()), so those placeholders carry real names such as
// 'undergarden:depthrock'. Block STATE ids cannot be named from the wire on
// 1.20.1: the handshake lists blocks, not their state counts. Unknown block
// states become one generic solid cube 'modded_block'.
const MODDED_BLOCK_ID = 100000

function fallbackProto (make) {
  const made = new Map()
  return new Proxy(Object.create(null), {
    get (target, key) {
      if (typeof key !== 'string' || !/^\d+$/.test(key)) return Object.prototype[key]
      if (!made.has(key)) made.set(key, make(Number(key)))
      return made.get(key)
    }
  })
}

function install (table, make) {
  if (!table || typeof table !== 'object' || Array.isArray(table)) return false
  if (Object.getPrototypeOf(table) !== Object.prototype) return false // already patched or exotic
  Object.setPrototypeOf(table, fallbackProto(make))
  return true
}

module.exports = function patchData (data, names = () => null) {
  if (!data || data.type !== 'pc' || data._arenaModcompat) return false
  Object.defineProperty(data, '_arenaModcompat', { value: true })
  const cube = [[0, 0, 0, 1, 1, 1]]
  const block = {
    id: MODDED_BLOCK_ID, name: 'modded_block', displayName: 'Unknown modded block', hardness: 2, resistance: 6,
    stackSize: 64, diggable: true, material: 'default', transparent: false, emitLight: 0, filterLight: 15,
    defaultState: 0, minStateId: 0, maxStateId: 0, states: [], drops: [], boundingBox: 'block', shapes: cube, stateShapes: null
  }
  if (data.blocks) data.blocks[block.id] = block
  if (data.blocksByName) data.blocksByName[block.name] = block
  if (data.blockCollisionShapes && data.blockCollisionShapes.blocks) data.blockCollisionShapes.blocks[block.name] = 1
  install(data.blocksByStateId, () => block)
  install(data.items, (id) => {
    const name = names('item', id) || ('modded_item_' + id)
    return { id, name, displayName: name, stackSize: 64 }
  })
  install(data.entities, (id) => {
    const name = names('entity_type', id) || ('modded_entity_' + id)
    return { id, internalId: id, name, displayName: name, width: 0.6, height: 1.8, type: 'other', category: 'UNKNOWN' }
  })
  install(data.biomes, (id) => ({ id, name: 'modded_biome_' + id, category: 'none', temperature: 0.8, has_precipitation: false, dimension: 'overworld', displayName: 'Modded biome ' + id, color: 0 }))
  return true
}
module.exports.MODDED_BLOCK_ID = MODDED_BLOCK_ID
