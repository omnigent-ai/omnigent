import type { CSSProperties, ForwardRefExoticComponent, RefAttributes, SVGProps } from "react";

export type PixelDetail = 16 | 12 | 8;
export type PixelScene =
  | "default"
  | "reading"
  | "searching"
  | "thinking"
  | "planning"
  | "fetching-data"
  | "analyzing"
  | "writing"
  | "designing"
  | "testing"
  | "processing"
  | "paused"
  | "stopped"
  | "waiting"
  | "christmas";
export type PixelTransition = "dissolve" | "beam";
export type PixelEmotion = "default" | "happy" | "curious" | "surprised" | "sleepy";
export type PixelSpeechPosition = "top" | "right" | "bottom" | "left";
export type PixelSpeechTheme = "light" | "dark";

export interface PixelArtwork {
  readonly n: number;
  readonly pad: number;
  readonly tile: number;
  readonly cells: readonly string[];
  readonly eyeGroups?: readonly (readonly number[])[];
  readonly eyeBaseCells?: readonly string[];
  readonly paths: Readonly<Record<string, string>>;
  /** Optical portrait fit; optional width-only correction. Foreground objects keep their own anchor. */
  readonly placement?: {
    readonly x: number;
    readonly y: number;
    readonly scale: number;
    readonly widthScale?: number;
  };
  readonly layers?: readonly {
    readonly id: string;
    readonly cells: readonly string[];
    readonly paths: Readonly<Record<string, string>>;
  }[];
  readonly anchors?: Readonly<
    Record<string, { readonly x: number; readonly y: number; readonly [key: string]: unknown }>
  >;
  readonly overflow?: readonly { readonly x: number; readonly y: number; readonly role: string }[];
}

export interface PixelAvatarDefinition {
  readonly seed: string;
  readonly name: string;
  readonly id?: string;
  readonly kind?: "flat";
  readonly species?: string;
  readonly shape?: string;
  readonly portrait?: string;
  readonly eyeStyle?: string;
  readonly mouthStyle?: string;
  readonly variant?: number;
  readonly originalName?: string;
  readonly color: string;
  readonly colors: Readonly<Record<string, string>>;
  readonly background: string;
  readonly frames: Readonly<Record<PixelDetail, PixelArtwork>>;
}

export interface PixelBackgroundOptions {
  background?: boolean;
  /** Tile fill color; defaults to the avatar's original pastel background. */
  backgroundColor?: string;
  /** Tile-only opacity, clamped to 0–1. Defaults to 1. */
  backgroundOpacity?: number;
  /** Native SVG grid units; defaults to floor(native sprite width / 4). Clamped to 0–half the tile width. */
  backgroundRadius?: number;
}

export interface PixelOmniProps
  extends
    Omit<SVGProps<SVGSVGElement>, "children" | "width" | "height" | "color" | "size">,
    PixelBackgroundOptions {
  avatar: PixelAvatarDefinition;
  detail?: PixelDetail;
  size?: number | string;
  scene?: PixelScene;
  /** A looping facial expression, independent of scene objects. Default preserves the original face and blinks. */
  emotion?: PixelEmotion;
  /** Defaults to true. False renders a still without scheduling any animation. */
  animated?: boolean;
  /** False suspends playback and shows the selected scene's still pose. */
  active?: boolean;
  transition?: PixelTransition;
  decorative?: boolean;
  className?: string;
  style?: CSSProperties;
}

export type PixelOmniComponent = ForwardRefExoticComponent<
  PixelOmniProps & RefAttributes<SVGSVGElement>
>;

export interface PixelOmniSpeechProps extends PixelOmniProps {
  /** Caller-owned message; empty/whitespace hides the bubble without remounting the avatar. */
  message?: string;
  /** Defaults true; shares the workflow card's 1800ms text shimmer. Honors active/animated/reduced motion. */
  messageShimmer?: boolean;
  /** Append words at a readable cadence with brief reveals and punctuation pauses. Default true. Respects visibility/reduced motion. */
  messageStream?: boolean;
  /** Floating bubble width in CSS pixels or a CSS length, capped by the viewport. Default 280. Never changes avatar layout. */
  messageMaxWidth?: number | string;
  /** Position of the bubble relative to the avatar. Default top. */
  speechPosition?: PixelSpeechPosition;
  /** Light = white bubble/dark text; dark = black bubble/white text. Default light. */
  speechTheme?: PixelSpeechTheme;
  containerClassName?: string;
  containerStyle?: CSSProperties & {
    "--omni-speech-background"?: string;
    "--omni-speech-color"?: string;
    "--omni-speech-shimmer-base"?: string;
  };
}
export type PixelOmniSpeechComponent = ForwardRefExoticComponent<
  PixelOmniSpeechProps & RefAttributes<SVGSVGElement>
>;

export interface PixelExportOptions extends PixelBackgroundOptions {
  detail?: PixelDetail;
  size?: number;
  /** Export a still of this scene, defaulting to the default avatar. */
  scene?: PixelScene;
  /** Native pixel multiplier for PNG, default 16. */
  scale?: number;
}

export interface PixelAvatarMetadata {
  readonly id: string;
  readonly name: string;
  readonly seed: string;
  readonly species: string;
  readonly importPath: string;
}

export interface Pixel {
  x: number;
  y: number;
  role: string;
}
export interface PixelFrame {
  tile: number;
  colors: Readonly<Record<string, string>>;
  pixels: readonly Pixel[];
  layers?: readonly PixelFrameLayer[];
  initial?: PixelFrame;
}
export interface PixelFrameLayer extends PixelFrame {
  kind: string;
  transform?: string;
  placement?: PixelArtwork["placement"];
}
export type PixelTransitionPlan = PixelFrame & { initial: PixelFrame };
export type SceneGrid = Omit<PixelArtwork, "paths">;
export interface SeededPixelIdentity extends Omit<PixelAvatarDefinition, "frames"> {
  variant: number;
}
