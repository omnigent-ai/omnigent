// Shims run before setup and outside the DOM, so they must not touch window.
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";

const shims = import.meta.glob<string>("./shims/*.cjs", {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("React shims without window", () => {
  it.each([
    ["react19-internal", "__OMNIGENT_REACT_OVERRIDE"],
    ["react19-dom-internal", "__OMNIGENT_REACT_DOM_OVERRIDE"],
  ])("%s returns the committed global and fails loudly before setup", (file, key) => {
    const code = shims[`./shims/${file}.cjs`];
    const value = {};
    const committed = { module: { exports: {} }, [key]: value };
    runInNewContext(code, committed);
    expect(committed.module.exports).toBe(value);
    expect(() => runInNewContext(code, { module: { exports: {} } })).toThrow(
      /internals loaded before override setup/,
    );
  });
  it.each([
    ["react", "__OMNIGENT_REACT_OVERRIDE", "react-18"],
    ["jsx-runtime", "__OMNIGENT_JSX_RUNTIME_OVERRIDE", "react-18/jsx-runtime"],
    ["jsx-dev-runtime", "__OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE", "react-18/jsx-dev-runtime"],
    ["react-dom", "__OMNIGENT_REACT_DOM_OVERRIDE", "react-dom-18"],
    ["react-dom-client", "__OMNIGENT_REACT_DOM_CLIENT_OVERRIDE", "react-dom-18/client"],
    ["react-is", "__OMNIGENT_REACT_IS_OVERRIDE", "react-is-18"],
  ])("loads and caches %s", (file, key, specifier) => {
    const code = shims[`./shims/${file}.cjs`];
    const value = { specifier };
    const context = {
      module: { exports: {} },
      require: (name: string) => {
        expect(name).toBe(specifier);
        return value;
      },
    };
    runInNewContext(code, context);
    expect(context.module.exports).toBe(value);
    expect(Reflect.get(context, key)).toBe(value);
    const alreadySet = {
      module: { exports: {} },
      [key]: value,
      require: () => {
        throw new Error("unexpected fallback");
      },
    };
    runInNewContext(code, alreadySet);
    expect(alreadySet.module.exports).toBe(value);
  });
});
