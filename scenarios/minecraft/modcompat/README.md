# Minecraft mod compatibility layer (`modcompat`)

Lets an unmodified mineflayer application (Mindcraft, minecraft-agent-harness,
a plain script) join and play in a modded Minecraft world. Tracked in #871.

It is a Node preload: nothing in mineflayer, minecraft-protocol or the
application is edited, and child processes inherit it.

```
ARENA_MODCOMPAT=fml3
NODE_OPTIONS=--require=<absolute path>/modcompat/preload.cjs
ARENA_MODS_DIR=<the instance's mods folder>            # optional, improves the mod list sent in the handshake
ARENA_REGISTRY_FILE=<path>/arena_registry.json         # optional, see "Registry pack"
ARENA_MODCOMPAT_LOG=1                                  # optional diagnostics
```

Without `ARENA_MODCOMPAT` the preload does nothing.

## What each part does

| File | Purpose |
| --- | --- |
| `preload.cjs` | Hooks `require('minecraft-protocol').createClient` and `require('minecraft-data')`; installs everything below; guards `client.emit` so an exception in one listener cannot kill the process. |
| `vendor/forgeHandshake3.js` | Forge FML3 login handshake (1.18 – 1.20.1), including Forge + Sinytra Connector hybrids. Third-party, see `vendor/NOTICE.md`. |
| `vendor/tolerantPlayParser.js` | Drops a play packet the vanilla protocol cannot read instead of losing the connection; fails loudly for session-critical packets. Third-party. |
| `immptl-compat.js` | Immersive Portals 3.3.7 wire changes: dimension id appended to movement packets, `imm_ptl:rd` redirected packets, `imm_ptl:dim_sync`. Inactive when the server does not announce the mod. |
| `registry-pack.js` | Applies a registry pack to minecraft-data in place: block state ranges (vanilla ones too, mods shift them), properties, collision shapes, hardness, tools and tags; item stack sizes, durability, tool tiers, food; entity sizes; all recipes. |
| `registry-fallback.js` | Whatever is still unknown resolves to a placeholder (`modded_block`, `modded_biome_<id>`) instead of throwing. Item and entity names come from the FML3 handshake. |
| `dump/arena_registry_dump.js` | KubeJS 6 server script that writes the registry pack from inside the game. |
| `probe/chat_probe.js` | Joins through the layer and sends chat lines or server commands. |

## Registry pack

A 1.20.1 server sends block **names** in the FML3 handshake but not how many
states each block has, and no shapes, hardness or tools. Recipes arrive in a
packet that stops being parseable as soon as one mod adds its own recipe
serializer. So that data is exported once per modpack from inside the game:

1. Copy `dump/arena_registry_dump.js` to `<instance>/kubejs/server_scripts/`.
2. Load the world, or run `/kubejs reload server_scripts` in a running one.
3. Take `<instance>/kubejs/arena_registry.json` and point `ARENA_REGISTRY_FILE` at it.
4. Remove the script (it is read-only for the world, but rewrites the file on every reload).

The pack belongs to one exact mod set: regenerate it when mods are added,
removed or updated. A pack for another Minecraft version is refused.

Without a pack the bot still joins, moves, chats and sees entities and items
by name, but every modded block is a solid `modded_block` and there are no
modded recipes. Packs without KubeJS need another exporter (not written yet).

Recipe ingredients are often tags with dozens of items (84 kinds of planks in
the test pack). `data.recipes[id]` is therefore computed on read: combinations
of the acceptable items the bot currently holds first, then one variant per
alternative for planning. Non-crafting recipes are in `data.recipesByType`.

## Verified

Abyssal Ascent 0.3.0.1 (Forge 47.4.10, Minecraft 1.20.1, 234 mods, Sinytra
Connector, Immersive Portals 3.3.7), LAN world, 2026-12-16, Mindcraft with no
source changes: joined, stayed connected in a modded dimension, named the
modded blocks around it, collected `undergarden:wigglewood_log`, crafted
modded planks, a crafting table, sticks and a wooden pickaxe, placed the
table, mined `undergarden:depthrock`.

Pack contents for that modpack: 5439 blocks (4436 modded, 133 809 modded
states), 10 006 items, 1138 entity types, 8076 recipes of 15 types. 901
vanilla blocks have state ids different from vanilla 1.20.1 because six
vanilla blocks gained properties from mods.

## Not verified / known gaps

- minecraft-agent-harness through the layer; chests, furnaces, combat, long sessions.
- Forge 1.20.2+ (a different handshake), NeoForge, Fabric, other modpacks.
- `declare_commands` is still dropped (no command tree for tab completion).
- An item entity occasionally has no metadata when `collect` fires; the listener error is caught and logged.
- Block entities, modded GUIs and modded entity metadata are not interpreted.

## Tests

```
cd test
NM=<...>/node_modules/ node test_registry_pack.js
ARENA_MODCOMPAT=fml3 NODE_OPTIONS=--require=<abs>/preload.cjs NM=<...>/node_modules/ node test_preload.js
```

`NM` is a `node_modules` directory with mineflayer installed, with a trailing
slash. `test_preload.js` starts a fake 1.20.1 server that speaks the Immersive
Portals changes and checks the bot spawns, stands on the ground and sends the
dimension tail.
