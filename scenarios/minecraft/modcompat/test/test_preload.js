// Run: ARENA_MODCOMPAT=fml3 NODE_OPTIONS=--require=<abs path>/preload.cjs NM=<...>/node_modules/ node test_preload.js
// Local self-check: a fake nmp 1.20.1 server that speaks the Immersive Portals
// wire changes as read from the mod sources. Proves the adapter matches that
// reading; it does NOT prove the reading matches a real server.
// NM: a node_modules directory that has mineflayer installed (with its trailing slash).
const NM = process.env.NM || ''
const mc = require(NM + 'minecraft-protocol'); const mineflayer = require(NM + 'mineflayer')
const mcData = require(NM + 'minecraft-data')('1.20.1'); const nbt = require(NM + 'prismarine-nbt')
const Chunk = require(NM + 'prismarine-chunk')('1.20.1'); const Vec3 = require(NM + 'vec3')
const WITH = process.env.ADAPTER !== '0'
const vi = (v) => { const o = []; v >>>= 0; do { let b = v & 127; v >>>= 7; if (v) b |= 128; o.push(b) } while (v); return Buffer.from(o) }
const i32 = (v) => { const b = Buffer.alloc(4); b.writeInt32BE(v); return b }
const str = (s) => Buffer.concat([vi(Buffer.byteLength(s)), Buffer.from(s)])
const server = mc.createServer({ 'online-mode': false, port: 25599, version: '1.20.1', host: '127.0.0.1' })
const got = []; let fail = null
function chunkPacket (blockName) {
  const ch = new Chunk({ minY: -64, worldHeight: 384 }); const sid = mcData.blocksByName[blockName].defaultState
  for (let x = 0; x < 16; x++) for (let z = 0; z < 16; z++) for (let y = 0; y < 64; y++) ch.setBlockStateId(new Vec3(x, y, z), (blockName === 'stone' && y === 63) ? 33283 : sid)
  const l = ch.dumpLight()
  return { x: 0, z: 0, heightmaps: nbt.comp({ MOTION_BLOCKING: nbt.longArray(Array.from({ length: 37 }, () => [0, 0])) }), chunkData: ch.dump(), blockEntities: [], skyLightMask: l.skyLightMask, blockLightMask: l.blockLightMask, emptySkyLightMask: l.emptySkyLightMask, emptyBlockLightMask: l.emptyBlockLightMask, skyLight: l.skyLight, blockLight: l.blockLight, trustEdges: true }
}
server.on('playerJoin', (cl) => {
  const ser = server.serializer; const raw = (name, params) => ser.createPacketBuffer({ name, params })
  const payload = (channel, body) => cl.writeRaw(Buffer.concat([vi(0x17), str(channel), body]))
  const rd = (dim, name, params) => { const b = raw(name, params); const id = b[0]; payload('imm_ptl:rd', Buffer.concat([i32(dim), i32(id), b.subarray(1)])) }
  const sync = nbt.writeUncompressed(nbt.comp({ intids: nbt.comp({ 'minecraft:overworld': nbt.int(5), 'minecraft:the_nether': nbt.int(7) }) }), 'big')
  payload('imm_ptl:dim_sync', sync)
  cl.write('login', { ...mcData.loginPacket, entityId: 1, worldName: 'minecraft:overworld', worldType: 'minecraft:overworld', gameMode: 0, previousGameMode: -1 })
  rd(7, 'map_chunk', chunkPacket('diamond_block'))
  rd(5, 'map_chunk', chunkPacket('stone'))
  cl.writeRaw(Buffer.concat([raw('position', { x: 8, y: 64, z: 8, yaw: 0, pitch: 0, flags: 0, teleportId: 1 }), i32(5)]))
  cl.write('update_health', { health: 20, food: 20, foodSaturation: 5 })
  cl.on('packet', (data, meta, buf, full) => { if (['position', 'position_look', 'look', 'flying'].includes(meta.name)) got.push({ name: meta.name, len: full.length, tail: full.readInt32BE(full.length - 4) }) })
})
server.on('listening', () => {
  const bot = mineflayer.createBot({ host: '127.0.0.1', port: 25599, username: 'T', version: '1.20.1', auth: 'offline' })
  let st = null
  st = bot._client._immPtl || null
  bot.on('error', (e) => { fail = 'bot error ' + e.message })
  bot.once('spawn', () => setTimeout(() => {
    const b = bot.blockAt(new Vec3(8, 60, 8)); const top = bot.blockAt(new Vec3(8, 63, 8)); let type = null; try { type = bot.world.getBlockType(new Vec3(8, 63, 8)) } catch (e) { type = 'THROW ' + e.message }
    const Item = require(NM + 'prismarine-item')('1.20.1'); const it = new Item(5000, 2)
    console.log('top block', top && top.name, 'type', type, 'bot y', bot.entity.position.y.toFixed(2), 'onGround', bot.entity.onGround, '| item 5000 ->', it.name, '| biome 999 ->', mcData.biomes[999] && mcData.biomes[999].name, '| vanilla stone intact', mcData.blocksByStateId[1].name, Object.keys(mcData.items).length)
    const exp = { position: 30, position_look: 38, look: 14, flying: 6 }
    const bad = got.filter(g => g.len !== exp[g.name] || g.tail !== 5)
    console.log('spawn ok; block at 8,60,8 =', b && b.name, '| move packets seen', got.length, JSON.stringify(got.slice(0, 3)), '| bad', bad.length, '| stats', JSON.stringify(st && st.stats))
    const ok = top && top.name === 'modded_block' && type === 100000 && bot.entity.onGround && Math.abs(bot.entity.position.y - 64) < 0.01 && b && b.name === 'stone' && got.length > 0 && bad.length === 0 && !fail
    console.log(ok ? 'RESULT PASS' : 'RESULT FAIL ' + (fail || ''))
    process.exit(ok ? 0 : 1)
  }, 1500))
  setTimeout(() => { console.log('RESULT FAIL no spawn in 8 s;', fail, '| move', JSON.stringify(got.slice(0, 2))); process.exit(1) }, 8000)
})
