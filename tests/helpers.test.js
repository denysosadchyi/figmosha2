// Exercise the pure helpers from plugin/code.js against a stubbed Figma.
//
// The parts worth pinning down are the ones with no Figma in them: the hex
// conversion, and the order h.frame() applies auto-layout properties in —
// getting that order wrong makes Figma silently ignore the settings.
//
//     node tests/helpers.test.js
const fs = require("fs");
const path = require("path").join(__dirname, "..", "plugin", "code.js");
const src = fs.readFileSync(path, "utf8");

const order = [];   // records the sequence of property writes on a frame

function makeFrame() {
  const f = {
    _children: [],
    width: 100, height: 100,
    appendChild(c) { order.push("appendChild"); this._children.push(c); },
    resize(w, h) { order.push("resize"); this.width = w; this.height = h; },
  };
  return new Proxy(f, {
    set(t, k, v) {
      if (typeof v !== "function") order.push(String(k));
      t[k] = v;
      return true;
    },
  });
}

const figma = {
  showUI() {},
  ui: { onmessage: null, postMessage() {} },
  createFrame: makeFrame,
  currentPage: { selection: [] },
  // code.js posts the file's identity as soon as it loads.
  root: { name: "Test file", children: [{ id: "0:1" }] },
  variables: {},
};

// code.js is written for the plugin sandbox: evaluate it with our stub in scope
// and hand back the HELPERS object it builds.
const h = new Function("figma", "__html__", src + "\nreturn HELPERS;")(figma, "");

let failed = 0;
function check(label, actual, expected) {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  const ok = a === e;
  if (!ok) failed++;
  console.log(`${ok ? "  ok  " : " FAIL "} ${label}${ok ? "" : `\n         got ${a}\n         want ${e}`}`);
}

// hex — the /255 conversion that gets hand-rolled wrong
check("hex #ffffff", h.hex("#ffffff"), { r: 1, g: 1, b: 1 });
check("hex 000000 without #", h.hex("000000"), { r: 0, g: 0, b: 0 });
check("hex shorthand #f00", h.hex("#f00"), { r: 1, g: 0, b: 0 });
check("hex #808080", h.hex("#808080"), { r: 128 / 255, g: 128 / 255, b: 128 / 255 });

let threw = false;
try { h.hex("#12"); } catch (e) { threw = /expected #RGB/.test(e.message); }
check("hex rejects garbage", threw, true);

// solid
check("solid paint", h.solid("#ff0000"),
      [{ type: "SOLID", color: { r: 1, g: 0, b: 0 } }]);
check("solid with opacity", h.solid("#ff0000", 0.5),
      [{ type: "SOLID", color: { r: 1, g: 0, b: 0 }, opacity: 0.5 }]);

// frame — the whole point is the order Figma demands
order.length = 0;
const parent = makeFrame();
const f = h.frame(parent, {
  name: "Card", layout: "V", spacing: 16, padding: [24, 12], radius: 8,
  fill: "#ffffff", align: { primary: "CENTER", counter: "MIN" },
});
const idx = (k) => order.indexOf(k);
check("appendChild before layoutMode", idx("appendChild") < idx("layoutMode"), true);
check("layoutMode before sizing", idx("layoutMode") < idx("primaryAxisSizingMode"), true);
check("sizing before itemSpacing", idx("primaryAxisSizingMode") < idx("itemSpacing"), true);
check("hugs both axes when unsized", [f.primaryAxisSizingMode, f.counterAxisSizingMode],
      ["AUTO", "AUTO"]);
check("padding [v,h] expands", [f.paddingTop, f.paddingRight, f.paddingBottom, f.paddingLeft],
      [24, 12, 24, 12]);
check("layout shorthand V", f.layoutMode, "VERTICAL");
check("fill from hex", f.fills, [{ type: "SOLID", color: { r: 1, g: 1, b: 1 } }]);
check("align applied", [f.primaryAxisAlignItems, f.counterAxisAlignItems], ["CENTER", "MIN"]);

// a pinned width must not be overwritten by hug
order.length = 0;
const fixed = h.frame(parent, { layout: "H", w: 320 });
check("pinned width stays FIXED", fixed.primaryAxisSizingMode, undefined);
check("pinned width still hugs height", fixed.counterAxisSizingMode, "AUTO");
check("resize after layoutMode", order.indexOf("layoutMode") < order.indexOf("resize"), true);

// numeric padding
const p = h.frame(parent, { layout: "V", padding: 20 });
check("numeric padding", [p.paddingTop, p.paddingRight], [20, 20]);

// sel
figma.currentPage.selection = [
  { id: "1:2", name: "Btn", type: "FRAME", width: 100, height: 40 },
];
check("sel maps selection", h.sel(), [
  { id: "1:2", name: "Btn", type: "FRAME", w: 100, h: 40 },
]);

// scroll: resize() pins both axes in Figma, so the other axis must hug again
const list = h.frame(parent, { layout: "V" });
threw = false;
try { h.scroll(list); } catch (e) { threw = /Pass h/.test(e.message); }
check("scroll refuses a hugging frame without a size", threw, true);
h.scroll(list, { h: 400 });
check("scroll fixes the height, keeps the width hugging",
      [list.height, list.primaryAxisSizingMode, list.counterAxisSizingMode], [400, "FIXED", "AUTO"]);
check("scroll clips and overflows", [list.clipsContent, list.overflowDirection], [true, "VERTICAL"]);
const row = h.scroll(h.frame(parent, { layout: "H" }), { w: 300 });
check("a row scrolls sideways", [row.width, row.overflowDirection], [300, "HORIZONTAL"]);

// slot
function makeComp(parentNode) {
  const defs = {};
  const c = {
    type: "COMPONENT", key: "c", parent: parentNode || null, frames: [],
    componentPropertyDefinitions: defs, deleted: [],
    addComponentProperty(name, type, dflt, o) {
      const id = `${name}#1:${Object.keys(defs).length}`;
      defs[id] = Object.assign({ type }, o);
      return id;
    },
    deleteComponentProperty(id) { delete defs[id]; },
    findOne(fn) { return this.frames.find(fn) || null; },
  };
  return c;
}
function slotFrame(comp, name, children) {
  const s = { type: "FRAME", name, parent: comp, children: children || [], componentPropertyReferences: null };
  comp.frames.push(s);
  return s;
}
const itemSet = { type: "COMPONENT_SET", key: "set" };
const inst = { type: "INSTANCE", getMainComponentAsync: async () => ({ type: "COMPONENT", key: "v", parent: itemSet }) };
const rejects = async (fn, re) => { try { await fn(); return false; } catch (e) { return re.test(e.message); } };

(async () => {
  const comp = makeComp();
  const dates = slotFrame(comp, "dates", [inst, inst]);
  const id = await h.slot(dates);
  check("slot is linked to the frame", dates.componentPropertyReferences.slotContentId, id);
  check("slot prefers the item's component set, once",
        comp.componentPropertyDefinitions[id].preferredValues, [{ type: "COMPONENT_SET", key: "set" }]);
  check("slot twice is a no-op", [await h.slot(dates), Object.keys(comp.componentPropertyDefinitions).length], [id, 1]);
  const other = await h.slot(slotFrame(comp, "dates"));
  check("a second frame with that name gets its own slot", other !== id, true);

  const set = Object.assign(makeComp(), { type: "COMPONENT_SET" });
  const a = await h.slot(slotFrame(makeComp(set), "list"));
  const b = await h.slot(slotFrame(makeComp(set), "list"));
  check("variants share one slot property", [a === b, Object.keys(set.componentPropertyDefinitions).length], [true, 1]);

  check("slot refuses a frame in an instance",
        await rejects(() => h.slot({ type: "FRAME", name: "x", parent: { type: "INSTANCE" } }), /main component/), true);
  const broken = makeComp();
  const grid = slotFrame(broken, "grid");
  Object.defineProperty(grid, "componentPropertyReferences", { get: () => null, set() { throw new Error("no"); } });
  check("a failed slot leaves no property behind",
        [await rejects(() => h.slot(grid), /no/), Object.keys(broken.componentPropertyDefinitions).length], [true, 0]);

  // fonts: a second load of the same font can hang for a minute in a background window
  let loads = 0;
  const inter = { family: "Inter", style: "Medium" };
  figma.loadFontAsync = async () => { loads++; if (loads === 1) throw new Error("offline"); };
  const texts = [1, 2, 3].map(() => ({ type: "TEXT", name: "t", fontName: Object.assign({}, inter) }));
  check("a failed font load is reported", await rejects(() => h.setText(texts[0], "x"), /offline/), true);
  for (const t of texts) await h.setText(t, "hi");
  await h.withFonts({ findAll: () => texts }, async () => {});
  check("it is tried again, then each font is loaded once", [loads, texts.map((t) => t.characters)], [2, ["hi", "hi", "hi"]]);

  // variants: Figma's clone() drops every componentPropertyReferences, so the stub does too
  function layer(type, name, refs, children, extra) {
    const n = Object.assign({ type, name, componentPropertyReferences: refs || {}, children: children || [], x: 0, y: 0, width: 100, height: 40 }, extra);
    n.children.forEach((c) => { c.parent = n; });
    n.clone = () => layer(type, n.name, {}, n.children.map((c) => c.clone()), { x: n.x, y: n.y });
    n.appendChild = (c) => {
      if (c.parent && c.parent.children) c.parent.children = c.parent.children.filter((k) => k !== c);
      c.parent = n; n.children.push(c);
    };
    n.insertChild = (at, c) => { n.appendChild(c); n.children.splice(at, 0, n.children.pop()); };
    n.resizeWithoutConstraints = (w, hh) => { n.width = w; n.height = hh; };
    if (type === "COMPONENT") {
      Object.defineProperty(n, "variantProperties", {
        get: () => Object.fromEntries(n.name.split(", ").map((p) => p.split("="))),
      });
    }
    return n;
  }
  const button = (name, x, y) => layer("COMPONENT", name, {}, [
    layer("FRAME", "row", {}, [layer("INSTANCE", "icon", { visible: "icon#1", mainComponent: "swap#2" }, [layer("TEXT", "inner", { characters: "foreign#9" })])]),
    layer("TEXT", "label", { characters: "content#3" }),
  ], { x, y });
  const buttons = (...at) => layer("COMPONENT_SET", "button", {}, at.map((a) => button(...a)), { id: "set", width: 260, height: 80 });

  const setA = buttons(["Size=M, State=Default", 20, 20], ["Size=M, State=Hover", 140, 20]);
  const v = h.addVariant(setA.children[1], { State: "Disabled" });
  check("a new variant is named after its source and stands beside it", [v.name, setA.children.indexOf(v)], ["Size=M, State=Disabled", 2]);
  check("a new variant keeps its property links",
        [v.children[1], v.children[0].children[0]].map((n) => n.componentPropertyReferences),
        [{ characters: "content#3" }, { visible: "icon#1", mainComponent: "swap#2" }]);
  check("layers inside an instance are left alone",
        v.children[0].children[0].children[0].componentPropertyReferences, {});
  const clear = (s) => s.children.every((a, i) => s.children.every((b, j) => i >= j
    || a.x + a.width <= b.x || b.x + b.width <= a.x || a.y + a.height <= b.y || b.y + b.height <= a.y));
  const inside = (s) => s.children.every((c) => c.x + c.width <= s.width && c.y + c.height <= s.height);
  check("it continues the row and the set grows", [v.y, clear(setA), inside(setA)], [20, true, true]);

  const setB = buttons(["State=Default", 20, 20], ["State=Hover", 20, 80]);
  const under = h.addVariant(setB.children[0], { State: "Disabled" });
  check("in a column it goes below", [under.x, clear(setB), inside(setB)], [20, true, true]);

  check("addVariant refuses a duplicate", await rejects(async () => h.addVariant(setB.children[0], { State: "Hover" }), /already/), true);
  check("addVariant refuses an unknown property", await rejects(async () => h.addVariant(setB.children[0], { Stat: "X" }), /State/), true);
  check("a refused variant leaves the set as it was", setB.children.length, 3);

  const near = h.cloneNext(setA.children[0], { gap: 300 });
  check("cloneNext keeps the links in a set", near.children[1].componentPropertyReferences, { characters: "content#3" });

  console.log(failed ? `\n${failed} FAILED` : "\nall helper checks passed");
  process.exit(failed ? 1 : 0);
})();
