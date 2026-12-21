const override = globalThis.__OMNIGENT_REACT_DOM_OVERRIDE;
if (!override) throw new Error("React DOM 19 internals loaded before override setup");
module.exports = override;
