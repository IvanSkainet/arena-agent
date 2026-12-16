'use strict'
// Unit check of registry-pack.js against a small synthetic pack.
// Run: NM=<...>/node_modules/ node test_registry_pack.js   (needs minecraft-data, prismarine-registry, prismarine-recipe, prismarine-block)
const assert = require('assert')
const NM = process.env.NM || ''
const applyPack = require('../registry-pack')
const data = require(NM + 'minecraft-data')('1.20.1')
const registry = require(NM + 'prismarine-registry')('1.20.1')

const stone = data.blocksByName.stone; const note = data.blocksByName.note_block; const bed = data.blocksByName.white_bed
const noteCount = note.maxStateId - note.minStateId + 1
const noteMin = note.minStateId; const bedMin = bed.minStateId; const bedCount = bed.maxStateId - bed.minStateId + 1 // applyPack edits these objects in place
const item = (n) => data.itemsByName[n].id
const MOD_BLOCK = 1003; const MOD_ITEM = 1255; const MOD_PICK = 1256; const MOD_PLANKS = 1257
const top = 30000
const pack = {
  format: 1,
  minecraftVersion: '1.20.1',
  blockTags: ['minecraft:mineable/pickaxe', 'forge:ores'],
  shapes: [[], [[0, 0, 0, 1, 1, 1]], [[0, 0, 0, 1, 0.5, 1]]],
  blocks: [
    { n: 'minecraft:stone', id: stone.id, min: stone.minStateId, cnt: 1, def: stone.minStateId, props: [], hard: 1.5, res: 6, light: 0, filter: 15, occl: true, air: false, liquid: false, repl: false, need: true, tool: 'pickaxe', tier: 0, tags: [0], item: item('stone'), shape: 1 },
    // a mod added a property to a vanilla block: 150 more states, everything after it shifts
    { n: 'minecraft:note_block', id: note.id, min: note.minStateId, cnt: noteCount + 150, def: note.minStateId, props: [['instrument', ['harp']], ['note', ['0']], ['powered', ['true', 'false']], ['extra', ['a', 'b']]], hard: 0.8, res: 0.8, light: 0, filter: 15, occl: true, air: false, liquid: false, repl: false, need: false, tool: 'axe', tier: 0, tags: [], item: item('note_block'), shape: 1 },
    { n: 'minecraft:white_bed', id: bed.id, min: bed.minStateId + 150, cnt: bed.maxStateId - bed.minStateId + 1, def: bed.defaultState + 150, props: [], hard: 0.2, res: 0.2, light: 0, filter: 0, occl: false, air: false, liquid: false, repl: false, need: false, tier: 0, tags: [], item: item('white_bed'), shape: 2 },
    { n: 'testmod:ore', id: MOD_BLOCK, min: top, cnt: 2, def: top, props: [['lit', ['true', 'false']]], hard: 3, res: 3, light: 0, filter: 15, occl: true, air: false, liquid: false, repl: false, need: true, tool: 'pickaxe', tier: 2, tags: [0, 1], item: MOD_ITEM, shape: [1, 2] }
  ],
  items: [
    { n: 'minecraft:stone', id: item('stone'), stack: 64, dur: 0 },
    { n: 'minecraft:wooden_pickaxe', id: item('wooden_pickaxe'), stack: 1, dur: 59, tool: 'pickaxe', tier: 0, speed: 2 },
    { n: 'minecraft:iron_pickaxe', id: item('iron_pickaxe'), stack: 1, dur: 250, tool: 'pickaxe', tier: 2, speed: 6 },
    { n: 'testmod:ore', id: MOD_ITEM, stack: 16, dur: 0 },
    { n: 'testmod:pick', id: MOD_PICK, stack: 1, dur: 900, tool: 'pickaxe', tier: 3, speed: 8 },
    { n: 'testmod:planks', id: MOD_PLANKS, stack: 64, dur: 0, food: 2 }
  ],
  entities: [{ n: 'minecraft:zombie', id: data.entitiesByName.zombie.id, w: 0.6, h: 1.95, cat: 'monster' }, { n: 'testmod:beast', id: 5000, w: 1.2, h: 2.5, cat: 'monster' }],
  ingredients: [[item('oak_planks'), item('birch_planks'), MOD_PLANKS], [item('stick')], [MOD_ITEM]],
  recipes: [
    { id: 'minecraft:crafting_table', t: 'minecraft:crafting', in: [0, 0, 0, 0], out: item('crafting_table'), n: 1, w: 2, h: 2 },
    { id: 'testmod:pick', t: 'minecraft:crafting', in: [2, 2, 2, -1, 1, -1, -1, 1, -1], out: MOD_PICK, n: 1, w: 3, h: 3 },
    { id: 'testmod:smelt', t: 'minecraft:smelting', in: [2], out: item('iron_ingot'), n: 1 }
  ]
}

const report = applyPack(data, pack)
assert.strictEqual(report.applied, true)
assert.deepStrictEqual([report.blocks, report.states, report.items, report.entities, report.recipes, report.otherRecipes], [1, 2, 3, 1, 2, 1])
assert.strictEqual(report.vanillaBlocksMoved, 2, 'note_block grew, white_bed shifted')
assert.strictEqual(report.vanillaBlocksReshaped, 1)

// state ids: vanilla ranges follow the server, modded states resolve to the modded block
assert.strictEqual(data.blocksByStateId[noteMin + noteCount + 149].name, 'note_block')
assert.strictEqual(data.blocksByStateId[bedMin + 150].name, 'white_bed')
assert.strictEqual(data.blocksByStateId[bedMin + 150 + bedCount - 1].name, 'white_bed')
assert.notStrictEqual((data.blocksByStateId[bedMin + 150 + bedCount] || {}).name, 'white_bed')
assert.deepStrictEqual([bed.minStateId, bed.maxStateId], [bedMin + 150, bedMin + 150 + bedCount - 1])
assert.strictEqual(data.blocksByStateId[top + 1].name, 'testmod:ore')
assert.strictEqual(data.blocksByStateId[top + 2], undefined, 'states the pack does not know are left to registry-fallback')
const ore = data.blocksByName['testmod:ore']
assert.deepStrictEqual([ore.material, ore.hardness, ore.stackSize, ore.drops, ore.tags], ['mineable/pickaxe', 3, 16, [MOD_ITEM], ['minecraft:mineable/pickaxe', 'forge:ores']])
assert.deepStrictEqual(Object.keys(ore.harvestTools).map(Number).sort((a, b) => a - b), [item('iron_pickaxe'), MOD_PICK].sort((a, b) => a - b), 'tier 2 ore: iron and the modded tier-3 pick, not wood')
assert.strictEqual(data.materials['mineable/pickaxe'][MOD_PICK], 8)
assert.deepStrictEqual(ore.stateShapes, [[[0, 0, 0, 1, 1, 1]], [[0, 0, 0, 1, 0.5, 1]]])
assert.strictEqual(data.itemsByName['testmod:pick'].maxDurability, 900)
assert.strictEqual(data.foodsByName['testmod:planks'].foodPoints, 2)
assert.deepStrictEqual([data.entitiesByName['testmod:beast'].type, data.entitiesByName['testmod:beast'].height], ['hostile', 2.5])

// prismarine-block sees the same thing
const Block = require(NM + 'prismarine-block')(registry)
const lit = Block.fromStateId(top + 1, 0)
assert.strictEqual(lit.name, 'testmod:ore')
assert.deepStrictEqual(lit.shapes, [[0, 0, 0, 1, 0.5, 1]])
assert.deepStrictEqual(lit.getProperties(), { lit: false })
assert.strictEqual(Block.fromStateId(bedMin + 150, 0).name, 'white_bed')

// recipes: the static table is replaced; variants follow what the bot holds
const { Recipe } = require(NM + 'prismarine-recipe')(registry)
assert.strictEqual(registry.recipes, data.recipes)
assert.strictEqual(Recipe.find(item('chest'), null).length, 0, 'a recipe the pack does not have is gone')
const names = (r) => r.inShape.flat().map(x => x.id)
let table = Recipe.find(item('crafting_table'), null)
assert.strictEqual(table.length, 3, 'nothing held: one variant per kind of planks')
assert.deepStrictEqual(names(table[0]), Array.from({ length: 4 }, () => item('oak_planks')))
applyPack.setHeldItems(() => new Set([MOD_PLANKS, item('birch_planks')]))
table = Recipe.find(item('crafting_table'), null)
assert.ok(table.some(r => new Set(names(r)).size === 2), 'held birch + modded planks: mixed variants are offered')
assert.ok(table.some(r => names(r).every(id => id === MOD_PLANKS)))
assert.ok(table.some(r => names(r).every(id => id === item('oak_planks'))), 'planning variants stay')
const pick = Recipe.find(MOD_PICK, null)
assert.strictEqual(pick.length, 1)
assert.deepStrictEqual(pick[0].inShape.map(row => row.map(x => x.id)), [[MOD_ITEM, MOD_ITEM, MOD_ITEM], [-1, item('stick'), -1], [-1, item('stick'), -1]], 'rows stay top to bottom, empty slots become -1')
assert.strictEqual(pick[0].requiresTable, true)
assert.deepStrictEqual(data.recipesByType['minecraft:smelting'], [{ id: 'testmod:smelt', ingredients: [[MOD_ITEM]], result: { id: item('iron_ingot'), count: 1 } }])

// a pack for another version is refused and changes nothing
const other = require(NM + 'minecraft-data')('1.19.4')
assert.strictEqual(applyPack(other, pack).applied, false)
assert.strictEqual(other.blocksByName['testmod:ore'], undefined)
console.log('RESULT PASS')
