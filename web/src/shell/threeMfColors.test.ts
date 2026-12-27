import { describe, expect, it } from "vitest";
import * as THREE from "three";
import { ThreeMFLoader } from "three/examples/jsm/loaders/3MFLoader.js";
import {
  strToU8,
  strFromU8,
  unzipSync,
  zipSync,
  Zip,
  ZipDeflate,
  ZipPassThrough,
} from "three/examples/jsm/libs/fflate.module.js";
import {
  applyThreeMfColors,
  INFLATE_CHUNK_BYTES,
  MAX_CONFIG_BYTES,
  MAX_XML_MARKUP,
  MAX_CONFIG_XML_MARKUP,
  MAX_EMITTED_ELEMENT_OVERHEAD,
  MAX_EMITTED_OVERHEAD,
  MAX_EMITTED_BYTES,
} from "./threeMfColors";

const core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02";
const production = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06";
const slicer = "http://schemas.bambulab.com/package/2021";
const palette = ["#F53B9D", "#4dc5a080", "#212329", "#FF7A18", "#FEFEFE"];
const rels =
  '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/root.model" Id="r" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>';
const transform = (x: number, y = 0, z = 0) => `1 0 0 0 1 0 0 0 1 ${x} ${y} ${z}`;
const model = (resources: string, build = '<item objectid="100"/>') =>
  `<model xmlns="${core}" xmlns:p="${production}" unit="millimeter"><resources>${resources}</resources><build>${build}</build></model>`;
const mesh = (id: number, width = 1, attributes = "") =>
  `<object id="${id}" type="model" ${attributes}><mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="${width}" y="0" z="0"/><vertex x="0" y="2" z="0"/><vertex x="0" y="0" z="3"/></vertices><triangles><triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/><triangle v1="0" v2="3" v3="2"/><triangle v1="1" v2="2" v3="3"/></triangles></mesh></object>`;
const metadata = (value: string | number) => `<metadata key="extruder" value="${value}"/>`;
const part = (id: number, slot?: string | number, subtype = "normal_part") =>
  `<part id="${id}" subtype="${subtype}">${slot === undefined ? "" : metadata(slot)}</part>`;
const config = (parts: string, slot?: string | number, id = 100) =>
  `<object id="${id}">${slot === undefined ? "" : metadata(slot)}${parts}</object>`;
const composite = (id: number, components: string) =>
  `<object id="${id}" type="model"><components>${components}</components></object>`;
const component = (id: number, x = 0, path = "") =>
  `<component objectid="${id}" transform="${transform(x)}" ${path ? `p:path="${path}"` : ""}/>`;
const standard = model(mesh(1) + mesh(2, 2) + composite(100, component(1) + component(2, 10)));
const white = ["ffffff", "ffffff"];

function archive(
  overrides: Record<string, string | null> = {},
  reverse = false,
  level: 0 | 6 = 6,
): ArrayBuffer {
  const entries: Record<string, string | null> = {
    "_rels/.rels": rels,
    "3D/root.model": standard,
    "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 2))}</config>`,
    "Metadata/project_settings.config": JSON.stringify({ filament_colour: palette }),
    ...overrides,
  };
  const pairs = Object.entries(entries).filter(
    (entry): entry is [string, string] => entry[1] !== null,
  );
  if (reverse) pairs.reverse();
  const zipped = zipSync(
    Object.fromEntries(pairs.map(([path, text]) => [path, new Uint8Array(strToU8(text))])),
    { level },
  );
  return zipped.buffer as ArrayBuffer;
}

function descriptorArchive(pairs: [string, Uint8Array][], method: 0 | 8) {
  const chunks: Uint8Array[] = [];
  const zip = new Zip((error, chunk) => {
    if (error) throw error;
    chunks.push(chunk);
  });
  for (const [name, bytes] of pairs) {
    const entry = method === 8 ? new ZipDeflate(name) : new ZipPassThrough(name);
    zip.add(entry);
    entry.push(bytes, true);
  }
  zip.end();
  const bytes = new Uint8Array(chunks.reduce((total, chunk) => total + chunk.length, 0));
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  return bytes.buffer;
}

/** Offset of `name`'s central-directory record. */
function directoryRecord(input: ArrayBuffer, name: string) {
  const bytes = new Uint8Array(input);
  const view = new DataView(input);
  let offset = view.getUint32(input.byteLength - 6, true);
  const count = view.getUint16(input.byteLength - 12, true);
  for (let index = 0; index < count; index++) {
    const length = view.getUint16(offset + 28, true);
    if (strFromU8(bytes.subarray(offset + 46, offset + 46 + length)) === name) return offset;
    offset += 46 + length + view.getUint16(offset + 30, true) + view.getUint16(offset + 32, true);
  }
  throw new Error(`Missing fixture entry: ${name}`);
}

/** Forge `name`'s original size in the central directory and, unless `centralOnly`, its local header. */
function declareOriginalSize(input: ArrayBuffer, name: string, size: number, centralOnly = false) {
  const view = new DataView(input);
  const record = directoryRecord(input, name);
  view.setUint32(record + 24, size, true);
  const local = view.getUint32(record + 42, true);
  if (!centralOnly) view.setUint32(local + 22, size, true);
  const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
  return new Uint8Array(input).subarray(start, start + view.getUint32(record + 20, true));
}

function selectedBytes(input: ArrayBuffer) {
  return Object.values(unzipSync(new Uint8Array(input))).reduce(
    (total, bytes) => total + bytes.byteLength,
    0,
  );
}

function outputModel(input: ArrayBuffer) {
  return strFromU8(unzipSync(new Uint8Array(applyThreeMfColors(input)))["3D/3dmodel.model"]);
}

function rendered(buffer: ArrayBuffer) {
  const group = new ThreeMFLoader().parse(buffer);
  group.updateMatrixWorld(true);
  const rows: { hex: string; min: number[]; max: number[]; geometry: THREE.BufferGeometry }[] = [];
  group.traverse((object) => {
    if (object instanceof THREE.Mesh) {
      const material = object.material as THREE.MeshPhongMaterial;
      const bounds = new THREE.Box3().setFromObject(object);
      rows.push({
        hex: material.color.getHexString(THREE.SRGBColorSpace),
        min: bounds.min.toArray(),
        max: bounds.max.toArray(),
        geometry: object.geometry,
      });
    }
  });
  return rows;
}

function check(
  buffer: ArrayBuffer,
  colors = ["f53b9d", "4dc5a0"],
  positions = [0, 10],
  widths = [1, 2],
) {
  const rows = rendered(applyThreeMfColors(buffer));
  expect(rows.map((row) => row.hex)).toEqual(colors);
  expect(rows.map((row) => row.min)).toEqual(positions.map((x) => [x, 0, 0]));
  expect(rows.map((row) => row.max)).toEqual(
    positions.map((x, index) => [x + widths[index], 2, 3]),
  );
  return rows;
}

function rejects(input: ArrayBuffer, colors = white, positions?: number[], widths?: number[]) {
  expect(applyThreeMfColors(input)).toBe(input);
  check(input, colors, positions, widths);
}

/** `count` build items, each a composite of one shared mesh in its own filament. */
const sixColours = ["112233", "223344", "334455", "445566", "556677", "667788"];
function variants(note: string, count = 6) {
  return archive({
    "3D/root.model": model(
      mesh(1).replace("<mesh>", `<metadata name="note">${note}</metadata><mesh>`) +
        Array.from({ length: count }, (_, index) => composite(100 + index, component(1))).join(""),
      Array.from(
        { length: count },
        (_, index) => `<item objectid="${100 + index}" transform="${transform(index * 10)}"/>`,
      ).join(""),
    ),
    "Metadata/model_settings.config": `<config>${Array.from({ length: count }, (_, index) => config(part(1, index + 1), undefined, 100 + index)).join("")}</config>`,
    "Metadata/project_settings.config": JSON.stringify({
      filament_colour: sixColours.map((hex) => `#${hex}`),
    }),
  });
}
const checkVariants = (input: ArrayBuffer, count: number) =>
  check(
    input,
    sixColours.slice(0, count),
    Array.from({ length: count }, (_, index) => index * 10),
    Array(count).fill(1),
  );

/** One mesh recoloured two ways (the palette repeats a colour) beside an unrelated neutral part. */
function twoColourVariants(noteLength: number, neutralFirst: boolean) {
  return archive({
    "3D/root.model": model(
      mesh(1) +
        mesh(2, 2) +
        composite(300, component(1)).replace(
          "<components>",
          `<metadata name="note">${"x".repeat(noteLength)}</metadata><components>`,
        ) +
        [100, 101, 102].map((id, index) => composite(id, component(300, index * 10))).join("") +
        composite(103, component(2, 40)),
      (neutralFirst ? [103, 100, 101, 102] : [100, 101, 102, 103])
        .map((id) => `<item objectid="${id}"/>`)
        .join(""),
    ),
    "Metadata/model_settings.config": `<config>${[100, 101, 102].map((id, index) => config(part(300, index + 1), undefined, id)).join("")}${config(part(2, 9), undefined, 103)}</config>`,
    "Metadata/project_settings.config": JSON.stringify({
      filament_colour: ["#F53B9D", "#4DC5A0", "#F53B9D"],
    }),
  });
}
const checkTwoColourVariants = (input: ArrayBuffer, neutralFirst: boolean) =>
  check(
    input,
    neutralFirst
      ? ["ffffff", "f53b9d", "4dc5a0", "f53b9d"]
      : ["f53b9d", "4dc5a0", "f53b9d", "ffffff"],
    neutralFirst ? [40, 0, 10, 20] : [0, 10, 20, 40],
    neutralFirst ? [2, 1, 1, 1] : [1, 1, 1, 2],
  );

/** Three UTF-8 bytes per character keep large metadata short for the XML parser. */
function largePayload(payloadBytes: number, resources: (mesh: string) => string, build?: string) {
  const note = "漢".repeat(Math.ceil(payloadBytes / 3));
  const payload = mesh(1).replace("<mesh>", `<metadata name="payload">${note}</metadata><mesh>`);
  return (overrides: Record<string, string> = {}) =>
    archive({ "3D/root.model": model(resources(payload), build), ...overrides }, false, 0);
}

describe("Bambu filament colours through the stock 3MF loader", () => {
  it.each(["Metadata/model_settings.config", "Metadata/project_settings.config"])(
    "bounds config bytes before parsing: %s",
    (name) => {
      const realistic = {
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 2) + Array.from({ length: 128 }, (_, index) => part(1000 + index, 1)).join(""))}</config>`,
        "Metadata/project_settings.config": JSON.stringify({
          filament_colour: palette,
          ...Object.fromEntries(
            Array.from({ length: 500 }, (_, index) => [`option_${index}`, "x".repeat(100)]),
          ),
        }),
      };
      check(archive(realistic));
      const node = `<x note="${"x".repeat(500)}"/>`;
      rejects(
        archive({
          ...realistic,
          [name]:
            name === "Metadata/model_settings.config"
              ? realistic[name].replace(
                  "<config>",
                  `<config><ignored>${node.repeat(Math.ceil(MAX_CONFIG_BYTES / node.length))}</ignored>`,
                )
              : JSON.stringify({ filament_colour: palette, ignored: "x".repeat(MAX_CONFIG_BYTES) }),
        }),
      );
    },
  );

  it.each([
    ["3D/root.model", MAX_XML_MARKUP, false],
    ["_rels/.rels", MAX_XML_MARKUP, false],
    ["Metadata/model_settings.config", MAX_CONFIG_XML_MARKUP, true],
  ] as const)("bounds XML markup before parsing: %s", (name, limit, perFile) => {
    const entries = unzipSync(new Uint8Array(archive()));
    const counted = Object.entries(entries)
      .filter(([path]) => (perFile ? path === name : path !== "Metadata/project_settings.config"))
      .reduce((count, [, bytes]) => count + strFromU8(bytes).split("<").length - 1, 0);
    // Inert annotations exercise the byte preflight without allocating dense test DOMs.
    const fixture = (count: number) =>
      archive({ [name]: `<!--${"<".repeat(count)}-->${strFromU8(entries[name])}` });
    check(fixture(limit - counted - 1));
    const input = fixture(limit - counted);
    expect(applyThreeMfColors(input)).toBe(input);
  });

  it.each([
    {
      limit: "UTF-8 bytes relative to the selected entries",
      admitted: () => checkVariants(variants("aé漢🦄".repeat(20_000)), 6),
      rejected: () => variants("aé漢🦄".repeat(60_000)),
    },
    {
      limit: "elements relative to the parsed markup",
      admitted: () =>
        checkVariants(variants("<x/>".repeat(MAX_EMITTED_ELEMENT_OVERHEAD + 128), 3), 3),
      rejected: () => variants("<x/>".repeat(MAX_EMITTED_ELEMENT_OVERHEAD + 128)),
    },
    ...[true, false].map((neutralFirst) => ({
      limit: `copies by distinct colours, neutral part ${neutralFirst ? "first" : "last"}`,
      admitted: () => checkTwoColourVariants(twoColourVariants(64, neutralFirst), neutralFirst),
      // Three copies fit a three-colour budget, but this palette has only two colours.
      rejected: () => twoColourVariants(MAX_EMITTED_OVERHEAD + 4096, neutralFirst),
    })),
    {
      limit: "bytes under the absolute ceiling",
      admitted: () =>
        check(
          largePayload(
            33 * 1024 * 1024,
            (payload) => payload + mesh(2, 2) + composite(100, component(1) + component(2, 10)),
          )(),
        ),
      // Four copies fit the colour ratio but together exceed the absolute byte ceiling.
      rejected: () => {
        const ids = [100, 101, 102, 103];
        return largePayload(
          Math.floor(MAX_EMITTED_BYTES / ids.length) + 1,
          (payload) =>
            payload + ids.map((id, index) => composite(id, component(1, index * 10))).join(""),
          ids.map((id) => `<item objectid="${id}"/>`).join(""),
        )({
          "Metadata/model_settings.config": `<config>${ids.map((id, index) => config(part(1, index + 1), undefined, id)).join("")}</config>`,
        });
      },
    },
  ])(
    "bounds emitted $limit",
    ({ admitted, rejected }) => {
      admitted();
      const input = rejected();
      // Compare identity only: a failing diff of a large buffer would exhaust the heap.
      expect(applyThreeMfColors(input) === input).toBe(true);
    },
    30_000, // Real large-output and absolute-ceiling probes need headroom on slower CI runners.
  );

  it("uses the central-directory palette instead of a stale local record", () => {
    const paletteName = "Metadata/project_settings.config";
    const pairs = Object.entries(unzipSync(new Uint8Array(archive())));
    const stale = strToU8(
      strFromU8(pairs.find(([name]) => name === paletteName)![1])
        .replace("#F53B9D", "#112233")
        .replace("#4dc5a080", "#44556680"),
    );
    const full = new Uint8Array(
      descriptorArchive(
        [
          [paletteName, stale],
          pairs[2],
          ["Metadata/padding.bin", new Uint8Array(2048)],
          ...pairs.filter(([name]) => name !== pairs[2][0]),
        ],
        0,
      ),
    );
    const view = new DataView(full.buffer);
    const directory = view.getUint32(full.length - 6, true);
    const removed =
      46 +
      view.getUint16(directory + 28, true) +
      view.getUint16(directory + 30, true) +
      view.getUint16(directory + 32, true);
    const bytes = new Uint8Array(full.length - removed);
    bytes.set(full.subarray(0, directory));
    bytes.set(full.subarray(directory + removed), directory);
    const end = bytes.length - 22;
    const edited = new DataView(bytes.buffer);
    edited.setUint16(end + 8, pairs.length + 1, true);
    edited.setUint16(end + 10, pairs.length + 1, true);
    edited.setUint32(end + 12, edited.getUint32(end + 12, true) - removed, true);
    expect(strFromU8(unzipSync(bytes)[paletteName])).toContain("#F53B9D");
    expect(applyThreeMfColors(bytes.buffer)).not.toBe(bytes.buffer);
    check(bytes.buffer);
  });

  it("ignores local-header signatures inside unselected descriptor payloads", () => {
    const payload = new Uint8Array(80);
    const view = new DataView(payload.buffer);
    view.setUint32(0, 0x04034b50, true);
    view.setUint16(26, 4, true);
    payload.set(strToU8("junk"), 30);
    view.setUint32(18, 999999, true);
    const pairs = Object.entries(unzipSync(new Uint8Array(archive())));
    for (const method of [0, 8] as const) {
      for (const reverse of [false, true]) {
        const input = descriptorArchive(
          [["Metadata/thumbnail.png", payload], ...(reverse ? [...pairs].reverse() : pairs)],
          method,
        );
        expect(unzipSync(new Uint8Array(input))["Metadata/thumbnail.png"]).toEqual(payload);
        expect(applyThreeMfColors(input)).not.toBe(input);
        check(input);
        const invalid = input.slice(0);
        new DataView(invalid).setUint32(
          directoryRecord(invalid, "Metadata/model_settings.config") + 20,
          1,
          true,
        );
        expect(applyThreeMfColors(invalid)).toBe(invalid);
        if (method === 0) check(invalid, white);
        // The stock loader cannot unzip the truncated DEFLATE range.
        else expect(() => rendered(invalid)).toThrow();
      }
    }
  });

  it("rejects inflate output beyond a forged declared size after a valid XML prefix", () => {
    const name = "Metadata/model_settings.config";
    const prefix = strFromU8(unzipSync(new Uint8Array(archive()))[name]);
    let state = 123456789;
    const tail = Array.from({ length: 4 * INFLATE_CHUNK_BYTES }, () => {
      state ^= state << 13;
      state ^= state >>> 17;
      state ^= state << 5;
      return String.fromCharCode(32 + ((state >>> 0) % 95));
    }).join("");
    const input = archive({ [name]: prefix + " ".repeat(INFLATE_CHUNK_BYTES) + tail });
    expect(declareOriginalSize(input, name, prefix.length).byteLength).toBeGreaterThan(
      2 * INFLATE_CHUNK_BYTES,
    );
    // A size-trusting unzip yields the valid prefix alone.
    expect(strFromU8(unzipSync(new Uint8Array(input))[name])).toBe(prefix);
    rejects(input);
  });

  it("rejects forged and oversized selected ZIP sizes", () => {
    const name = "Metadata/model_settings.config";
    const length = unzipSync(new Uint8Array(archive()))[name].byteLength;
    const forged: [ArrayBuffer, string, number, boolean][] = [
      // A central size that disagrees with the local header, stored and deflated.
      [archive({}, false, 0), name, 1, true],
      [archive({}, false, 0), "3D/root.model", 1, true],
      [archive(), name, 1, true],
      [archive(), name, length + 1, true],
      // A consistent declaration above the large-model ceiling.
      [archive(), name, 129 * 1024 * 1024, false],
    ];
    for (const [input, entry, size, centralOnly] of forged) {
      declareOriginalSize(input, entry, size, centralOnly);
      rejects(input);
    }
  });

  it.each([false, true])(
    "enforces component depth through memoized subtrees, reversed build order=%s",
    (reverse) => {
      const chain = (start: number, length: number, target: number) =>
        Array.from({ length }, (_, index) =>
          composite(start + index, component(index === length - 1 ? target : start + index + 1)),
        ).join("");
      const fixture = (inner: number, outer: number) => {
        const items = [
          `<item objectid="200" transform="${transform(0)}"/>`,
          `<item objectid="300" transform="${transform(20)}"/>`,
        ];
        if (reverse) items.reverse();
        return archive({
          "3D/root.model": model(
            mesh(1) +
              mesh(2, 2) +
              chain(10, inner, 1) +
              chain(100, outer, 10) +
              composite(200, component(10) + component(2, 10)) +
              composite(300, component(100)),
            items.join(""),
          ),
          "Metadata/model_settings.config": `<config>${config(part(10, 1) + part(2, 2), undefined, 200)}${config(part(100, 1), undefined, 300)}</config>`,
        });
      };
      const positions = reverse ? [20, 0, 10] : [0, 10, 20];
      const widths = reverse ? [1, 1, 2] : [1, 2, 1];
      check(
        fixture(31, 32),
        reverse ? ["f53b9d", "f53b9d", "4dc5a0"] : ["f53b9d", "4dc5a0", "f53b9d"],
        positions,
        widths,
      );
      rejects(fixture(40, 40), ["ffffff", "ffffff", "ffffff"], positions, widths);
    },
  );

  it("rejects XML doctypes but not doctype text in comments, instructions and CDATA", () => {
    const entries = unzipSync(new Uint8Array(archive()));
    const settings = strFromU8(entries["Metadata/model_settings.config"]);
    for (const declaration of [
      '<!ENTITY text "lol"><!ENTITY repeated "&text;&text;&text;&text;&text;&text;&text;&text;&text;&text;">',
      '<!ENTITY repeated SYSTEM "http://127.0.0.1/external-entity">',
    ])
      rejects(
        archive({
          "Metadata/model_settings.config": `<!DOCTYPE config [${declaration}]>${settings.replace("<config>", "<config>&repeated;")}`,
        }),
      );
    for (const [name, root] of [
      ["3D/root.model", "model"],
      ["_rels/.rels", "Relationships"],
    ])
      rejects(archive({ [name]: `<!DOCTYPE ${root}>${strFromU8(entries[name])}` }));
    for (const text of [
      `<?xml version="1.0"?>\n<!-- <!DOCTYPE model> --><?note <!DOCTYPE?>${standard}`,
      standard.replace(
        "<resources>",
        '<metadata name="note"><![CDATA[<!DOCTYPE model>]]></metadata><resources>',
      ),
    ]) {
      const input = archive({ "3D/root.model": text });
      expect(applyThreeMfColors(input)).not.toBe(input);
      check(input);
    }
  });

  it.each([
    {
      layout: "slicer attributes",
      root: model(
        mesh(1, 1, 'p:UUID="one" BambuStudio:note="colour"') +
          mesh(2, 2) +
          composite(100, component(1) + component(2, 10)),
      ).replace("<model ", `<model xmlns:BambuStudio="${slicer}" `),
    },
    {
      layout: "a root prefix shared by several meshes",
      root: model(
        mesh(1, 1, 'x:note="a"') +
          mesh(2, 2, 'x:note="a"') +
          composite(100, component(1) + component(2, 10)),
      ).replace("<model ", `<model xmlns:x="${production}" `),
    },
    {
      layout: "a 12-byte root alias on many descendants",
      root: model(
        mesh(1).replace(
          "<mesh>",
          `<metadata name="note">${'<p:n p:note="a"/>'.repeat(7000)}</metadata><mesh>`,
        ) +
          mesh(2, 2) +
          composite(100, component(1) + component(2, 10)),
      ).replace("<model ", `<model xmlns:abcdefghijkl="${production}" `),
    },
  ])("admits $layout and declares each namespace once", ({ root }) => {
    const input = archive({ "3D/root.model": root });
    const declarations = outputModel(input).match(/xmlns:\w+=/g) ?? [];
    expect(new Set(declarations).size).toBe(declarations.length);
    check(input);
  });

  it.each<{ layout: string; overrides: Record<string, string> }>([
    {
      layout: "an unknown namespace",
      overrides: { "3D/root.model": standard.replace("<model ", '<model xmlns:q="urn:unknown" ') },
    },
    {
      layout: "a prefix longer than 12 bytes",
      overrides: {
        "3D/root.model": standard.replace(
          "<model ",
          `<model xmlns:${"q".repeat(13)}="${production}" `,
        ),
      },
    },
    {
      layout: "a declaration below the model root",
      overrides: {
        "3D/root.model": standard.replace(
          '<object id="1"',
          `<object xmlns:q="${production}" id="1"`,
        ),
      },
    },
    {
      layout: "one prefix bound differently across files",
      overrides: {
        "3D/root.model": standard.replace("<model ", `<model xmlns:q="${production}" `),
        "3D/Objects/other.model": standard.replace("<model ", `<model xmlns:q="${slicer}" `),
      },
    },
    {
      layout: "a non-core default namespace",
      overrides: { "3D/root.model": standard.replace(`xmlns="${core}"`, `xmlns="${production}"`) },
    },
  ])("passes $layout through", ({ overrides }) => {
    rejects(archive(overrides));
  });

  it.each([
    [
      [1, 2, 3],
      ["f53b9d", "4dc5a0", "212329"],
    ],
    // A neutral copy of a recoloured mesh also counts toward the emitted budget.
    [
      [1, 2, 9],
      ["f53b9d", "4dc5a0", "ffffff"],
    ],
  ])("recolours three ShareMesh copies larger than one MiB: slots %j", (slots, colors) => {
    const shared = mesh(1).replace('x="0"', `x="0.${"0".repeat(1200 * 1024)}"`);
    const input = archive({
      "3D/root.model": model(
        [100, 101, 102]
          .map((id, index) => composite(id, component(1, index * 10, "/3D/shared.model")))
          .join(""),
        [100, 101, 102].map((id) => `<item objectid="${id}"/>`).join(""),
      ),
      "3D/shared.model": model(shared, ""),
      "Metadata/model_settings.config": `<config>${slots.map((slot, index) => config(part(1, slot), undefined, 100 + index)).join("")}</config>`,
    });
    const selected = selectedBytes(input);
    expect(selected).toBeGreaterThan(1024 * 1024);
    expect(outputModel(input).length).toBeGreaterThan(selected * 2 + MAX_EMITTED_OVERHEAD);
    check(input, colors, [0, 10, 20], [1, 1, 1]);
  });

  it("emits one mesh per colour variant and shares it across repeated instances", () => {
    const count = 80;
    const leaves = archive({
      "3D/root.model": model(
        mesh(1) + mesh(2, 2),
        Array.from(
          { length: count },
          (_, index) => `<item objectid="1" transform="${transform(index * 10)}"/>`,
        ).join("") + `<item objectid="2" transform="${transform(1000)}"/>`,
      ),
      "Metadata/model_settings.config": `<config>${config(part(1, 1), undefined, 1)}${config(part(2, 2), undefined, 2)}</config>`,
    });
    const meshCount = (input: ArrayBuffer) =>
      new DOMParser()
        .parseFromString(outputModel(input), "application/xml")
        .querySelectorAll("object > mesh").length;
    expect(meshCount(leaves)).toBe(2);
    const rows = check(
      leaves,
      [...Array(count).fill("f53b9d"), "4dc5a0"],
      [...Array.from({ length: count }, (_, index) => index * 10), 1000],
      [...Array(count).fill(1), 2],
    );
    expect(new Set(rows.slice(0, count).map((row) => row.geometry)).size).toBe(1);
    const composites = archive({
      "3D/root.model": model(
        mesh(1) + [100, 101, 102].map((id) => composite(id, component(1))).join(""),
        [100, 101, 102, 100]
          .map((id, index) => `<item objectid="${id}" transform="${transform(index * 10)}"/>`)
          .join(""),
      ),
      "Metadata/model_settings.config": `<config>${[1, 2, 99].map((slot, index) => config(part(1, slot), undefined, 100 + index)).join("")}</config>`,
    });
    expect(meshCount(composites)).toBe(3);
    const variantRows = check(
      composites,
      ["f53b9d", "4dc5a0", "ffffff", "f53b9d"],
      [0, 10, 20, 30],
      [1, 1, 1, 1],
    );
    expect(variantRows[0].geometry).toBe(variantRows[3].geometry);
  });

  it("keeps many instances of a multi-part plate coloured and shared", () => {
    const instances = 200;
    const parts = 50;
    const input = archive({
      "3D/root.model": model(
        Array.from({ length: parts }, (_, index) => mesh(index + 1, index + 1)).join("") +
          composite(
            100,
            Array.from({ length: parts }, (_, index) => component(index + 1, index * 10)).join(""),
          ),
        Array.from(
          { length: instances },
          (_, index) => `<item objectid="100" transform="${transform(index * 1000)}"/>`,
        ).join(""),
      ),
      "Metadata/model_settings.config": `<config>${config(Array.from({ length: parts }, (_, index) => part(index + 1, (index % 2) + 1)).join(""))}</config>`,
    });
    const document = new DOMParser().parseFromString(outputModel(input), "application/xml");
    expect(document.querySelectorAll("resources > object")).toHaveLength(parts + 1);
    check(
      input,
      Array.from({ length: instances * parts }, (_, index) => (index % 2 ? "4dc5a0" : "f53b9d")),
      Array.from(
        { length: instances * parts },
        (_, index) => Math.floor(index / parts) * 1000 + (index % parts) * 10,
      ),
      Array.from({ length: instances * parts }, (_, index) => (index % parts) + 1),
    );
  });

  it("keys objects by file when ids collide across files, config parts and emitted ids", () => {
    // Emitted ids 2.. collide with source mesh 2; nested links keep their original targets.
    check(
      archive({
        "3D/root.model": model(
          mesh(1) +
            mesh(2, 5) +
            composite(10, component(1)) +
            composite(100, component(10)) +
            composite(200, component(10, 20)),
          '<item objectid="100"/><item objectid="200"/>',
        ),
        "Metadata/model_settings.config": `<config>${config(part(10, 1), undefined, 100)}${config(part(10, 2), undefined, 200)}</config>`,
      }),
      ["f53b9d", "4dc5a0"],
      [0, 20],
      [1, 1],
    );
    // A config part id equal to the root composite's id colours only the part.
    for (const subtype of ["normal_part", "modifier_part"]) {
      for (const inherited of [undefined, 0]) {
        const ids = subtype === "normal_part" ? [100, 2, 3, 4] : [100, 2, 3, 4, 5];
        check(
          archive({
            "3D/root.model": model(
              composite(
                100,
                ids.map((id, index) => component(id, index * 10, "Objects/parts.model")).join(""),
              ),
            ),
            "3D/Objects/parts.model": model(
              ids.map((id, index) => mesh(id, index + 1)).join(""),
              "",
            ),
            "Metadata/model_settings.config": `<config>${config(part(100, 1, subtype) + part(2, 2) + part(3, inherited) + part(5, 4), 2)}</config>`,
          }),
          subtype === "normal_part"
            ? ["f53b9d", "4dc5a0", "4dc5a0", "ffffff"]
            : ["ffffff", "4dc5a0", "4dc5a0", "ffffff", "ff7a18"],
          ids.map((_, index) => index * 10),
          ids.map((_, index) => index + 1),
        );
      }
    }
    // A nested leaf sharing a root mesh's id inherits the direct part's appearance.
    for (const subtype of ["normal_part", "modifier_part"]) {
      check(
        archive({
          "3D/root.model": model(
            mesh(20, 2) +
              mesh(30, 3) +
              composite(
                100,
                component(10, 3, "Objects/nested.model") + component(20, 10) + component(30, 20),
              ),
          ),
          "3D/Objects/nested.model": model(composite(10, component(11, 0, "deeper.model")), ""),
          "3D/Objects/deeper.model": model(composite(11, component(20, 0, "leaf.model")), ""),
          "3D/Objects/leaf.model": model(mesh(20), ""),
          "Metadata/model_settings.config": `<config>${config(part(10, 1) + part(20, 2, subtype) + part(30, 4))}</config>`,
        }),
        ["f53b9d", subtype === "normal_part" ? "4dc5a0" : "ffffff", "ff7a18"],
        [3, 10, 20],
        [1, 2, 3],
      );
    }
  });

  it("resolves build-item paths before colliding root object ids", () => {
    for (const path of ["Objects/../Objects/plate.model", "/3D/Objects/plate.model"]) {
      const input = archive({
        "3D/root.model": model(
          mesh(1) + mesh(2, 2) + composite(100, component(1) + component(2, 10)),
          `<item objectid="100" p:path="${path}" transform="${transform(10)}"/>`,
        ),
        "3D/Objects/plate.model": model(
          mesh(1, 3) + mesh(2, 5) + composite(100, component(1) + component(2, 20)),
          "",
        ),
      });
      check(input, ["f53b9d", "4dc5a0"], [10, 30], [3, 5]);
      const document = new DOMParser().parseFromString(outputModel(input), "application/xml");
      expect(document.querySelector("build > item")?.getAttributeNS(production, "path")).toBeNull();
    }
  });

  it("normalizes nested component paths independently of ZIP order", () => {
    const overrides = {
      "3D/root.model": model(
        composite(
          100,
          component(10, 0, "Objects/../Objects/nested.model") +
            component(20, 10, "/3D/Objects/other.model"),
        ),
      ),
      "3D/Objects/nested.model": model(composite(10, component(1, 0, "./leaves/one.model")), ""),
      "3D/Objects/leaves/one.model": model(mesh(1), ""),
      "3D/Objects/other.model": model(composite(20, component(1, 0, "leaves/two.model")), ""),
      "3D/Objects/leaves/two.model": model(mesh(1, 5), ""),
      "Metadata/model_settings.config": `<config>${config(part(10, 1) + part(20, 2))}</config>`,
    };
    for (const reverse of [false, true])
      check(archive(overrides, reverse), ["f53b9d", "4dc5a0"], [0, 10], [1, 5]);
  });

  it("resolves overrides, object inheritance, zero inheritance and the default slot", () => {
    const resources =
      [1, 2, 3, 4, 5].map((id) => mesh(id, id)).join("") +
      composite(100, [1, 2, 3, 4, 5].map((id) => component(id, (id - 1) * 10)).join(""));
    check(
      archive({
        "3D/root.model": model(resources),
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2) + part(3, 0) + part(4, 4) + part(5, 5), 2)}</config>`,
      }),
      ["f53b9d", "4dc5a0", "4dc5a0", "ff7a18", "fefefe"],
      [0, 10, 20, 30, 40],
      [1, 2, 3, 4, 5],
    );
    for (const slot of [undefined, 0, "00"]) {
      check(
        archive({
          "Metadata/model_settings.config": `<config>${config(part(1).replace(' subtype="normal_part"', "") + part(2, 2), slot)}</config>`,
        }),
      );
    }
  });

  it("keeps invalid and unmatched parts neutral alongside valid colours", () => {
    for (const slot of ["1.5", "nope", -1, 9, 3]) {
      const resources =
        mesh(1) +
        mesh(2, 2) +
        mesh(3, 3) +
        mesh(4, 4) +
        composite(100, component(1) + component(2, 10) + component(3, 20) + component(4, 30));
      check(
        archive({
          "3D/root.model": model(resources),
          "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 2) + part(3, slot) + part(99, 4))}</config>`,
          "Metadata/project_settings.config": JSON.stringify({
            filament_colour: [palette[0], palette[1], "invalid"],
          }),
        }),
        ["f53b9d", "4dc5a0", "ffffff", "ffffff"],
        [0, 10, 20, 30],
        [1, 2, 3, 4],
      );
    }
    check(
      archive({
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 2), "bad")}</config>`,
      }),
    );
  });

  it("passes missing, malformed, plain and single-effective-colour files through unchanged", () => {
    check(archive());
    const cases: Record<string, string | null>[] = [
      { "Metadata/model_settings.config": null },
      { "Metadata/project_settings.config": null },
      { "Metadata/model_settings.config": "<config><broken>" },
      { "Metadata/project_settings.config": "{broken" },
      {
        "Metadata/project_settings.config": JSON.stringify({ filament_colour: ["#F53B9D", "bad"] }),
      },
      {
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 1) + part(99, 2))}</config>`,
      },
      {
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 0), 1)}</config>`,
      },
      { "Metadata/model_settings.config": `<config>${config(part(1) + part(2), "1.5")}</config>` },
    ];
    for (const overrides of cases) rejects(archive(overrides));
    const stl = strToU8("solid plain\nendsolid plain").buffer as ArrayBuffer;
    expect(applyThreeMfColors(stl)).toBe(stl);
  });

  it("preserves standard appearances anywhere in the archive", () => {
    check(archive());
    for (const appearance of [
      "basematerials",
      "colorgroup",
      "texture2d",
      "texture2dgroup",
      "compositematerials",
      "multiproperties",
      "metallicdisplayproperties",
      "pbmetallicdisplayproperties",
    ])
      rejects(archive({ "3D/Objects/unused.model": model(`<${appearance} id="88"/>`, "") }));
    for (const resource of [
      mesh(8, 1, 'pid="88"'),
      mesh(8).replace("<triangle v1=", '<triangle pid="88" v1='),
    ])
      rejects(archive({ "3D/Objects/unused.model": model(resource, "") }));
    const bases =
      '<basematerials id="88"><base name="red" displaycolor="#FF0000"/></basematerials>';
    rejects(
      archive({
        "3D/root.model": model(
          bases +
            mesh(1, 1, 'pid="88" pindex="0"') +
            mesh(2, 2) +
            composite(100, component(1) + component(2, 10)),
        ),
      }),
      ["ff0000", "ffffff"],
    );
  });

  it("preserves repeated build and component transforms with copy-on-write colours", () => {
    const input = archive({
      "3D/root.model": model(
        mesh(1) + composite(100, component(1, 2)) + composite(200, component(1, 4)),
        `<item objectid="100" transform="${transform(10, 12, 14)}"/><item objectid="200" transform="${transform(20)}"/><item objectid="100" transform="0 2 0 -3 0 0 0 0 4 30 0 0"/>`,
      ),
      "Metadata/model_settings.config": `<config>${config(part(1), 1)}${config(part(1), 2, 200)}</config>`,
    });
    const rows = rendered(applyThreeMfColors(input));
    expect(rows.map((row) => row.hex)).toEqual(["f53b9d", "4dc5a0", "f53b9d"]);
    const bounds = [
      [
        [12, 12, 14],
        [13, 14, 17],
      ],
      [
        [24, 0, 0],
        [25, 2, 3],
      ],
      [
        [24, 4, 0],
        [30, 6, 12],
      ],
    ];
    rows.forEach((row, index) => {
      row.min.forEach((value, axis) => expect(value).toBeCloseTo(bounds[index][0][axis], 8));
      row.max.forEach((value, axis) => expect(value).toBeCloseTo(bounds[index][1][axis], 8));
    });
    expect(rows[0].geometry).toBe(rows[2].geometry);
    const normalized = new DOMParser().parseFromString(outputModel(input), "application/xml");
    expect(normalized.querySelectorAll("object > mesh")).toHaveLength(2);
    expect(normalized.documentElement.getAttribute("unit")).toBe("millimeter");
    const ids = Array.from(normalized.querySelectorAll("resources > [id]"), (element) =>
      element.getAttribute("id"),
    );
    expect(new Set(ids).size).toBe(ids.length);
    expect(normalized.querySelectorAll("basematerials")).toHaveLength(1);
    expect(
      Array.from(normalized.querySelectorAll("component"), (element) =>
        element.getAttributeNS(production, "path"),
      ),
    ).toEqual([null, null]);
  });

  it("retains non-normal geometry without counting or colouring it", () => {
    const subtypes = [
      "modifier_part",
      "negative_part",
      "support_blocker",
      "support_enforcer",
      "seam_position",
      "precise_seam",
    ];
    const resources =
      Array.from({ length: 8 }, (_, index) => mesh(index + 1, index + 1)).join("") +
      composite(
        100,
        Array.from({ length: 8 }, (_, index) => component(index + 1, index * 10)).join(""),
      );
    const settings = `<config>${config(part(1, 1) + part(2, 2) + subtypes.map((subtype, index) => part(index + 3, 4, subtype)).join(""))}</config>`;
    check(
      archive({ "3D/root.model": model(resources), "Metadata/model_settings.config": settings }),
      ["f53b9d", "4dc5a0", ...subtypes.map(() => "ffffff")],
      [0, 10, 20, 30, 40, 50, 60, 70],
      [1, 2, 3, 4, 5, 6, 7, 8],
    );
    rejects(
      archive({
        "Metadata/model_settings.config": `<config>${config(part(1, 1) + part(2, 2, "modifier_part"))}</config>`,
      }),
    );
  });

  it("bounds selected work, rejects cycles and never inflates G-code", () => {
    const bytes = new Uint8Array(archive({ "Metadata/plate_1.gcode": "G1 X0\n".repeat(1000) }));
    const view = new DataView(bytes.buffer);
    for (let offset = 0; offset < bytes.length - 46; offset++) {
      const signature = view.getUint32(offset, true);
      if (signature !== 0x02014b50) continue;
      const name = strFromU8(
        bytes.subarray(offset + 46, offset + 46 + view.getUint16(offset + 28, true)),
      );
      if (name.endsWith(".gcode")) view.setUint16(offset + 10, 99, true);
    }
    expect(() => unzipSync(bytes)).toThrow();
    check(bytes.buffer);
    const normalized = unzipSync(new Uint8Array(applyThreeMfColors(bytes.buffer)), {
      filter: (entry) => {
        expect(entry.compression).toBe(0);
        return true;
      },
    });
    expect(Object.keys(normalized).sort()).toEqual(["3D/3dmodel.model", "_rels/.rels"]);
    const cases: Record<string, string | null>[] = [
      { "3D/root.model": model(composite(100, component(100))) },
      { "3D/root.model": model(composite(100, component(999))) },
      {
        "3D/root.model": model(
          Array.from({ length: 66 }, (_, index) =>
            composite(100 + index, component(101 + index)),
          ).join("") + mesh(166),
        ),
      },
      Object.fromEntries(
        Array.from({ length: 100 }, (_model, index) => [
          `3D/unused-${index}.model`,
          model(
            Array.from(
              { length: 100 },
              (_object, partIndex) => `<object id="${partIndex + 1}"/>`,
            ).join(""),
            "",
          ),
        ]),
      ),
      { "3D/unused.model": model(composite(8, component(1).repeat(10001)), "") },
    ];
    for (const [index, overrides] of cases.entries()) {
      const input = archive(overrides);
      expect(applyThreeMfColors(input)).toBe(input);
      if (index === 2) {
        check(input, ["ffffff"], [0], [1]);
      } else if (index < 2) {
        // The stock loader rejects cycles, missing targets/meshes and malformed model XML.
        expect(() => rendered(input)).toThrow();
      }
      // Object/component-limit inputs have no renderable meshes for the stock loader.
    }
  });
});
