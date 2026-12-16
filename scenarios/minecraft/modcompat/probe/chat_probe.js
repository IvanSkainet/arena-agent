// Join through the compatibility preload, send chat lines (env CMDS, separated by ";;"), print what the server says.
// Run from a directory that has mineflayer installed, with ARENA_MODCOMPAT and NODE_OPTIONS set as in README.md.
// Handy for server commands without a human at the keyboard, e.g. CMDS="/kubejs reload server_scripts".
const mineflayer = require('mineflayer')
const cmds = (process.env.CMDS || '').split(';;').map(s => s.trim()).filter(Boolean)
const WAIT = Number(process.env.WAIT || 8)
const bot = mineflayer.createBot({ host: process.env.HOST || '127.0.0.1', port: Number(process.env.PORT || 25565), username: process.env.NAME || 'ArenaProbe', version: process.env.VERSION || '1.20.1', auth: 'offline', hideErrors: true })
bot.on('messagestr', (m, pos) => console.log('MSG[' + pos + ']', String(m).slice(0, 400)))
bot.on('kicked', r => console.log('KICKED', String(r).slice(0, 300)))
bot.on('error', e => console.log('ERR', e.message))
bot.on('end', r => { console.log('END', r); process.exit(0) })
bot.once('spawn', async () => {
  console.log('SPAWN')
  await new Promise(r => setTimeout(r, 1500))
  for (const c of cmds) { console.log('SEND', c); bot.chat(c); await new Promise(r => setTimeout(r, Number(process.env.GAP || 2500))) }
  setTimeout(() => { console.log('DONE'); bot.quit() }, WAIT * 1000)
})
setTimeout(() => { console.log('TIMEOUT'); process.exit(2) }, 120000)
