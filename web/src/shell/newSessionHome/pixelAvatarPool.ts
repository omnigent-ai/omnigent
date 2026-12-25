import type { PixelAvatarDefinition } from "@/components/pixelAvatars";
import { otto } from "@/components/pixelAvatars/avatars/otto";
import { pip } from "@/components/pixelAvatars/avatars/pip";
import { blob } from "@/components/pixelAvatars/avatars/blob";
import { squircle } from "@/components/pixelAvatars/avatars/squircle";
import { mochi } from "@/components/pixelAvatars/avatars/mochi";
import { gemma } from "@/components/pixelAvatars/avatars/gemma";
import { dewey } from "@/components/pixelAvatars/avatars/dewey";
import { bean } from "@/components/pixelAvatars/avatars/bean";
import { nimbus } from "@/components/pixelAvatars/avatars/nimbus";
import { clover } from "@/components/pixelAvatars/avatars/clover";
import { hugo } from "@/components/pixelAvatars/avatars/hugo";
import { orbit } from "@/components/pixelAvatars/avatars/orbit";
import { tilda } from "@/components/pixelAvatars/avatars/tilda";
import { brio } from "@/components/pixelAvatars/avatars/brio";
import { felix } from "@/components/pixelAvatars/avatars/felix";
import { koda } from "@/components/pixelAvatars/avatars/koda";
import { milo } from "@/components/pixelAvatars/avatars/milo";
import { margo } from "@/components/pixelAvatars/avatars/margo";
import { penny } from "@/components/pixelAvatars/avatars/penny";
import { ziggy } from "@/components/pixelAvatars/avatars/ziggy";
import { sol } from "@/components/pixelAvatars/avatars/sol";
import { bibi } from "@/components/pixelAvatars/avatars/bibi";
import { echo } from "@/components/pixelAvatars/avatars/echo";
import { faye } from "@/components/pixelAvatars/avatars/faye";
import { puff } from "@/components/pixelAvatars/avatars/puff";
import { quill } from "@/components/pixelAvatars/avatars/quill";
import { sundae } from "@/components/pixelAvatars/avatars/sundae";
import { juno } from "@/components/pixelAvatars/avatars/juno";
import { fizz } from "@/components/pixelAvatars/avatars/fizz";
import { amie } from "@/components/pixelAvatars/avatars/amie";
import { pogo } from "@/components/pixelAvatars/avatars/pogo";
import { peep } from "@/components/pixelAvatars/avatars/peep";
import { inky } from "@/components/pixelAvatars/avatars/inky";
import { nibbles } from "@/components/pixelAvatars/avatars/nibbles";
import { hattie } from "@/components/pixelAvatars/avatars/hattie";
import { cora } from "@/components/pixelAvatars/avatars/cora";
import { bubbles } from "@/components/pixelAvatars/avatars/bubbles";
import { rivet } from "@/components/pixelAvatars/avatars/rivet";
import { ducky } from "@/components/pixelAvatars/avatars/ducky";
import { rory } from "@/components/pixelAvatars/avatars/rory";
import { tango } from "@/components/pixelAvatars/avatars/tango";
import { pomme } from "@/components/pixelAvatars/avatars/pomme";
import { boo } from "@/components/pixelAvatars/avatars/boo";
import { misty } from "@/components/pixelAvatars/avatars/misty";
import { stella } from "@/components/pixelAvatars/avatars/stella";
import { wisp } from "@/components/pixelAvatars/avatars/wisp";
import { roary } from "@/components/pixelAvatars/avatars/roary";
import { gooey } from "@/components/pixelAvatars/avatars/gooey";
import { ollie } from "@/components/pixelAvatars/avatars/ollie";
import { axel } from "@/components/pixelAvatars/avatars/axel";
import { vixie } from "@/components/pixelAvatars/avatars/vixie";
import { ruby } from "@/components/pixelAvatars/avatars/ruby";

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
