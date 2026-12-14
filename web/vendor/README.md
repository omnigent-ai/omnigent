# Pixel avatars

`omnitar-pixel-0.9.0-omni.1.tgz` contains `@omnitar/pixel` from
https://github.com/ajayalfred/avatar-studio at
`0ecebb6699e208936df83d868dd3ec29f203d10b`.

The original 0.9.0 archive is pinned in the prototype repository at
`73a9bf2228b405a814222019f0477d241cffc686`, under
`vendor/omnitar-pixel-0.9.0.tgz`. Its SHA-256 is
`441f2201b53589669e83aeb2653ff71fd86fed06aceea9af5b37fc9692943454`.

This compatibility build changes only `package.json`: the version is
`0.9.0-omni.1`, and both React peers accept `^18.3.1 || ^19.0.0`.
The artwork, JavaScript, types, and third-party notices are unchanged.
React 18.3.1 passed an isolated check covering server rendering, StrictMode,
scene changes, the forwarded SVG ref, and animation cleanup.

To reproduce it, unpack the original archive, make those manifest changes,
and repack its files in name order, with zero timestamps and numeric owners.
The compatibility archive's SHA-256 is
`c4308f9f4eb76be1c239790cc25496a3f393fb7819f952eaaff23fad7635cd0c`.
