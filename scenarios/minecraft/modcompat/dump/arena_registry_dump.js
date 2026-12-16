// KubeJS server script (Forge/Fabric 1.20.1, KubeJS 6): writes the data a protocol
// bot cannot learn from the wire to kubejs/arena_registry.json:
// block state ranges, properties, collision shapes, hardness and tool tags;
// item stack sizes and tool tiers; entity sizes and categories; recipes.
// Runs once per script load (world load, /reload). Read-only for the world.
//
// Rhino (the KubeJS script engine) pitfalls this script works around:
//   - Block, Item and similar names are KubeJS bindings: `const Block = ...` fails
//     with "redeclaration of var"; local names carry an Ar prefix.
//   - a `function f () {}` declared inside try {} is not hoisted; use `let f = function`.
//   - overloaded Java methods (state.is(TagKey)) fail as "ambiguous"; tags are read
//     from block.builtInRegistryHolder().tags() instead.
//   - methods of private JDK classes cannot be called (List.copyOf(), Stream.toList()
//     results throw IllegalAccessException): use toArray() or copy into a java.util.ArrayList.
//   - KubeJS replaces Ingredient.getItems() with getItemIds() and Recipe.getType()
//     with a string; recipe types are taken from the registry we iterate.
//   - JsonIO.write() does not create directories: write to kubejs/, not kubejs/exported/.
(function () {
  let t0 = Date.now()
  try {
    let ArBlock = Java.loadClass('net.minecraft.world.level.block.Block')
    let ArReg = Java.loadClass('net.minecraft.core.registries.BuiltInRegistries')
    let Empty = Java.loadClass('net.minecraft.world.level.EmptyBlockGetter').INSTANCE
    let ZERO = Java.loadClass('net.minecraft.core.BlockPos').ZERO
    let ArTieredItem = Java.loadClass('net.minecraft.world.item.TieredItem')
    let kinds = [
      ['pickaxe', Java.loadClass('net.minecraft.world.item.PickaxeItem')],
      ['axe', Java.loadClass('net.minecraft.world.item.AxeItem')],
      ['shovel', Java.loadClass('net.minecraft.world.item.ShovelItem')],
      ['hoe', Java.loadClass('net.minecraft.world.item.HoeItem')]
    ]
    let ArSwordItem = Java.loadClass('net.minecraft.world.item.SwordItem')
    let ArShearsItem = Java.loadClass('net.minecraft.world.item.ShearsItem')
    let r3 = (v) => Math.round(v * 1000) / 1000
    let shapes = []; let shapeIndex = {}
    let shapeErrors = 0
    let shapeOf = function (state) {
      let key
      try {
        let boxes = state.getCollisionShape(Empty, ZERO).toAabbs()
        let out = []
        for (let i = 0; i < boxes.size(); i++) { let b = boxes.get(i); out.push([r3(b.minX), r3(b.minY), r3(b.minZ), r3(b.maxX), r3(b.maxY), r3(b.maxZ)]) }
        key = JSON.stringify(out)
      } catch (e) {
        shapeErrors++
        key = state.blocksMotion() ? '[[0,0,0,1,1,1]]' : '[]'
      }
      if (shapeIndex[key] === undefined) { shapeIndex[key] = shapes.length; shapes.push(JSON.parse(key)) }
      return shapeIndex[key]
    }
    let blocks = []; let tagIndex = {}; let tagNames = []
    let it = ArReg.BLOCK.iterator()
    while (it.hasNext()) {
      let block = it.next()
      let states = block.getStateDefinition().getPossibleStates()
      let def = block.defaultBlockState()
      let props = []
      let pit = block.getStateDefinition().getProperties().iterator()
      while (pit.hasNext()) {
        let p = pit.next(); let vals = []
        let vit = p.getPossibleValues().iterator()
        while (vit.hasNext()) vals.push(String(p.getName(vit.next())))
        props.push([String(p.getName()), vals])
      }
      let single = -1; let list = null
      for (let i = 0; i < states.size(); i++) {
        let s = shapeOf(states.get(i))
        if (i === 0) single = s
        else if (list === null && s !== single) { list = []; for (let j = 0; j < i; j++) list.push(single) }
        if (list !== null) list.push(s)
      }
      let tool = ''; let tier = 0; let ts = []
      let tl = block.builtInRegistryHolder().tags().toArray()
      for (let i = 0; i < tl.length; i++) {
        let tn = String(tl[i].location())
        if (tagIndex[tn] === undefined) { tagIndex[tn] = tagNames.length; tagNames.push(tn) }
        ts.push(tagIndex[tn])
        if (tool === '' && tn.indexOf('minecraft:mineable/') === 0) tool = tn.substring(19)
        if (tn === 'minecraft:needs_diamond_tool') tier = Math.max(tier, 3)
        else if (tn === 'minecraft:needs_iron_tool') tier = Math.max(tier, 2)
        else if (tn === 'minecraft:needs_stone_tool') tier = Math.max(tier, 1)
      }
      let hard = -2; try { hard = r3(def.getDestroySpeed(Empty, ZERO)) } catch (e) {}
      let filter = 15; try { filter = def.getLightBlock(Empty, ZERO) } catch (e) {}
      blocks.push({
        n: String(ArReg.BLOCK.getKey(block)), id: ArReg.BLOCK.getId(block), min: ArBlock.getId(states.get(0)), cnt: states.size(), def: ArBlock.getId(def),
        props: props, hard: hard, res: r3(block.getExplosionResistance()), light: def.getLightEmission(), filter: filter,
        occl: def.canOcclude(), air: def.isAir(), liquid: def.liquid(), repl: def.canBeReplaced(), need: def.requiresCorrectToolForDrops(),
        tool: tool, tier: tier, tags: ts, item: ArReg.ITEM.getId(block.asItem()), shape: list === null ? single : list
      })
    }
    let items = []
    it = ArReg.ITEM.iterator()
    while (it.hasNext()) {
      let item = it.next()
      let e = { n: String(ArReg.ITEM.getKey(item)), id: ArReg.ITEM.getId(item), stack: item.getMaxStackSize(), dur: item.getMaxDamage() }
      for (let k = 0; k < kinds.length; k++) if (item instanceof kinds[k][1]) e.tool = kinds[k][0]
      if (item instanceof ArSwordItem) e.tool = 'sword'
      if (item instanceof ArShearsItem) e.tool = 'shears'
      if (item instanceof ArTieredItem) { try { e.tier = item.getTier().getLevel(); e.speed = r3(item.getTier().getSpeed()) } catch (err) {} }
      if (item.isEdible()) { try { e.food = item.getFoodProperties().getNutrition() } catch (err) { e.food = 0 } }
      items.push(e)
    }
    let entities = []
    it = ArReg.ENTITY_TYPE.iterator()
    while (it.hasNext()) {
      let type = it.next()
      entities.push({ n: String(ArReg.ENTITY_TYPE.getKey(type)), id: ArReg.ENTITY_TYPE.getId(type), w: r3(type.getWidth()), h: r3(type.getHeight()), cat: String(type.getCategory().getName()) })
    }
    // recipes of every type (crafting, smelting, modded machines): the play
    // packet that carries them cannot be parsed once a mod adds its own
    // serializer, so the bot gets them from here. Needs a running server.
    let recipes = []; let recipeErrors = 0; let recipeTypes = {}
    let ingredients = []; let ingredientIndex = {} // an ingredient is a list of acceptable item ids; recipes point into this table
    let itemIdByName = {}
    for (let i = 0; i < items.length; i++) itemIdByName[items[i].n] = items[i].id
    try {
      let server = Utils.server
      if (server) {
        let ArShaped = Java.loadClass('net.minecraft.world.item.crafting.ShapedRecipe')
        let ArList = Java.loadClass('java.util.ArrayList')
        let access = server.registryAccess()
        let mgr = server.getRecipeManager()
        let all = new ArList(); let typeOf = []
        let types = ArReg.RECIPE_TYPE.iterator()
        while (types.hasNext()) {
          let rt = types.next()
          let found = mgr.getAllRecipesFor(rt)
          if (found == null) continue
          let before = all.size()
          all.addAll(found)
          let tn = String(ArReg.RECIPE_TYPE.getKey(rt))
          for (let i = before; i < all.size(); i++) typeOf.push(tn)
        }
        for (let i = 0; i < all.size(); i++) {
          let r = all.get(i)
          try {
            let out = r.getResultItem(access)
            if (out == null || out.isEmpty()) continue
            let ings = r.getIngredients()
            let ins = []; let any = false
            for (let k = 0; k < ings.size(); k++) {
              let ing = ings.get(k)
              let alt = []
              if (typeof ing.getItemIds === 'function') { // KubeJS hides Ingredient.getItems() behind its own wrapper
                let names = ing.getItemIds().iterator()
                while (names.hasNext()) { let id = itemIdByName[String(names.next())]; if (id !== undefined) alt.push(id) }
              } else {
                let stacks = ing.getItems()
                for (let m = 0; m < stacks.length; m++) alt.push(ArReg.ITEM.getId(stacks[m].getItem()))
              }
              if (!alt.length) { ins.push(-1); continue }
              any = true
              let key = alt.join(',')
              if (ingredientIndex[key] === undefined) { ingredientIndex[key] = ingredients.length; ingredients.push(alt) }
              ins.push(ingredientIndex[key])
            }
            if (!any) continue
            let type = typeOf[i]
            recipeTypes[type] = (recipeTypes[type] || 0) + 1
            let e = { id: String(r.getId()), t: type, in: ins, out: ArReg.ITEM.getId(out.getItem()), n: out.getCount() }
            if (r instanceof ArShaped) { e.w = r.getWidth(); e.h = r.getHeight() }
            recipes.push(e)
          } catch (err) { if (recipeErrors++ < 3) console.error('[arena-dump] recipe ' + i + ': ' + err) }
        }
      }
    } catch (err) { console.error('[arena-dump] recipes failed: ' + err) }
    let version = String(Java.loadClass('net.minecraft.SharedConstants').getCurrentVersion().getName())
    JsonIO.write('kubejs/arena_registry.json', { format: 1, minecraftVersion: version, generatedAt: new Date().toISOString(), blocks: blocks, blockTags: tagNames, shapes: shapes, items: items, entities: entities, ingredients: ingredients, recipes: recipes })
    console.log('[arena-dump] wrote kubejs/arena_registry.json: ' + blocks.length + ' blocks, ' + shapes.length + ' shapes (' + shapeErrors + ' shape errors), ' + items.length + ' items, ' + entities.length + ' entity types, ' + recipes.length + ' recipes (' + recipeErrors + ' errors; ' + JSON.stringify(recipeTypes) + '), ' + (Date.now() - t0) + ' ms')
  } catch (e) {
    console.error('[arena-dump] failed: ' + e)
  }
})()
