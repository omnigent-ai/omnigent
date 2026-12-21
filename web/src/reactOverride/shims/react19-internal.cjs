const override = globalThis.__OMNIGENT_REACT_OVERRIDE;
if (!override) throw new Error("React 19 internals loaded before override setup");
module.exports = override;
