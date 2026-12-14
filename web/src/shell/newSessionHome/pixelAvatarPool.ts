import type { PixelAvatarDefinition } from "@omnitar/pixel";
import { otto } from "@omnitar/pixel/avatars/otto";
import { pip } from "@omnitar/pixel/avatars/pip";
import { blob } from "@omnitar/pixel/avatars/blob";
import { squircle } from "@omnitar/pixel/avatars/squircle";
import { mochi } from "@omnitar/pixel/avatars/mochi";
import { gemma } from "@omnitar/pixel/avatars/gemma";
import { dewey } from "@omnitar/pixel/avatars/dewey";
import { bean } from "@omnitar/pixel/avatars/bean";
import { nimbus } from "@omnitar/pixel/avatars/nimbus";
import { clover } from "@omnitar/pixel/avatars/clover";
import { hugo } from "@omnitar/pixel/avatars/hugo";
import { orbit } from "@omnitar/pixel/avatars/orbit";
import { tilda } from "@omnitar/pixel/avatars/tilda";
import { brio } from "@omnitar/pixel/avatars/brio";
import { felix } from "@omnitar/pixel/avatars/felix";
import { koda } from "@omnitar/pixel/avatars/koda";
import { milo } from "@omnitar/pixel/avatars/milo";
import { margo } from "@omnitar/pixel/avatars/margo";
import { penny } from "@omnitar/pixel/avatars/penny";
import { ziggy } from "@omnitar/pixel/avatars/ziggy";
import { sol } from "@omnitar/pixel/avatars/sol";
import { bibi } from "@omnitar/pixel/avatars/bibi";
import { echo } from "@omnitar/pixel/avatars/echo";
import { faye } from "@omnitar/pixel/avatars/faye";
import { puff } from "@omnitar/pixel/avatars/puff";
import { quill } from "@omnitar/pixel/avatars/quill";
import { sundae } from "@omnitar/pixel/avatars/sundae";
import { juno } from "@omnitar/pixel/avatars/juno";
import { fizz } from "@omnitar/pixel/avatars/fizz";
import { amie } from "@omnitar/pixel/avatars/amie";
import { pogo } from "@omnitar/pixel/avatars/pogo";
import { peep } from "@omnitar/pixel/avatars/peep";
import { inky } from "@omnitar/pixel/avatars/inky";
import { nibbles } from "@omnitar/pixel/avatars/nibbles";
import { hattie } from "@omnitar/pixel/avatars/hattie";
import { cora } from "@omnitar/pixel/avatars/cora";
import { bubbles } from "@omnitar/pixel/avatars/bubbles";
import { rivet } from "@omnitar/pixel/avatars/rivet";
import { ducky } from "@omnitar/pixel/avatars/ducky";
import { rory } from "@omnitar/pixel/avatars/rory";
import { tango } from "@omnitar/pixel/avatars/tango";
import { pomme } from "@omnitar/pixel/avatars/pomme";
import { boo } from "@omnitar/pixel/avatars/boo";
import { misty } from "@omnitar/pixel/avatars/misty";
import { stella } from "@omnitar/pixel/avatars/stella";
import { wisp } from "@omnitar/pixel/avatars/wisp";
import { roary } from "@omnitar/pixel/avatars/roary";
import { gooey } from "@omnitar/pixel/avatars/gooey";
import { ollie } from "@omnitar/pixel/avatars/ollie";
import { axel } from "@omnitar/pixel/avatars/axel";
import { vixie } from "@omnitar/pixel/avatars/vixie";
import { ruby } from "@omnitar/pixel/avatars/ruby";

// Bundle the pool with the Factory section so swaps never request artwork chunks.
const AVATAR_POOL: PixelAvatarDefinition[] = [
  otto,
  pip,
  blob,
  squircle,
  mochi,
  gemma,
  dewey,
  bean,
  nimbus,
  clover,
  hugo,
  orbit,
  tilda,
  brio,
  felix,
  koda,
  milo,
  margo,
  penny,
  ziggy,
  sol,
  bibi,
  echo,
  faye,
  puff,
  quill,
  sundae,
  juno,
  fizz,
  amie,
  pogo,
  peep,
  inky,
  nibbles,
  hattie,
  cora,
  bubbles,
  rivet,
  ducky,
  rory,
  tango,
  pomme,
  boo,
  misty,
  stella,
  wisp,
  roary,
  gooey,
  ollie,
  axel,
  vixie,
  ruby,
];

export function chooseRandomHomeAvatar(excludedSeeds: ReadonlySet<string>) {
  const candidates = AVATAR_POOL.filter((avatar) => !excludedSeeds.has(avatar.seed));
  return candidates[Math.floor(Math.random() * candidates.length)];
}
