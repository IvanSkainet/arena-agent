'use strict'
// Immersive Portals (imm_ptl) wire adapter for node-minecraft-protocol clients.
//
// The mod changes three things on the vanilla play protocol (checked against
// the v3.3.7-mc1.20.1 sources, DimId.writeWorldId / readWorldId use writeInt):
//   1. serverbound position / position_look / look / flying carry a trailing
//      int32: the integer id of the dimension the client believes it is in;
//   2. clientbound position carries the same trailing int32;
//   3. packets that belong to a dimension are wrapped into a clientbound
//      custom_payload on channel imm_ptl:rd: int32 dimension, int32 packet id,
//      then the body of the wrapped vanilla packet.
// The name -> int table arrives in custom_payload imm_ptl:dim_sync (NBT,
// compound "intids"). The adapter stays inert until that packet is seen, so it
// is safe to install on servers without the mod.
const nbt = require('prismarine-nbt')

const MOVE = new Set(['position', 'position_look', 'look', 'flying'])

function readVarInt (buf, off) {
  let value = 0; let size = 0; let b
  do {
    if (off + size >= buf.length || size > 4) throw new Error('bad varint')
    b = buf[off + size]
    value |= (b & 0x7f) << (7 * size)
    size++
  } while (b & 0x80)
  return { value, size }
}

function writeVarInt (value) {
  const out = []
  value >>>= 0
  do {
    let b = value & 0x7f
    value >>>= 7
    if (value) b |= 0x80
    out.push(b)
  } while (value)
  return Buffer.from(out)
}

module.exports = function installImmPtlCompat (client, opts = {}) {
  if (client._immPtl) return client._immPtl
  const log = opts.log || (() => {})
  const st = client._immPtl = {
    active: false, intIds: {}, dimName: null, dimId: null,
    stats: { moveOut: 0, posIn: 0, rdSame: 0, rdOther: 0, rdBad: 0 }
  }
  let ids = null
  function packetIds () {
    if (ids) return ids
    const mapper = require('minecraft-data')(client.version).protocol.play.toClient.types.packet[1][0].type[1]
    ids = {}
    for (const [key, name] of Object.entries(mapper.mappings)) ids[name] = parseInt(key, 16)
    return ids
  }
  function setDim (name) {
    st.dimName = name
    if (Object.prototype.hasOwnProperty.call(st.intIds, name)) st.dimId = st.intIds[name]
    log('immptl dimension', name, '->', st.dimId)
  }
  function onDimSync (body) {
    try {
      const root = nbt.simplify(nbt.parseUncompressed(body, 'big'))
      st.intIds = Object.assign({}, root.intids || {})
      st.active = true
      if (st.dimName) setDim(st.dimName)
      log('immptl dim_sync', JSON.stringify(st.intIds))
    } catch (err) {
      log('immptl dim_sync parse failed', err.message)
    }
  }
  client.on('login', (p) => { if (p && p.worldName) setDim(p.worldName) })
  client.on('respawn', (p) => { if (p && p.worldName) setDim(p.worldName) })

  function wrap () {
    const d = client.deserializer
    if (!d || d._immPtlWrapped) return
    d._immPtlWrapped = true
    const parse = d.parsePacketBuffer.bind(d)
    d.parsePacketBuffer = function immPtlParse (buffer) {
      const P = packetIds()
      let id
      try { id = readVarInt(buffer, 0) } catch (err) { return parse(buffer) }
      if (id.value === P.custom_payload) {
        try {
          const len = readVarInt(buffer, id.size)
          const start = id.size + len.size
          const channel = buffer.toString('utf8', start, start + len.value)
          const body = buffer.subarray(start + len.value)
          if (channel === 'imm_ptl:dim_sync') onDimSync(body)
          else if (channel === 'imm_ptl:rd' && body.length >= 8) {
            const dim = body.readInt32BE(0); const pid = body.readInt32BE(4)
            if (st.dimId === null || dim === st.dimId) {
              st.stats.rdSame++
              return immPtlParse(Buffer.concat([writeVarInt(pid), body.subarray(8)]))
            }
            st.stats.rdOther++
            return { data: { name: 'immptl_other_dimension', params: { dimension: dim, packetId: pid } }, metadata: { size: buffer.length }, buffer, fullBuffer: buffer }
          }
        } catch (err) {
          if (err && err.message === 'bad varint') { st.stats.rdBad++; return parse(buffer) }
          throw err
        }
      } else if (st.active && id.value === P.position && buffer.length > 4 + id.size) {
        st.dimId = buffer.readInt32BE(buffer.length - 4)
        st.stats.posIn++
        return parse(buffer.subarray(0, buffer.length - 4))
      }
      return parse(buffer)
    }
  }
  client.on('state', (s) => { if (s === 'play') wrap() })
  if (client.state === 'play') wrap()

  const write = client.write.bind(client)
  client.write = function immPtlWrite (name, params) {
    if (st.active && client.state === 'play' && MOVE.has(name)) {
      if (st.dimId === null) log('immptl: dimension id unknown for', st.dimName, '- sending 0')
      const body = client.serializer.createPacketBuffer({ name, params })
      const tail = Buffer.alloc(4)
      tail.writeInt32BE(st.dimId === null ? 0 : st.dimId)
      st.stats.moveOut++
      return client.writeRaw(Buffer.concat([body, tail]))
    }
    return write(name, params)
  }
  return st
}
