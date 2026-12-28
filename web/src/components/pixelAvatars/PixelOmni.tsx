"use client";

import type { PixelOmniProps } from "./types";

import { forwardRef, useEffect, useId, useImperativeHandle, useMemo, useRef } from "react";
import { bindPixelAction, setPixelEmotion } from "./motion";
import { emotionPixelFrame, sleepyPixelFrame, PIXEL_EMOTIONS } from "./emotions";
import { actionPixelFrame, PIXEL_ACTIONS, PIXEL_ACTION_COLORS } from "./activities";
import { pixelFramePaths } from "./poses";
import { pixelBackground } from "./background";
import { portraitTransform } from "./placement";
import { getArtwork } from "./definition";

/** The same canonical pixel artwork and motion used by the Studio. */
export const PixelOmni = forwardRef<SVGSVGElement, PixelOmniProps>(function PixelOmni(
  {
    avatar,
    detail = 16,
    size = 48,
    scene = "default",
    animated = true,
    active = true,
    background = true,
    transition = "dissolve",
    emotion = "default",
    decorative = false,
    backgroundColor,
    backgroundOpacity,
    backgroundRadius,
    className,
    style,
    "aria-label": label,
    ...svgProps
  },
  forwardedRef,
) {
  const artwork = getArtwork(avatar, detail);
  if (!PIXEL_ACTIONS.some((item) => item.id === scene))
    throw new RangeError(`Unknown Pixel Omni scene: ${scene}`);
  if (!["dissolve", "beam"].includes(transition))
    throw new RangeError("Pixel transition must be dissolve or beam.");
  if (!PIXEL_EMOTIONS.some((item) => item.id === emotion))
    throw new RangeError(`Unknown Pixel Omni emotion: ${emotion}`);
  const { tile, paths, layers } = artwork;
  const tileStyle = pixelBackground(avatar, artwork, {
    backgroundColor,
    backgroundOpacity,
    backgroundRadius,
  });
  const ref = useRef<SVGSVGElement>(null),
    instance = useId();
  const emotionRef = useRef(emotion);
  emotionRef.current = emotion;
  useImperativeHandle(forwardedRef, () => ref.current!, []);
  const foreground = useMemo(
    () => (scene === "default" ? {} : pixelFramePaths(actionPixelFrame(avatar, artwork, scene, 3))),
    [avatar, artwork, scene],
  );
  const expression = useMemo(
    () =>
      emotion === "default" ? {} : pixelFramePaths(emotionPixelFrame(avatar, artwork, emotion, 3)),
    [avatar, artwork, emotion],
  );
  const cue = useMemo(
    () => (emotion === "sleepy" ? pixelFramePaths(sleepyPixelFrame(avatar, artwork, 3)) : {}),
    [avatar, artwork, emotion],
  );
  useEffect(() => {
    if (!animated || !active) return;
    const cleanup = bindPixelAction(
      ref.current!,
      artwork,
      avatar,
      scene,
      instance,
      transition,
      emotionRef.current,
    );
    return () => cleanup(true);
  }, [animated, active, scene, artwork, avatar, instance, transition]);
  useEffect(() => {
    setPixelEmotion(ref.current!, emotion);
  }, [emotion]);
  // Reset live attributes when switching from animated playback to a still.
  // React otherwise correctly leaves controller-owned attributes untouched.
  useEffect(() => {
    if (animated && active) return;
    const svg = ref.current!;
    svg.querySelector<SVGGElement>("[data-pixel-rest]")!.style.display =
      emotion === "default" ? "" : "none";
    svg.querySelector<SVGGElement>("[data-pixel-blink]")!.style.display =
      emotion === "default" ? "none" : "";
    for (const path of svg.querySelectorAll<SVGPathElement>("[data-blink-role]"))
      path.setAttribute("d", expression[path.dataset.blinkRole!] || "");
    svg.querySelector<SVGGElement>("[data-pixel-emotion-prop]")!.style.display =
      emotion === "sleepy" ? "" : "none";
    for (const path of svg.querySelectorAll<SVGPathElement>("[data-emotion-role]"))
      path.setAttribute("d", cue[path.dataset.emotionRole!] || "");
    svg.querySelector<SVGGElement>("[data-pixel-action]")!.style.display =
      scene === "default" ? "none" : "";
    for (const path of svg.querySelectorAll<SVGPathElement>("[data-action-role]"))
      path.setAttribute("d", foreground[path.dataset.actionRole!] || "");
    svg.dataset.pixelState = scene;
    svg.dataset.pixelBlink = "open";
    svg.dataset.pixelTransition = transition;
    svg.dataset.pixelEmotion = emotion;
  }, [animated, active, foreground, scene, transition, emotion, expression, cue]);
  return (
    <svg
      {...svgProps}
      ref={ref}
      xmlns="http://www.w3.org/2000/svg"
      viewBox={`0 0 ${tile} ${tile}`}
      width={size}
      height={size}
      shapeRendering="crispEdges"
      data-pixel-avatar={avatar.seed}
      className={className}
      style={{ display: "block", flexShrink: 0, imageRendering: "pixelated", ...style }}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : (label ?? avatar.name)}
      aria-hidden={decorative || undefined}
    >
      {background && (
        <rect
          width={tile}
          height={tile}
          rx={tileStyle.radius}
          fill={tileStyle.color}
          fillOpacity={tileStyle.opacity}
          shapeRendering="geometricPrecision"
        />
      )}
      <g
        data-pixel-rest=""
        transform={portraitTransform(artwork)}
        style={{ display: emotion === "default" ? undefined : "none" }}
      >
        {layers
          ? layers.map((layer) => (
              <g key={layer.id} data-pixel-part={layer.id}>
                {Object.entries(layer.paths).map(([role, d]) => (
                  <path key={role} data-pixel-role={role} d={d} fill={avatar.colors[role]} />
                ))}
              </g>
            ))
          : Object.entries(paths).map(([role, d]) => (
              <path key={role} d={d} fill={avatar.colors[role]} />
            ))}
      </g>
      <g
        data-pixel-blink=""
        transform={portraitTransform(artwork)}
        style={{ display: emotion === "default" ? "none" : undefined }}
      >
        {Object.entries(avatar.colors).map(([role, color]) => (
          <path key={role} data-blink-role={role} fill={color} d={expression[role] || ""} />
        ))}
      </g>
      <g data-pixel-action="" style={{ display: scene === "default" ? "none" : "" }}>
        {Object.entries({ ...avatar.colors, ...PIXEL_ACTION_COLORS }).map(([role, color]) => (
          <path key={role} data-action-role={role} fill={color} d={foreground[role] || ""} />
        ))}
      </g>
      <g data-pixel-emotion-prop="" style={{ display: emotion === "sleepy" ? undefined : "none" }}>
        {Object.entries(avatar.colors).map(([role, color]) => (
          <path key={role} data-emotion-role={role} fill={color} d={cue[role] || ""} />
        ))}
      </g>
    </svg>
  );
});
